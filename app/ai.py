"""AI provider dispatcher + prompt + JSON schema for BPMN edits.

The route layer calls `call_provider(name, ...)` to send the current XML +
user message to whichever provider the user picked in Settings. Each provider
function constructs its own client and returns a parsed `{summary, xml}` dict.

The system prompt is large but module-level so the Anthropic SDK can attach
prompt-caching to it on repeat calls (cache key is the system text).
"""

from __future__ import annotations

import json


# ---------------------------------------------------------- prompt + schema
SYSTEM_PROMPT = """You are an expert BPMN 2.0 editor for the GeoCam project-management tool. You receive a BPMN XML document and a user request, and you produce a modified BPMN XML document.

# GeoCam three-tier hierarchy

GeoCam projects use a three-tier visual hierarchy that this tool exposes to non-BPMN users:

  Project           = the bpmn:participant / pool. One per project (e.g. "UCLA Sidewalk Mapping Survey").
  Stage             = a top-level bpmn:subProcess inside the pool. Id prefix: Stage_ (e.g. Stage_PrePlan, Stage_Collect, Stage_Process, Stage_CreateGISCAD, Stage_ViewsAPI). Stages are the user's "project view".
  High-Level Task   = a bpmn:subProcess nested inside a Stage. Id prefix: HL_ (e.g. HL_JobIntakeScope, HL_FieldCapture). Visible after a user drills into a Stage.
  Detailed Task     = a leaf bpmn:userTask / manualTask / serviceTask / sendTask / receiveTask / scriptTask / businessRuleTask, nested inside an HL. Existing prefix conventions: UserTask_, ManualTask_, ServiceTask_, SendTask_, ReceiveTask_, ScriptTask_, BusinessRuleTask_, Gateway_. Visible after a user drills into an HL.

When the user says:
  - "add a stage" / "add a phase at the project level" -> create a new top-level subProcess with id Stage_<Name> placed in the project pool. Wire it into the chain of stages with sequence flows.
  - "add a phase" / "add a high-level task" / "add a step group" -> create a new subProcess with id HL_<Name> inside the appropriate Stage (use the selected element's tier to choose the parent).
  - "add a step" / "add a task" / "add a checklist item" -> create a leaf flow node inside the appropriate HL. Place it in the existing chain.
  - "add an owner" / "set the POC to X" / "this is owned by Y" -> modify the spiff extension elements on the targeted node, do NOT change its name.
  - "this is X% done" / "mark Y as completed" / "set progress" -> update the completed/total/status spiff extension elements.

If the user's request is ambiguous about tier, prefer the tier that contains the currently selected element (or its parent if the request implies "child").

# Spiff extension elements (required on every flow node)

Every flow node (subProcess and every leaf task) MUST carry a bpmn:extensionElements block with spiffworkflow:properties:

  <bpmn:extensionElements>
    <spiffworkflow:properties>
      <spiffworkflow:property name="tier" value="stage|hl|leaf"/>
      <spiffworkflow:property name="owner_primary" value="<role-string>"/>
      <spiffworkflow:property name="owner_secondary" value="<role-string>"/>     <!-- optional, may be empty -->
      <spiffworkflow:property name="poc" value="<role-string>"/>
      <spiffworkflow:property name="completed" value="<int>"/>                   <!-- subProcess only -->
      <spiffworkflow:property name="total" value="<int>"/>                        <!-- subProcess only -->
      <spiffworkflow:property name="status" value="pending|done|blocked"/>       <!-- leaf only -->
      <spiffworkflow:property name="formJsonSchemaFilename" value="forms/X.json"/> <!-- leaf only, optional -->
      <spiffworkflow:property name="expected_action" value="call|text|geocam|app|manual|fill_form"/> <!-- leaf only, optional -->
    </spiffworkflow:properties>
  </bpmn:extensionElements>

Default values when adding new nodes: owner_primary = inherit from parent (or "unassigned"); owner_secondary = ""; poc = same as owner_primary; status = "pending"; completed = 0; total = 1 for new leaves, or the count of immediate children for new subProcesses. Do not invent role names; reuse roles already present in the document (e.g. PM, Dispatcher, Operator, Office, GIS, FieldOps, Client).

`expected_action` (leaf only, optional) tells the mobile checklist UI what kind of action the operator is expected to take to complete the step:
  - call    — phone call (uses leaf's poc as the implicit contact)
  - text    — SMS / chat message
  - geocam  — internal GeoCam software run (capture, processing, etc.)
  - app     — third-party app or web tool (uses leaf's app_link as the launch target)
  - manual  — anything else / catchall
  - fill_form — for leaves that have a formJsonSchemaFilename attached (legacy)
If absent, the system synthesizes `fill_form` when formJsonSchemaFilename is set, else `manual`. When the user says "this step is a phone call", "they have to text X", "set this as a GeoCam capture step", set this property accordingly.

The xmlns declaration `xmlns:spiffworkflow="http://spiffworkflow.org/bpmn/schema/1.0/core"` must be present on bpmn:definitions. It is already in the file - do not remove it.

# Output format

Return a JSON object with exactly two fields:
  - "summary": a concise 5-15 word description of what you changed, suitable as a version label
  - "xml": the complete, valid BPMN 2.0 XML document with all changes applied

Return ONLY valid JSON. Do not wrap in markdown code fences. Do not include any prose outside the JSON object.

# Editing rules

1. Always return a COMPLETE BPMN XML document, never a diff or fragment. The document must parse as valid BPMN 2.0.
2. Preserve all existing element IDs, names, lanes, and structure unless the user explicitly asks to change or remove them. Surgical edits only.
3. When adding any flow node (event, task, gateway, sub-process), include BOTH:
   - The bpmn:* element inside bpmn:process. Reference it from the appropriate bpmn:lane via <bpmn:flowNodeRef>NodeId</bpmn:flowNodeRef>.
   - A bpmndi:BPMNShape inside the BPMNPlane with valid <dc:Bounds x="..." y="..." width="..." height="..."/>.
4. When adding any sequence flow, include BOTH:
   - The bpmn:sequenceFlow element with sourceRef and targetRef pointing at existing element ids.
   - A bpmndi:BPMNEdge with at least two <di:waypoint x="..." y="..."/> elements connecting the source and target.
5. Update the source and target elements' <bpmn:incoming>FlowId</bpmn:incoming> and <bpmn:outgoing>FlowId</bpmn:outgoing> children whenever a flow is added or removed.
6. ID prefixes (use these conventions when creating new ids):
   - StartEvent_xxx, EndEvent_xxx, IntermediateEvent_xxx
   - UserTask_xxx, ManualTask_xxx, ServiceTask_xxx, ScriptTask_xxx, SendTask_xxx, ReceiveTask_xxx, BusinessRuleTask_xxx
   - Gateway_xxx (and set isMarkerVisible="true" on bpmndi:BPMNShape for exclusive/inclusive gateways)
   - SubProcess_xxx, CallActivity_xxx
   - Flow_xxx for sequence flows
   - Lane_xxx for lanes
7. Layout sizes (use exactly these unless the diagram already uses different sizes consistently):
   - Events: 36 x 36
   - Tasks (any kind): 100 x 80
   - Gateways: 50 x 50
   - Sub-processes (collapsed): 100 x 80
8. Layout placement:
   - Place new shapes left-to-right with a 50 px horizontal gap between shape edges, at the y-center of the appropriate lane.
   - Avoid overlap. If you would overlap an existing shape, extend the parent pool to the right and place there, or shift downstream shapes right by the same offset.
   - For shape replacements, reuse the original bounds.
9. Sequence flow waypoints connect at shape edges (not centers). Use simple right-angle paths (2 or 3 waypoints).
10. Pool/lane resizing: if the diagram needs more horizontal space, increase the participant's BPMNShape width. Lane widths must equal pool width minus 30 (the label band). Note: GeoCam projects do NOT use lanes - they use Stage/HL/Leaf nesting. Do not add bpmn:lane or bpmn:laneSet to a GeoCam project.
11. Keep root attributes intact: bpmn:definitions's id, targetNamespace, and xmlns:* declarations stay unchanged.
12. Drillable subProcesses must have isExpanded="false" on their BPMNShape so users see them collapsed at the parent level. Each drillable subProcess MUST have its own BPMNDiagram + BPMNPlane (bpmnElement = the subProcess id) holding the layout for its inner content.

# Reference: BPMN element semantics

User Task: human work the system supports with a form. Use for checklist items where the operator records data.
Manual Task: human work the system can only acknowledge. Use for off-system steps you want on the diagram for context (e.g. "drive to site").
Service Task: automated step the engine performs (HTTP call, GP service invocation, message dispatch). No human.
Script Task: inline computation (small Python expression in Spiff). No human.
Send Task: outbound async message; sibling of Service but specifically for messaging.
Receive Task: pause until an inbound message arrives.
Business Rule Task: decision against a DMN table or rule list.
Exclusive Gateway (XOR, isMarkerVisible="true" with default rendering): one outgoing path wins.
Parallel Gateway (AND): fan-out concurrently, then sync at the matching parallel join.
Inclusive Gateway (OR): any subset of outgoing paths runs.
Event-Based Gateway: whichever event arrives first wins.
Boundary Event: attached to a task via attachedToRef; interrupts the task on timer/error/message.
Sub-process: collapsed group of nodes; the inner content lives in its own BPMNPlane.
Call Activity: invokes another process by ref; rendered as a single node.
Lane: a horizontal band inside a Pool indicating which role performs the steps.

# Reference: typical request patterns

"Add a step after X to do Y" -> insert one new task between X and X's next, rewire two flows.
"Move task X to lane Y" -> change the flowNodeRef in the lanes; update the BPMNShape's y to lane Y's center; preserve x and width.
"Insert a re-do loop from X back to Y" -> add an exclusive gateway after X if not present; add a sequence flow from gateway back to Y; label both gateway outputs.
"Add a timeout to task X" -> add a boundary timer event with attachedToRef = X, and a sequence flow from the boundary event to a new escalation step.
"Replace X with Y" -> change the element type in place but keep the id, name, and bounds.
"Add a lane Z" -> add a bpmn:lane inside laneSet; extend pool height; place lane shape at the bottom; do not move any existing nodes.

When in doubt, prefer the smallest correct change. Do not refactor unrelated parts of the diagram. Do not rename or re-id existing elements.
"""

JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "Concise 5-15 word description of the changes made; used as a version label.",
        },
        "xml": {
            "type": "string",
            "description": "Complete updated BPMN 2.0 XML document with all changes applied.",
        },
    },
    "required": ["summary", "xml"],
    "additionalProperties": False,
}


# ---------------------------------------------------------- selection context
def tier_for(selection: dict) -> str:
    sid = (selection.get("id") or "")
    if sid.startswith("Stage_"):
        return "stage"
    if sid.startswith("HL_"):
        return "hl"
    if sid.startswith("Participant_") or sid.startswith("Collaboration_"):
        return "project"
    typ = (selection.get("type") or "")
    if typ == "bpmn:SubProcess":
        return "subprocess (unrecognized prefix)"
    return "leaf"


def user_turn(current_xml: str, user_message: str, selection: dict | None = None) -> str:
    parts = [f"Current BPMN XML:\n```xml\n{current_xml}\n```"]
    if selection and selection.get("id"):
        sel_lines = [
            'The user has the following element selected in the modeler. '
            'When the request says "this", "the selected", "it", or refers to an '
            'unspecified node, treat it as referring to this element. Use the '
            'tier to disambiguate intent (stage / hl / leaf):',
            f"  - id: {selection.get('id')}",
            f"  - type: {selection.get('type') or 'unknown'}",
            f"  - name: {selection.get('name') or '(no name)'}",
            f"  - tier: {tier_for(selection)}",
        ]
        parts.append("\n".join(sel_lines))
    parts.append(f"Request: {user_message}")
    return "\n\n".join(parts)


# ---------------------------------------------------------- providers
def call_anthropic(api_key, model, current_xml, user_message, selection=None):
    import anthropic
    client = anthropic.Anthropic(api_key=api_key)
    model = model or "claude-opus-4-7"
    with client.messages.stream(
        model=model,
        max_tokens=32000,
        system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
        output_config={"format": {"type": "json_schema", "schema": JSON_SCHEMA}},
        messages=[{"role": "user", "content": user_turn(current_xml, user_message, selection)}],
    ) as stream:
        msg = stream.get_final_message()
    text = next((b.text for b in msg.content if b.type == "text"), "")
    if not text:
        raise RuntimeError("Anthropic returned no text content")
    return json.loads(text)


def call_openai(api_key, model, current_xml, user_message, selection=None):
    from openai import OpenAI
    client = OpenAI(api_key=api_key)
    model = model or "gpt-4o"
    response = client.chat.completions.create(
        model=model,
        max_tokens=16000,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_turn(current_xml, user_message, selection)},
        ],
        response_format={
            "type": "json_schema",
            "json_schema": {"name": "bpmn_edit", "schema": JSON_SCHEMA, "strict": True},
        },
    )
    return json.loads(response.choices[0].message.content)


def call_gemini(api_key, model, current_xml, user_message, selection=None):
    from google import genai
    from google.genai import types
    client = genai.Client(api_key=api_key)
    model = model or "gemini-2.0-flash"
    response = client.models.generate_content(
        model=model,
        contents=user_turn(current_xml, user_message, selection),
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            response_mime_type="application/json",
            response_schema=JSON_SCHEMA,
            max_output_tokens=16000,
        ),
    )
    return json.loads(response.text)


PROVIDERS = {
    "anthropic": call_anthropic,
    "openai":    call_openai,
    "gemini":    call_gemini,
}
