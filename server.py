"""
BPMN modeler backend with AI chat editing and version history.

Endpoints:
  POST /api/chat            run an AI edit; saves a new version under the lineage
  POST /api/save            save a manual snapshot (no AI)
  GET  /api/lineages        list all lineages with their latest version
  GET  /api/versions/<lid>  list versions for a lineage (oldest first)
  GET  /api/version/<vid>   get a single version including its xml
  GET  /                    serves the static modeler app
"""

import json
import os
import smtplib
import sqlite3
import uuid
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory

APP_DIR = Path(__file__).parent
DB_PATH = APP_DIR / "bpmn.db"
STATIC_DIR = APP_DIR

SCHEMA = """
CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lineage_id  TEXT NOT NULL,
    parent_id   INTEGER,
    name        TEXT NOT NULL,
    summary     TEXT,
    user_prompt TEXT,
    provider    TEXT,
    llm_model   TEXT,
    xml         TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    FOREIGN KEY (parent_id) REFERENCES versions(id)
);

CREATE INDEX IF NOT EXISTS idx_versions_lineage  ON versions(lineage_id, created_at);
CREATE INDEX IF NOT EXISTS idx_versions_parent   ON versions(parent_id);

CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lineage_id   TEXT NOT NULL,
    task_id      TEXT NOT NULL,
    form_data    TEXT NOT NULL,   -- JSON
    submitted_by TEXT,
    submitted_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_submissions_lookup ON submissions(lineage_id, task_id, submitted_at);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    roles TEXT NOT NULL DEFAULT '',  -- comma-separated role names matching BPMN owner_primary/secondary
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lineage_id TEXT NOT NULL,
    task_id    TEXT NOT NULL,
    task_name  TEXT,
    to_email   TEXT NOT NULL,
    to_name    TEXT,
    role       TEXT,
    subject    TEXT,
    body       TEXT,
    status     TEXT NOT NULL,    -- 'sent' | 'dry-run' | 'failed'
    error      TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_notifications_lineage ON notifications(lineage_id, created_at);

CREATE TABLE IF NOT EXISTS project_users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lineage_id TEXT NOT NULL,
    user_id    INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(lineage_id, user_id),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_project_users_lineage ON project_users(lineage_id);
CREATE INDEX IF NOT EXISTS idx_project_users_user    ON project_users(user_id);
"""

# BPMN namespaces (used by the project-tree parser)
BPMN_NS = "http://www.omg.org/spec/BPMN/20100524/MODEL"
SPIFF_NS = "http://spiffworkflow.org/bpmn/schema/1.0/core"

# Element tags in the bpmn namespace that we recognise as leaf tasks
LEAF_TAGS = {
    "userTask", "manualTask", "serviceTask", "scriptTask",
    "sendTask", "receiveTask", "businessRuleTask", "task",
}

# System prompt covers the BPMN editing rules and a short reference of element types.
# Marked cacheable for Anthropic; provider modules pass it as the system message verbatim
# so any given (provider, model) combination produces an identical prefix on repeat calls.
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
    </spiffworkflow:properties>
  </bpmn:extensionElements>

Default values when adding new nodes: owner_primary = inherit from parent (or "unassigned"); owner_secondary = ""; poc = same as owner_primary; status = "pending"; completed = 0; total = 1 for new leaves, or the count of immediate children for new subProcesses. Do not invent role names; reuse roles already present in the document (e.g. PM, Dispatcher, Operator, Office, GIS, FieldOps, Client).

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


# --------------------------------------------------------------------------- DB

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    with db() as conn:
        conn.executescript(SCHEMA)
        conn.commit()


# -------------------------------------------------------------- Provider calls

def _tier_for(selection: dict) -> str:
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


def _user_turn(current_xml: str, user_message: str, selection: dict | None = None) -> str:
    parts = [f"Current BPMN XML:\n```xml\n{current_xml}\n```"]
    if selection and selection.get("id"):
        sel_lines = [
            "The user has the following element selected in the modeler. When the request says \"this\", \"the selected\", \"it\", or refers to an unspecified node, treat it as referring to this element. Use the tier to disambiguate intent (stage / hl / leaf):",
            f"  - id: {selection.get('id')}",
            f"  - type: {selection.get('type') or 'unknown'}",
            f"  - name: {selection.get('name') or '(no name)'}",
            f"  - tier: {_tier_for(selection)}",
        ]
        parts.append("\n".join(sel_lines))
    parts.append(f"Request: {user_message}")
    return "\n\n".join(parts)


def call_anthropic(api_key: str, model: str | None, current_xml: str, user_message: str, selection: dict | None = None) -> dict:
    import anthropic

    client = anthropic.Anthropic(api_key=api_key)
    model = model or "claude-opus-4-7"

    # Stream so the SDK doesn't time out on large XML outputs (per Anthropic SDK guidance).
    # cache_control on the system block lets the prompt cache across repeated edits when
    # the prefix is long enough for the model's minimum (>=4096 tokens for Opus 4.7,
    # >=2048 for Sonnet 4.6 / Haiku 4.5). Below the minimum it silently no-ops.
    with client.messages.stream(
        model=model,
        max_tokens=32000,
        system=[
            {
                "type": "text",
                "text": SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        output_config={
            "format": {
                "type": "json_schema",
                "schema": JSON_SCHEMA,
            }
        },
        messages=[{"role": "user", "content": _user_turn(current_xml, user_message, selection)}],
    ) as stream:
        msg = stream.get_final_message()

    text = next((b.text for b in msg.content if b.type == "text"), "")
    if not text:
        raise RuntimeError("Anthropic returned no text content")
    return json.loads(text)


def call_openai(api_key: str, model: str | None, current_xml: str, user_message: str, selection: dict | None = None) -> dict:
    from openai import OpenAI

    client = OpenAI(api_key=api_key)
    model = model or "gpt-4o"

    response = client.chat.completions.create(
        model=model,
        max_tokens=16000,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": _user_turn(current_xml, user_message, selection)},
        ],
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "bpmn_edit",
                "schema": JSON_SCHEMA,
                "strict": True,
            },
        },
    )
    return json.loads(response.choices[0].message.content)


def call_gemini(api_key: str, model: str | None, current_xml: str, user_message: str, selection: dict | None = None) -> dict:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    model = model or "gemini-2.0-flash"

    response = client.models.generate_content(
        model=model,
        contents=_user_turn(current_xml, user_message, selection),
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
    "openai": call_openai,
    "gemini": call_gemini,
}


# ----------------------------------------------------------------------- Flask

app = Flask(__name__, static_folder=None)


@app.route("/")
def root():
    return send_from_directory(STATIC_DIR, "index.html")


@app.route("/<path:path>")
def static_files(path):
    return send_from_directory(STATIC_DIR, path)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


PROJECTS_DIR = APP_DIR / "projects"


def _project_filename(xml: str, lineage_id: str) -> str:
    """Derive a stable, human-friendly filename for a project's on-disk mirror.
    Pulls the participant name from the BPMN (falls back to process name, then
    lineage prefix), sanitizes to a slug, and suffixes the short lineage id so
    renames don't collide with prior projects."""
    name = ""
    try:
        root = ET.fromstring(xml)
        participant = root.find(f".//{{{BPMN_NS}}}participant")
        if participant is not None and participant.get("name"):
            name = participant.get("name")
        else:
            process = root.find(f".//{{{BPMN_NS}}}process")
            if process is not None and process.get("name"):
                name = process.get("name")
    except ET.ParseError:
        pass
    if not name:
        name = "project"
    # Slugify: lowercase ASCII, hyphens for runs of non-alphanumerics
    slug = "".join(c.lower() if c.isalnum() else "-" for c in name).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    if not slug:
        slug = "project"
    return f"{slug}-{lineage_id[:8]}.bpmn"


def _mirror_to_projects_dir(lineage_id: str, xml: str) -> None:
    """Write the latest XML for a lineage to projects/<slug>-<lid8>.bpmn so
    users can see/back-up their projects on disk, separate from the read-only
    template seeds. Same lineage may produce different filenames across saves
    if the user renames the project — old files are left alone."""
    PROJECTS_DIR.mkdir(exist_ok=True)
    fname = _project_filename(xml, lineage_id)
    target = PROJECTS_DIR / fname
    try:
        target.write_text(xml, encoding="utf-8")
    except OSError as e:
        # Don't let disk-mirror failure break the save; just log it
        app.logger.warning("project mirror failed for %s: %s", lineage_id, e)


def _smtp_config() -> dict:
    """Read SMTP config from env. host + from are required for real sending;
    if either is missing, we run in dry-run mode (notifications recorded but
    no email is dispatched)."""
    host = (os.environ.get("SMTP_HOST") or "").strip()
    from_addr = (os.environ.get("SMTP_FROM") or "").strip()
    return {
        "host": host,
        "port": int(os.environ.get("SMTP_PORT", "0") or "0") or 587,
        "user": os.environ.get("SMTP_USER", ""),
        "password": os.environ.get("SMTP_PASS", ""),
        "from": from_addr,
        "use_tls": (os.environ.get("SMTP_USE_TLS", "1") or "1") not in ("0", "false", "False"),
        "enabled": bool(host and from_addr),
    }


def _send_email(to_email: str, subject: str, body: str) -> tuple[str, str | None]:
    """Send an email via the configured SMTP server. Returns (status, error)
    where status is 'sent', 'dry-run', or 'failed'."""
    cfg = _smtp_config()
    if not cfg["enabled"]:
        return ("dry-run", None)
    msg = EmailMessage()
    msg["From"] = cfg["from"]
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)
    try:
        with smtplib.SMTP(cfg["host"], cfg["port"], timeout=10) as s:
            s.ehlo()
            if cfg["use_tls"]:
                try:
                    s.starttls()
                    s.ehlo()
                except smtplib.SMTPException:
                    pass  # server may not support starttls; try anyway
            if cfg["user"]:
                s.login(cfg["user"], cfg["password"])
            s.send_message(msg)
        return ("sent", None)
    except Exception as e:
        return ("failed", str(e))


def _record_notification(*, lineage_id, task_id, task_name, to_email, to_name,
                         role, subject, body, status, error=None) -> int:
    now = _now_iso()
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO notifications
                  (lineage_id, task_id, task_name, to_email, to_name, role,
                   subject, body, status, error, created_at)
                  VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (lineage_id, task_id, task_name, to_email, to_name, role,
             subject, body, status, error, now),
        )
        conn.commit()
        return cur.lastrowid


def _users_for_role(role: str) -> list[dict]:
    """Find users whose `roles` (csv) contains the given role string,
    case-insensitive. Returns list of {id, name, email, roles}."""
    role = (role or "").strip()
    if not role:
        return []
    role_lc = role.lower()
    out = []
    with db() as conn:
        rows = conn.execute("SELECT id, name, email, roles FROM users").fetchall()
    for r in rows:
        roles = [s.strip().lower() for s in (r["roles"] or "").split(",") if s.strip()]
        if role_lc in roles:
            out.append(dict(r))
    return out


def _save_version(*, lineage_id, parent_id, summary, xml, user_prompt=None, provider="manual", llm_model=""):
    now = _now_iso()
    name = f"{now} - {summary}"
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO versions (lineage_id, parent_id, name, summary, user_prompt, provider, llm_model, xml, created_at)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (lineage_id, parent_id, name, summary, user_prompt, provider, llm_model, xml, now),
        )
        conn.commit()
        version_id = cur.lastrowid
    _mirror_to_projects_dir(lineage_id, xml)
    return {
        "version_id": version_id,
        "lineage_id": lineage_id,
        "parent_id": parent_id,
        "name": name,
        "summary": summary,
        "provider": provider,
        "llm_model": llm_model,
        "created_at": now,
    }


@app.post("/api/chat")
def chat():
    data = request.get_json(silent=True) or {}
    provider = data.get("provider")
    api_key = data.get("api_key")
    llm_model = data.get("model") or None
    user_message = (data.get("message") or "").strip()
    current_xml = data.get("xml") or ""
    lineage_id = data.get("lineage_id") or str(uuid.uuid4())
    parent_id = data.get("parent_id")
    selection = data.get("selection") or None

    if provider not in PROVIDERS:
        return jsonify({"error": f"Unknown provider '{provider}'. Choose anthropic, openai, or gemini."}), 400
    if not api_key:
        return jsonify({"error": "API key required."}), 400
    if not user_message:
        return jsonify({"error": "Message required."}), 400
    if not current_xml.strip():
        return jsonify({"error": "Current XML required."}), 400

    try:
        result = PROVIDERS[provider](api_key, llm_model, current_xml, user_message, selection)
    except Exception as e:
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 502

    summary = (result.get("summary") or "(no summary)").strip()[:200]
    new_xml = result.get("xml") or ""
    if not new_xml.strip():
        return jsonify({"error": "Provider returned empty XML."}), 502

    saved = _save_version(
        lineage_id=lineage_id,
        parent_id=parent_id,
        summary=summary,
        xml=new_xml,
        user_prompt=user_message,
        provider=provider,
        llm_model=llm_model or "",
    )
    saved["xml"] = new_xml
    return jsonify(saved)


@app.post("/api/save")
def save_version():
    data = request.get_json(silent=True) or {}
    xml = data.get("xml") or ""
    summary = (data.get("summary") or "Manual save").strip()[:200]
    lineage_id = data.get("lineage_id") or str(uuid.uuid4())
    parent_id = data.get("parent_id")
    if not xml.strip():
        return jsonify({"error": "xml required"}), 400
    saved = _save_version(
        lineage_id=lineage_id,
        parent_id=parent_id,
        summary=summary,
        xml=xml,
        provider="manual",
    )
    return jsonify(saved)


TEMPLATES_DIR = APP_DIR / "templates"


@app.get("/api/templates")
def list_templates():
    """List .bpmn files in bpmn-app/templates/, returning each one's display
    name (from the participant or process) and an optional description (from
    the first bpmn:documentation element)."""
    out = []
    if TEMPLATES_DIR.exists():
        for path in sorted(TEMPLATES_DIR.glob("*.bpmn")):
            name = path.stem.replace("-", " ").replace("_", " ").title()
            description = ""
            try:
                root = ET.parse(path).getroot()
                participant = root.find(f".//{{{BPMN_NS}}}participant")
                if participant is not None and participant.get("name"):
                    name = participant.get("name")
                else:
                    process = root.find(f".//{{{BPMN_NS}}}process")
                    if process is not None and process.get("name"):
                        name = process.get("name")
                doc = root.find(f".//{{{BPMN_NS}}}documentation")
                if doc is not None and (doc.text or "").strip():
                    description = doc.text.strip()
            except ET.ParseError:
                pass  # surface the file anyway; the user can troubleshoot
            out.append({
                "filename": path.name,
                "url": f"/templates/{path.name}",
                "name": name,
                "description": description,
            })
    return jsonify(out)


@app.get("/api/users")
def list_users():
    with db() as conn:
        rows = conn.execute("SELECT id, name, email, roles, created_at FROM users ORDER BY name").fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/users")
def create_user():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip()
    roles = (data.get("roles") or "").strip()
    if not name or not email:
        return jsonify({"error": "name and email required"}), 400
    if "@" not in email:
        return jsonify({"error": "invalid email"}), 400
    now = _now_iso()
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO users (name, email, roles, created_at) VALUES (?, ?, ?, ?)",
            (name, email, roles, now),
        )
        conn.commit()
        return jsonify({
            "id": cur.lastrowid, "name": name, "email": email, "roles": roles, "created_at": now,
        })


@app.patch("/api/users/<int:user_id>")
def update_user(user_id):
    data = request.get_json(silent=True) or {}
    fields, args = [], []
    for k in ("name", "email", "roles"):
        if k in data:
            v = (data.get(k) or "").strip()
            if k == "name" and not v:
                return jsonify({"error": "name cannot be empty"}), 400
            if k == "email" and ("@" not in v or not v):
                return jsonify({"error": "invalid email"}), 400
            fields.append(f"{k} = ?")
            args.append(v)
    if not fields:
        return jsonify({"error": "nothing to update"}), 400
    args.append(user_id)
    with db() as conn:
        conn.execute(f"UPDATE users SET {', '.join(fields)} WHERE id = ?", args)
        conn.commit()
        row = conn.execute("SELECT id, name, email, roles, created_at FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        return jsonify({"error": "user not found"}), 404
    return jsonify(dict(row))


@app.delete("/api/users/<int:user_id>")
def delete_user(user_id):
    with db() as conn:
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.execute("DELETE FROM project_users WHERE user_id = ?", (user_id,))
        conn.commit()
    return jsonify({"deleted": user_id})


@app.get("/api/project/<lineage_id>/users")
def list_project_members(lineage_id):
    """List the users assigned to a project."""
    with db() as conn:
        rows = conn.execute(
            """SELECT u.id, u.name, u.email, u.roles, pu.created_at AS assigned_at
                 FROM project_users pu
                 JOIN users u ON u.id = pu.user_id
                WHERE pu.lineage_id = ?
                ORDER BY u.name""",
            (lineage_id,),
        ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/project/<lineage_id>/users")
def add_project_member(lineage_id):
    data = request.get_json(silent=True) or {}
    user_id = data.get("user_id")
    if not user_id:
        return jsonify({"error": "user_id required"}), 400
    with db() as conn:
        u = conn.execute("SELECT id, name, email, roles FROM users WHERE id = ?", (user_id,)).fetchone()
        if not u:
            return jsonify({"error": "user not found"}), 404
        try:
            conn.execute(
                "INSERT INTO project_users (lineage_id, user_id, created_at) VALUES (?, ?, ?)",
                (lineage_id, user_id, _now_iso()),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            return jsonify({"error": "user already a member"}), 409
    return jsonify({"lineage_id": lineage_id, **dict(u)})


@app.delete("/api/project/<lineage_id>/users/<int:user_id>")
def remove_project_member(lineage_id, user_id):
    with db() as conn:
        conn.execute(
            "DELETE FROM project_users WHERE lineage_id = ? AND user_id = ?",
            (lineage_id, user_id),
        )
        conn.commit()
    return jsonify({"removed": user_id, "lineage_id": lineage_id})


@app.get("/api/notifications")
def list_notifications():
    """Recent notifications, optionally filtered by lineage_id."""
    lineage_id = request.args.get("lineage_id")
    limit = max(1, min(int(request.args.get("limit", "50")), 500))
    with db() as conn:
        if lineage_id:
            rows = conn.execute(
                """SELECT id, lineage_id, task_id, task_name, to_email, to_name, role,
                          subject, status, error, created_at
                     FROM notifications WHERE lineage_id = ?
                     ORDER BY created_at DESC LIMIT ?""",
                (lineage_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT id, lineage_id, task_id, task_name, to_email, to_name, role,
                          subject, status, error, created_at
                     FROM notifications
                     ORDER BY created_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
    smtp = _smtp_config()
    return jsonify({
        "smtp_enabled": smtp["enabled"],
        "smtp_host": smtp["host"],
        "smtp_from": smtp["from"],
        "notifications": [dict(r) for r in rows],
    })


@app.get("/api/lineages")
def list_lineages():
    """List every project lineage. Optional `?user_id=<id>` filter narrows
    the response to projects the given user is a member of (project_users).
    Without the filter, every project is returned (default for shared/admin
    devices and for the modeler)."""
    user_id = request.args.get("user_id")
    with db() as conn:
        if user_id:
            rows = conn.execute(
                """
                SELECT v.lineage_id,
                       MIN(v.created_at) AS created_at,
                       COUNT(*)          AS version_count,
                       (SELECT name FROM versions v2
                          WHERE v2.lineage_id = v.lineage_id
                          ORDER BY v2.created_at DESC
                          LIMIT 1)        AS latest_name
                  FROM versions v
                  JOIN project_users pu ON pu.lineage_id = v.lineage_id
                 WHERE pu.user_id = ?
                 GROUP BY v.lineage_id
                 ORDER BY created_at DESC
                """,
                (user_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT lineage_id,
                       MIN(created_at) AS created_at,
                       COUNT(*)        AS version_count,
                       (SELECT name FROM versions v2
                          WHERE v2.lineage_id = v.lineage_id
                          ORDER BY v2.created_at DESC
                          LIMIT 1)     AS latest_name
                  FROM versions v
                 GROUP BY lineage_id
                 ORDER BY created_at DESC
                """
            ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.get("/api/versions/<lineage_id>")
def list_versions(lineage_id):
    with db() as conn:
        rows = conn.execute(
            """
            SELECT id, parent_id, name, summary, provider, llm_model, created_at
              FROM versions
             WHERE lineage_id = ?
             ORDER BY created_at ASC
            """,
            (lineage_id,),
        ).fetchall()
    return jsonify([dict(r) for r in rows])


# -------------------------------------------------- Project-tree extraction
# Parse the latest BPMN of a lineage and emit a hierarchical structure that
# the mobile checklist UI can render directly. Status of each leaf is
# computed from the submissions table so progress reflects real activity.

import xml.etree.ElementTree as ET


def _latest_version_xml(lineage_id: str) -> tuple[int | None, str | None]:
    with db() as conn:
        row = conn.execute(
            "SELECT id, xml FROM versions WHERE lineage_id = ? ORDER BY created_at DESC LIMIT 1",
            (lineage_id,),
        ).fetchone()
    if not row:
        return None, None
    return row["id"], row["xml"]


def _read_spiff_props(node) -> dict:
    """Read all spiffworkflow:property name/value pairs declared inside a
    flow node's bpmn:extensionElements."""
    out = {}
    ext = node.find(f"{{{BPMN_NS}}}extensionElements")
    if ext is None:
        return out
    for prop in ext.iter(f"{{{SPIFF_NS}}}property"):
        name = prop.get("name")
        value = prop.get("value")
        if name:
            out[name] = value
    return out


def _read_documentation(node) -> str:
    """Return the concatenated text of all bpmn:documentation children
    (typically just one — preserves bpmn-native notes that round-trip in .bpmn)."""
    parts = []
    for d in node.findall(f"{{{BPMN_NS}}}documentation"):
        if d.text:
            parts.append(d.text)
    return "\n".join(parts)


def _set_documentation(node, text: str) -> None:
    """Replace all bpmn:documentation children with a single one carrying
    `text`. Empty/whitespace-only text removes the documentation."""
    for d in list(node.findall(f"{{{BPMN_NS}}}documentation")):
        node.remove(d)
    text = (text or "").strip()
    if not text:
        return
    doc = ET.Element(f"{{{BPMN_NS}}}documentation")
    doc.text = text
    # Insert as the first child so it precedes flow refs (matches the
    # extensionElements convention used elsewhere).
    node.insert(0, doc)


def _walk_for_leaves(parent) -> list[dict]:
    """Collect leaf tasks (userTask, manualTask, etc) that are direct
    children of `parent`. Does NOT recurse into nested subProcesses."""
    leaves = []
    for child in list(parent):
        if not child.tag.startswith(f"{{{BPMN_NS}}}"):
            continue
        local = child.tag.split("}", 1)[1]
        if local in LEAF_TAGS and child.get("id"):
            props = _read_spiff_props(child)
            leaves.append({
                "id": child.get("id"),
                "name": child.get("name") or child.get("id"),
                "type": local,
                "tier": "leaf",
                "owner_primary": props.get("owner_primary", ""),
                "owner_secondary": props.get("owner_secondary", ""),
                "poc": props.get("poc", ""),
                "status": props.get("status", "pending"),
                "form": props.get("formJsonSchemaFilename"),
                "app_link": props.get("app_link", ""),
                "notes": _read_documentation(child),
            })
    return leaves


def _walk_subprocesses(parent, tier: str) -> list[dict]:
    """Collect immediate subProcess children at the given tier."""
    out = []
    for child in list(parent):
        if child.tag != f"{{{BPMN_NS}}}subProcess":
            continue
        if not child.get("id"):
            continue
        props = _read_spiff_props(child)
        out.append({
            "id": child.get("id"),
            "name": child.get("name") or child.get("id"),
            "tier": tier,
            "owner_primary": props.get("owner_primary", ""),
            "owner_secondary": props.get("owner_secondary", ""),
            "poc": props.get("poc", ""),
            "completed": props.get("completed", "0"),
            "total": props.get("total", "0"),
            "_node": child,
        })
    return out


def _build_project_tree(xml: str, lineage_id: str) -> dict:
    """Return {project_name, stages: [{..., children: [HL, ...]}]} where each
    HL has children=[leaf...] and each leaf has submitted=true|false from
    the submissions table."""
    root = ET.fromstring(xml)
    proc = root.find(f"{{{BPMN_NS}}}process")
    coll = root.find(f"{{{BPMN_NS}}}collaboration")
    project_name = ""
    if coll is not None:
        part = coll.find(f"{{{BPMN_NS}}}participant")
        if part is not None:
            project_name = part.get("name") or ""
    if not project_name and proc is not None:
        project_name = proc.get("name") or proc.get("id") or ""

    # latest submission per task in this lineage
    submitted_ids = set()
    submission_data = {}
    with db() as conn:
        rows = conn.execute(
            """SELECT task_id, MAX(submitted_at) AS at FROM submissions
                 WHERE lineage_id = ? GROUP BY task_id""",
            (lineage_id,),
        ).fetchall()
        for r in rows:
            submitted_ids.add(r["task_id"])
        rows2 = conn.execute(
            """SELECT s.task_id, s.form_data, s.submitted_by, s.submitted_at
                 FROM submissions s
                 WHERE s.lineage_id = ?
                 ORDER BY s.submitted_at ASC""",
            (lineage_id,),
        ).fetchall()
        for r in rows2:
            submission_data[r["task_id"]] = {
                "form_data": r["form_data"],
                "submitted_by": r["submitted_by"],
                "submitted_at": r["submitted_at"],
            }

    def deco_leaf(leaf):
        leaf["submitted"] = leaf["id"] in submitted_ids
        if leaf["submitted"]:
            leaf["submission"] = submission_data.get(leaf["id"])
        # collapse status to live state
        leaf["live_status"] = "done" if leaf["submitted"] else (leaf["status"] or "pending")
        return leaf

    stages = []
    if proc is None:
        return {"project_name": project_name, "stages": []}

    for stage in _walk_subprocesses(proc, "stage"):
        s_node = stage.pop("_node")
        hls = []
        for hl in _walk_subprocesses(s_node, "hl"):
            hl_node = hl.pop("_node")
            leaves = [deco_leaf(l) for l in _walk_for_leaves(hl_node)]
            done = sum(1 for l in leaves if l["submitted"])
            hl["children"] = leaves
            hl["completed_live"] = done
            hl["total_live"] = len(leaves)
            hls.append(hl)
        stage_done = sum(h["completed_live"] for h in hls)
        stage_total = sum(h["total_live"] for h in hls)
        stage["children"] = hls
        stage["completed_live"] = stage_done
        stage["total_live"] = stage_total
        stages.append(stage)

    return {"project_name": project_name, "stages": stages}


@app.get("/api/project/<lineage_id>/tree")
def project_tree(lineage_id):
    vid, xml = _latest_version_xml(lineage_id)
    if not xml:
        return jsonify({"error": "lineage not found or empty"}), 404
    try:
        tree = _build_project_tree(xml, lineage_id)
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500
    tree["lineage_id"] = lineage_id
    tree["version_id"] = vid
    return jsonify(tree)


@app.get("/api/project/<lineage_id>/task/<task_id>/form")
def project_task_form(lineage_id, task_id):
    """Return the JSON Schema attached to a leaf task, plus any prior submission."""
    _, xml = _latest_version_xml(lineage_id)
    if not xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse: {e}"}), 500
    # find the task by id anywhere in the tree
    target = None
    for el in root.iter():
        if el.get("id") == task_id:
            target = el
            break
    if target is None:
        return jsonify({"error": f"task {task_id} not found"}), 404
    props = _read_spiff_props(target)
    schema_path = props.get("formJsonSchemaFilename")
    schema = None
    if schema_path:
        # safe-resolve under bpmn-app/
        candidate = (APP_DIR / schema_path).resolve()
        if APP_DIR.resolve() in candidate.parents and candidate.exists():
            try:
                schema = json.loads(candidate.read_text())
            except Exception as e:
                return jsonify({"error": f"could not load form: {e}"}), 500
    # latest submission (if any)
    with db() as conn:
        row = conn.execute(
            """SELECT form_data, submitted_by, submitted_at FROM submissions
                 WHERE lineage_id = ? AND task_id = ?
                 ORDER BY submitted_at DESC LIMIT 1""",
            (lineage_id, task_id),
        ).fetchone()
    last = None
    if row:
        last = {
            "form_data": json.loads(row["form_data"]) if row["form_data"] else {},
            "submitted_by": row["submitted_by"],
            "submitted_at": row["submitted_at"],
        }
    return jsonify({
        "task_id": task_id,
        "task_name": target.get("name") or task_id,
        "task_type": target.tag.split("}", 1)[1] if "}" in target.tag else target.tag,
        "owner_primary": props.get("owner_primary", ""),
        "poc": props.get("poc", ""),
        "schema": schema,
        "last_submission": last,
        "app_link": props.get("app_link", ""),
        "notes": _read_documentation(target),
    })


# register namespace prefixes so ET serialization preserves bpmn:/spiff:/etc
# instead of generating ns0:/ns1: aliases
ET.register_namespace("bpmn", BPMN_NS)
ET.register_namespace("spiffworkflow", SPIFF_NS)
ET.register_namespace("bpmndi", "http://www.omg.org/spec/BPMN/20100524/DI")
ET.register_namespace("dc", "http://www.omg.org/spec/DD/20100524/DC")
ET.register_namespace("di", "http://www.omg.org/spec/DD/20100524/DI")
ET.register_namespace("xsi", "http://www.w3.org/2001/XMLSchema-instance")


def _set_spiff_prop(node, name: str, value: str) -> None:
    """Find or create a spiffworkflow:property under node's
    bpmn:extensionElements > spiffworkflow:properties block."""
    ext = node.find(f"{{{BPMN_NS}}}extensionElements")
    if ext is None:
        ext = ET.SubElement(node, f"{{{BPMN_NS}}}extensionElements")
        # make sure it's the first child so it precedes flow refs
        node.remove(ext)
        node.insert(0, ext)
    props = ext.find(f"{{{SPIFF_NS}}}properties")
    if props is None:
        props = ET.SubElement(ext, f"{{{SPIFF_NS}}}properties")
    for p in props.findall(f"{{{SPIFF_NS}}}property"):
        if p.get("name") == name:
            p.set("value", value)
            return
    p = ET.SubElement(props, f"{{{SPIFF_NS}}}property")
    p.set("name", name)
    p.set("value", value)


def _find_with_chain(node, task_id: str):
    """DFS that returns the ancestor chain [root, ..., parent, target] or None."""
    for child in list(node):
        if child.get("id") == task_id:
            return [node, child]
        sub = _find_with_chain(child, task_id)
        if sub is not None:
            return [node] + sub
    return None


def _is_node_done(node) -> bool:
    """A node is 'done' if it's a leaf task with status=done, or a
    subProcess whose completed >= total (and total > 0)."""
    local = node.tag.split("}", 1)[1] if "}" in node.tag else node.tag
    props = _read_spiff_props(node)
    if local in LEAF_TAGS:
        return props.get("status") == "done"
    if local == "subProcess":
        try:
            c = int(props.get("completed") or "0")
            t = int(props.get("total") or "0")
        except ValueError:
            return False
        return t > 0 and c >= t
    return False


def _recompute_subprocess_counters(node) -> None:
    """Post-order walk: for each subProcess, set `completed` to the count of
    its immediate done children (leaves with status=done OR subProcesses with
    completed >= total). `total` is left alone (it's the modeling-time count)."""
    for child in list(node):
        _recompute_subprocess_counters(child)
    local = node.tag.split("}", 1)[1] if "}" in node.tag else node.tag
    if local == "subProcess":
        done = 0
        for child in list(node):
            clocal = child.tag.split("}", 1)[1] if "}" in child.tag else child.tag
            if clocal == "subProcess" or clocal in LEAF_TAGS:
                if _is_node_done(child):
                    done += 1
        _set_spiff_prop(node, "completed", str(done))


def _mutate_bpmn_mark_done(xml: str, task_id: str) -> tuple[str, bool, str | None]:
    """Set status=done on the leaf, then recompute `completed` counters on
    every subProcess in the document. Idempotent: re-marking an already-done
    task returns the original XML unchanged."""
    root = ET.fromstring(xml)
    chain = _find_with_chain(root, task_id)
    if not chain:
        return xml, False, None
    target = chain[-1]
    name = target.get("name") or task_id
    if _read_spiff_props(target).get("status") == "done":
        return xml, True, name
    _set_spiff_prop(target, "status", "done")
    proc = root.find(f"{{{BPMN_NS}}}process")
    if proc is not None:
        _recompute_subprocess_counters(proc)
    body = ET.tostring(root, encoding="unicode")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n' + body), False, name


# --------------------------------------------- structural mutators
# Add / remove / reorder leaves inside an HL subProcess. Each operation
# preserves a linear in→out chain (one incoming flow, one outgoing flow per
# leaf) — non-linear HLs (with gateways) raise ValueError so the mobile UI
# can surface a friendly error rather than corrupt the chain.

BPMNDI_NS = "http://www.omg.org/spec/BPMN/20100524/DI"
DC_NS = "http://www.omg.org/spec/DD/20100524/DC"
DI_NS = "http://www.omg.org/spec/DD/20100524/DI"


def _local(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


def _short_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def _flow_in(parent, target_id: str):
    """Return the bpmn:sequenceFlow child of `parent` whose targetRef matches.
    Assumes only one such flow (linear chain assumption)."""
    for f in parent.findall(f"{{{BPMN_NS}}}sequenceFlow"):
        if f.get("targetRef") == target_id:
            return f
    return None


def _flow_out(parent, source_id: str):
    for f in parent.findall(f"{{{BPMN_NS}}}sequenceFlow"):
        if f.get("sourceRef") == source_id:
            return f
    return None


def _flows_into(parent, target_id: str) -> list:
    return [f for f in parent.findall(f"{{{BPMN_NS}}}sequenceFlow")
            if f.get("targetRef") == target_id]


def _flows_outof(parent, source_id: str) -> list:
    return [f for f in parent.findall(f"{{{BPMN_NS}}}sequenceFlow")
            if f.get("sourceRef") == source_id]


def _set_flow_endpoint_text(node, side: str, old_flow_id: str, new_flow_id: str) -> None:
    """Update node's <bpmn:incoming>/<bpmn:outgoing> child whose text == old_flow_id."""
    tag = f"{{{BPMN_NS}}}{side}"
    for child in node.findall(tag):
        if (child.text or "").strip() == old_flow_id:
            child.text = new_flow_id
            return


def _di_plane_for(root, plane_element_id: str):
    for plane in root.iter(f"{{{BPMNDI_NS}}}BPMNPlane"):
        if plane.get("bpmnElement") == plane_element_id:
            return plane
    return None


def _di_shape_for(root, element_id: str):
    for shape in root.iter(f"{{{BPMNDI_NS}}}BPMNShape"):
        if shape.get("bpmnElement") == element_id:
            return shape
    return None


def _di_edge_for(root, element_id: str):
    for edge in root.iter(f"{{{BPMNDI_NS}}}BPMNEdge"):
        if edge.get("bpmnElement") == element_id:
            return edge
    return None


def _shape_bounds(shape):
    if shape is None:
        return None
    b = shape.find(f"{{{DC_NS}}}Bounds")
    if b is None:
        return None
    try:
        return {
            "x": float(b.get("x", "0")),
            "y": float(b.get("y", "0")),
            "w": float(b.get("width", "0")),
            "h": float(b.get("height", "0")),
        }
    except ValueError:
        return None


def _mutate_add_leaf(xml: str, hl_id: str, leaf_name: str, leaf_type: str = "userTask",
                    owner_primary: str = "", poc: str = "") -> tuple[str, str]:
    """Append a new leaf at the end of the HL's linear chain (just before its
    EndEvent). Returns (new_xml, new_leaf_id)."""
    if leaf_type not in LEAF_TAGS:
        leaf_type = "userTask"
    root = ET.fromstring(xml)
    chain = _find_with_chain(root, hl_id)
    if not chain:
        raise ValueError(f"HL {hl_id} not found")
    hl = chain[-1]
    if _local(hl.tag) != "subProcess":
        raise ValueError(f"{hl_id} is not a subProcess")

    end = hl.find(f"{{{BPMN_NS}}}endEvent")
    if end is None:
        raise ValueError(f"HL {hl_id} has no endEvent")
    end_id = end.get("id")

    in_flows = _flows_into(hl, end_id)
    if len(in_flows) != 1:
        raise ValueError(f"HL {hl_id} endEvent has {len(in_flows)} incoming flows; non-linear, can't auto-append")
    incoming_flow = in_flows[0]
    incoming_flow_id = incoming_flow.get("id")

    new_leaf_id = _short_id("UserTask" if leaf_type == "userTask" else leaf_type[0].upper() + leaf_type[1:])
    new_flow_id = _short_id("Flow")

    # Build the new leaf node
    new_leaf = ET.Element(f"{{{BPMN_NS}}}{leaf_type}", {"id": new_leaf_id, "name": leaf_name})
    ext = ET.SubElement(new_leaf, f"{{{BPMN_NS}}}extensionElements")
    props = ET.SubElement(ext, f"{{{SPIFF_NS}}}properties")
    for k, v in [("tier", "leaf"), ("status", "pending"),
                 ("owner_primary", owner_primary), ("poc", poc)]:
        if v:
            p = ET.SubElement(props, f"{{{SPIFF_NS}}}property")
            p.set("name", k)
            p.set("value", v)
    inc = ET.SubElement(new_leaf, f"{{{BPMN_NS}}}incoming")
    inc.text = incoming_flow_id
    outg = ET.SubElement(new_leaf, f"{{{BPMN_NS}}}outgoing")
    outg.text = new_flow_id

    # Insert new leaf into hl just before the endEvent (preserve doc order)
    hl_children = list(hl)
    end_index = hl_children.index(end)
    hl.insert(end_index, new_leaf)

    # Retarget the existing flow to point at the new leaf
    incoming_flow.set("targetRef", new_leaf_id)

    # Add a new flow from new leaf to end
    new_flow = ET.Element(f"{{{BPMN_NS}}}sequenceFlow", {
        "id": new_flow_id, "sourceRef": new_leaf_id, "targetRef": end_id,
    })
    hl.append(new_flow)

    # Update endEvent's <incoming> child to point at the new flow
    _set_flow_endpoint_text(end, "incoming", incoming_flow_id, new_flow_id)

    # Bump HL total
    cur_total = int(_read_spiff_props(hl).get("total", "0") or "0")
    _set_spiff_prop(hl, "total", str(cur_total + 1))

    # Minimal DI: add a BPMNShape for the new leaf, positioned just below
    # whatever the previous-last leaf was (so it shows up somewhere visible).
    plane = _di_plane_for(root, hl_id)
    if plane is not None:
        end_shape = _di_shape_for(root, end_id)
        end_b = _shape_bounds(end_shape) if end_shape is not None else None
        # Try to find the bounds of the node feeding into the (previous) endEvent
        prev_node_id = incoming_flow.get("sourceRef")
        prev_shape = _di_shape_for(root, prev_node_id)
        prev_b = _shape_bounds(prev_shape) if prev_shape is not None else None
        if end_b is not None:
            x = end_b["x"] - 130.0
            y = end_b["y"] - 30.0
            w, h = 100.0, 80.0
        elif prev_b is not None:
            x = prev_b["x"] + prev_b["w"] + 50.0
            y = prev_b["y"]
            w, h = 100.0, 80.0
        else:
            x, y, w, h = 200.0, 200.0, 100.0, 80.0
        shape = ET.SubElement(plane, f"{{{BPMNDI_NS}}}BPMNShape", {
            "id": new_leaf_id + "_di", "bpmnElement": new_leaf_id,
        })
        ET.SubElement(shape, f"{{{DC_NS}}}Bounds", {
            "x": f"{x}", "y": f"{y}", "width": f"{w}", "height": f"{h}",
        })
        # And a BPMNEdge for the new flow
        edge = ET.SubElement(plane, f"{{{BPMNDI_NS}}}BPMNEdge", {
            "id": new_flow_id + "_di", "bpmnElement": new_flow_id,
        })
        # Two waypoints — coarse but renderable
        ET.SubElement(edge, f"{{{DI_NS}}}waypoint", {"x": f"{x + w}", "y": f"{y + h/2}"})
        if end_b is not None:
            ET.SubElement(edge, f"{{{DI_NS}}}waypoint", {"x": f"{end_b['x']}", "y": f"{end_b['y'] + end_b['h']/2}"})
        else:
            ET.SubElement(edge, f"{{{DI_NS}}}waypoint", {"x": f"{x + w + 80}", "y": f"{y + h/2}"})

    proc = root.find(f"{{{BPMN_NS}}}process")
    if proc is not None:
        _recompute_subprocess_counters(proc)
    out = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")
    return out, new_leaf_id


def _mutate_remove_leaf(xml: str, leaf_id: str) -> tuple[str, str]:
    """Remove a leaf and stitch the chain. Returns (new_xml, leaf_name).
    Refuses if the leaf isn't on a simple linear chain (one in, one out)."""
    root = ET.fromstring(xml)
    chain = _find_with_chain(root, leaf_id)
    if not chain or len(chain) < 2:
        raise ValueError(f"leaf {leaf_id} not found")
    leaf = chain[-1]
    hl = chain[-2]
    if _local(hl.tag) != "subProcess":
        raise ValueError(f"parent of {leaf_id} is not a subProcess")
    if _local(leaf.tag) not in LEAF_TAGS:
        raise ValueError(f"{leaf_id} is not a leaf task")

    in_flows = _flows_into(hl, leaf_id)
    out_flows = _flows_outof(hl, leaf_id)
    if len(in_flows) != 1 or len(out_flows) != 1:
        raise ValueError(f"{leaf_id} has non-linear flow ({len(in_flows)} in / {len(out_flows)} out); cannot auto-remove")
    in_flow = in_flows[0]
    out_flow = out_flows[0]

    next_node_id = out_flow.get("targetRef")
    next_node = None
    for c in hl:
        if c.get("id") == next_node_id:
            next_node = c
            break

    leaf_name = leaf.get("name") or leaf_id

    # Stitch: in_flow now skips the leaf and points at the next node
    in_flow.set("targetRef", next_node_id)
    if next_node is not None:
        _set_flow_endpoint_text(next_node, "incoming", out_flow.get("id"), in_flow.get("id"))

    # Remove the leaf and its outgoing flow from the model
    hl.remove(leaf)
    hl.remove(out_flow)

    # Remove DI shape + edge (the stale edge for in_flow keeps its DI but its
    # endpoint waypoint may now overshoot — bpmn-js will re-route on import)
    plane = _di_plane_for(root, hl.get("id"))
    if plane is not None:
        ds = _di_shape_for(root, leaf_id)
        if ds is not None:
            plane.remove(ds)
        de = _di_edge_for(root, out_flow.get("id"))
        if de is not None:
            plane.remove(de)

    # Decrement total
    cur_total = int(_read_spiff_props(hl).get("total", "0") or "0")
    if cur_total > 0:
        _set_spiff_prop(hl, "total", str(cur_total - 1))

    proc = root.find(f"{{{BPMN_NS}}}process")
    if proc is not None:
        _recompute_subprocess_counters(proc)
    out = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")
    return out, leaf_name


def _mutate_set_app_link(xml: str, leaf_id: str, url: str) -> tuple[str, str, str]:
    """Set or clear the `app_link` spiff property on a leaf. Returns
    (new_xml, leaf_name, normalized_url). Empty/blank url removes the prop."""
    url = (url or "").strip()
    root = ET.fromstring(xml)
    chain = _find_with_chain(root, leaf_id)
    if not chain:
        raise ValueError(f"leaf {leaf_id} not found")
    leaf = chain[-1]
    if _local(leaf.tag) not in LEAF_TAGS and _local(leaf.tag) != "subProcess":
        raise ValueError(f"{leaf_id} is not a task")
    if url:
        # Tolerant URL guard: accept http/https/mailto/custom scheme + paths.
        # Bounce anything that looks like a script: scheme to avoid XSS-via-link.
        lower = url.lower()
        if lower.startswith("javascript:") or lower.startswith("data:"):
            raise ValueError("unsupported URL scheme")
        _set_spiff_prop(leaf, "app_link", url)
    else:
        # remove the prop entirely
        ext = leaf.find(f"{{{BPMN_NS}}}extensionElements")
        if ext is not None:
            props = ext.find(f"{{{SPIFF_NS}}}properties")
            if props is not None:
                for p in list(props.findall(f"{{{SPIFF_NS}}}property")):
                    if p.get("name") == "app_link":
                        props.remove(p)
    out = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")
    return out, leaf.get("name") or leaf_id, url


def _mutate_set_notes(xml: str, leaf_id: str, notes: str) -> tuple[str, str]:
    """Set or clear bpmn:documentation on a leaf. Returns (new_xml, leaf_name)."""
    root = ET.fromstring(xml)
    chain = _find_with_chain(root, leaf_id)
    if not chain:
        raise ValueError(f"leaf {leaf_id} not found")
    leaf = chain[-1]
    if _local(leaf.tag) not in LEAF_TAGS and _local(leaf.tag) != "subProcess":
        raise ValueError(f"{leaf_id} is not a task")
    _set_documentation(leaf, notes or "")
    out = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")
    return out, leaf.get("name") or leaf_id


def _all_leaves_in_doc_order(root) -> list:
    """DFS through the BPMN model in document order, returning every leaf-task
    element we encounter."""
    out = []
    def walk(node):
        for c in node:
            if not c.tag.startswith(f"{{{BPMN_NS}}}"):
                continue
            local = _local(c.tag)
            if local in LEAF_TAGS and c.get("id"):
                out.append(c)
            else:
                walk(c)
    walk(root)
    return out


def _project_name_from_xml(xml: str) -> str:
    try:
        root = ET.fromstring(xml)
        p = root.find(f".//{{{BPMN_NS}}}participant")
        if p is not None and p.get("name"):
            return p.get("name")
        proc = root.find(f".//{{{BPMN_NS}}}process")
        if proc is not None and proc.get("name"):
            return proc.get("name")
    except ET.ParseError:
        pass
    return "GeoCam project"


def _dispatch_handoff_notifications(*, lineage_id: str, completed_leaf_id: str,
                                    new_xml: str) -> int:
    """After a leaf flips to done, find the next not-done leaf in document
    order. If its owner_primary differs from the just-completed leaf's owner,
    that's a handoff — email primary + secondary owners (resolved via the
    users table). Returns the number of notification records created."""
    try:
        root = ET.fromstring(new_xml)
    except ET.ParseError:
        return 0

    leaves = _all_leaves_in_doc_order(root)
    completed_idx = next(
        (i for i, l in enumerate(leaves) if l.get("id") == completed_leaf_id),
        -1,
    )
    if completed_idx < 0:
        return 0
    completed = leaves[completed_idx]
    completed_owner = _read_spiff_props(completed).get("owner_primary", "")

    next_leaf = None
    for j in range(completed_idx + 1, len(leaves)):
        if _read_spiff_props(leaves[j]).get("status") != "done":
            next_leaf = leaves[j]
            break
    if next_leaf is None:
        return 0
    next_props = _read_spiff_props(next_leaf)
    next_primary = next_props.get("owner_primary", "")
    next_secondary = next_props.get("owner_secondary", "")

    # Handoff iff the primary owner has changed.
    if next_primary and next_primary == completed_owner:
        return 0

    project_name = _project_name_from_xml(new_xml)
    completed_name = completed.get("name") or completed_leaf_id
    next_id = next_leaf.get("id")
    next_name = next_leaf.get("name") or next_id
    next_app_link = next_props.get("app_link", "")
    next_notes = _read_documentation(next_leaf)

    sent = 0
    seen_emails = set()
    for role in [next_primary, next_secondary]:
        if not role:
            continue
        for u in _users_for_role(role):
            email = (u.get("email") or "").strip()
            if not email or email.lower() in seen_emails:
                continue
            seen_emails.add(email.lower())
            subject = f"[GeoCam · {project_name}] You have a new task: {next_name}"
            body_lines = [
                f"Hi {u.get('name') or email},",
                "",
                f"A task in '{project_name}' is now ready for you (assigned to {role}):",
                "",
                f"  • {next_name}",
            ]
            if next_notes:
                body_lines += ["", "Notes:", next_notes]
            if next_app_link:
                body_lines += ["", f"Open in app: {next_app_link}"]
            body_lines += [
                "",
                f"Open the checklist: /m#p={lineage_id}&f={next_id}",
                "",
                "— GeoCam",
            ]
            body = "\n".join(body_lines)
            status, err = _send_email(email, subject, body)
            _record_notification(
                lineage_id=lineage_id,
                task_id=next_id,
                task_name=next_name,
                to_email=email,
                to_name=u.get("name"),
                role=role,
                subject=subject,
                body=body,
                status=status,
                error=err,
            )
            sent += 1
    return sent


def _mutate_rename_leaf(xml: str, leaf_id: str, new_name: str) -> tuple[str, str, str]:
    """Update a leaf's name attribute. Returns (new_xml, old_name, new_name)."""
    if not new_name or not new_name.strip():
        raise ValueError("name required")
    new_name = new_name.strip()[:200]
    root = ET.fromstring(xml)
    chain = _find_with_chain(root, leaf_id)
    if not chain:
        raise ValueError(f"leaf {leaf_id} not found")
    leaf = chain[-1]
    if _local(leaf.tag) not in LEAF_TAGS and _local(leaf.tag) != "subProcess":
        raise ValueError(f"{leaf_id} is not a renamable element")
    old_name = leaf.get("name") or leaf_id
    if old_name == new_name:
        return xml, old_name, new_name
    leaf.set("name", new_name)
    out = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")
    return out, old_name, new_name


def _mutate_move_leaf(xml: str, leaf_id: str, direction: str) -> tuple[str, str]:
    """Reorder a leaf one position up or down within its HL. Updates document
    order so the mobile checklist (which iterates in doc order) reflects the
    swap; the BPMN flow chain is left as-is (visually the diagram may show a
    back-track until re-laid-out via AI chat)."""
    if direction not in ("up", "down"):
        raise ValueError("direction must be 'up' or 'down'")
    root = ET.fromstring(xml)
    chain = _find_with_chain(root, leaf_id)
    if not chain or len(chain) < 2:
        raise ValueError(f"leaf {leaf_id} not found")
    leaf = chain[-1]
    hl = chain[-2]
    if _local(hl.tag) != "subProcess":
        raise ValueError(f"parent of {leaf_id} is not a subProcess")

    leaves = [c for c in hl if _local(c.tag) in LEAF_TAGS]
    if leaf not in leaves:
        raise ValueError(f"{leaf_id} not found in HL leaves")
    idx = leaves.index(leaf)
    target_idx = idx - 1 if direction == "up" else idx + 1
    if target_idx < 0 or target_idx >= len(leaves):
        raise ValueError(f"cannot move {direction} — already at edge")
    other = leaves[target_idx]

    leaf_pos = list(hl).index(leaf)
    other_pos = list(hl).index(other)
    if leaf_pos < other_pos:
        hl.remove(other)
        hl.insert(leaf_pos, other)
    else:
        hl.remove(leaf)
        hl.insert(other_pos, leaf)

    leaf_name = leaf.get("name") or leaf_id
    out = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")
    return out, leaf_name


def _save_after_mutation(lineage_id: str, parent_vid, new_xml: str, summary: str):
    return _save_version(
        lineage_id=lineage_id,
        parent_id=parent_vid,
        summary=summary,
        xml=new_xml,
        provider="checklist-edit",
        llm_model="",
    )


@app.post("/api/project/<lineage_id>/task/<task_id>/submit")
def project_task_submit(lineage_id, task_id):
    data = request.get_json(silent=True) or {}
    form_data = data.get("form_data") or {}
    submitted_by = (data.get("submitted_by") or "").strip()[:120]
    now = _now_iso()

    with db() as conn:
        cur = conn.execute(
            """INSERT INTO submissions (lineage_id, task_id, form_data, submitted_by, submitted_at)
                 VALUES (?, ?, ?, ?, ?)""",
            (lineage_id, task_id, json.dumps(form_data), submitted_by, now),
        )
        conn.commit()
        sid = cur.lastrowid

    # update the BPMN: flip the leaf's status to done, bump parent counters,
    # save as a new version. Idempotent — re-submitting an already-done task
    # records a new submission row but does NOT create a new BPMN version.
    parent_vid, latest_xml = _latest_version_xml(lineage_id)
    bpmn_version_id = None
    bpmn_changed = False
    task_name = task_id
    if latest_xml:
        try:
            new_xml, was_done, task_name = _mutate_bpmn_mark_done(latest_xml, task_id)
        except ET.ParseError as e:
            return jsonify({
                "submission_id": sid, "lineage_id": lineage_id, "task_id": task_id,
                "submitted_by": submitted_by, "submitted_at": now,
                "bpmn_update_error": f"parse error: {e}",
            })
        if not was_done and new_xml != latest_xml:
            saved = _save_version(
                lineage_id=lineage_id,
                parent_id=parent_vid,
                summary=f"Checked off: {task_name}",
                xml=new_xml,
                user_prompt=f"Submitted by {submitted_by}" if submitted_by else None,
                provider="checklist",
                llm_model="",
            )
            bpmn_version_id = saved["version_id"]
            bpmn_changed = True

    # Fire handoff notifications. Failures here are logged but never break the
    # submission response — the user already saw their task get checked off.
    notifications_sent = 0
    if bpmn_changed:
        try:
            notifications_sent = _dispatch_handoff_notifications(
                lineage_id=lineage_id,
                completed_leaf_id=task_id,
                new_xml=new_xml,
            )
        except Exception as e:
            app.logger.warning("notification dispatch failed for %s: %s", task_id, e)

    return jsonify({
        "submission_id": sid,
        "lineage_id": lineage_id,
        "task_id": task_id,
        "task_name": task_name,
        "submitted_by": submitted_by,
        "submitted_at": now,
        "bpmn_changed": bpmn_changed,
        "bpmn_version_id": bpmn_version_id,
        "notifications_sent": notifications_sent,
    })


@app.post("/api/project/<lineage_id>/hl/<hl_id>/leaves")
def project_add_leaf(lineage_id, hl_id):
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    leaf_type = (data.get("type") or "userTask").strip() or "userTask"
    owner_primary = (data.get("owner_primary") or "").strip()
    poc = (data.get("poc") or "").strip()

    parent_vid, latest_xml = _latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, new_leaf_id = _mutate_add_leaf(
            latest_xml, hl_id, name, leaf_type=leaf_type,
            owner_primary=owner_primary, poc=poc,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500

    saved = _save_after_mutation(
        lineage_id, parent_vid, new_xml,
        summary=f"Added step '{name}' to {hl_id}",
    )
    return jsonify({**saved, "leaf_id": new_leaf_id})


@app.post("/api/project/<lineage_id>/leaf/<task_id>/remove")
def project_remove_leaf(lineage_id, task_id):
    parent_vid, latest_xml = _latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, leaf_name = _mutate_remove_leaf(latest_xml, task_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500

    saved = _save_after_mutation(
        lineage_id, parent_vid, new_xml,
        summary=f"Removed step '{leaf_name}'",
    )
    return jsonify(saved)


@app.post("/api/project/<lineage_id>/leaf/<task_id>/app-link")
def project_set_app_link(lineage_id, task_id):
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()

    parent_vid, latest_xml = _latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, leaf_name, normalized = _mutate_set_app_link(latest_xml, task_id, url)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500

    summary = (f"Set app link on '{leaf_name}'" if normalized
               else f"Cleared app link on '{leaf_name}'")
    saved = _save_after_mutation(lineage_id, parent_vid, new_xml, summary=summary)
    return jsonify({**saved, "app_link": normalized})


@app.post("/api/project/<lineage_id>/leaf/<task_id>/notes")
def project_set_notes(lineage_id, task_id):
    data = request.get_json(silent=True) or {}
    notes = data.get("notes") or ""

    parent_vid, latest_xml = _latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, leaf_name = _mutate_set_notes(latest_xml, task_id, notes)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500

    summary = (f"Updated notes on '{leaf_name}'" if (notes or "").strip()
               else f"Cleared notes on '{leaf_name}'")
    saved = _save_after_mutation(lineage_id, parent_vid, new_xml, summary=summary)
    return jsonify(saved)


@app.post("/api/project/<lineage_id>/leaf/<task_id>/rename")
def project_rename_leaf(lineage_id, task_id):
    data = request.get_json(silent=True) or {}
    new_name = (data.get("name") or "").strip()
    if not new_name:
        return jsonify({"error": "name required"}), 400

    parent_vid, latest_xml = _latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, old_name, new_name = _mutate_rename_leaf(latest_xml, task_id, new_name)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500

    if old_name == new_name:
        return jsonify({"unchanged": True, "name": new_name})
    saved = _save_after_mutation(
        lineage_id, parent_vid, new_xml,
        summary=f"Renamed '{old_name}' → '{new_name}'",
    )
    return jsonify(saved)


@app.post("/api/project/<lineage_id>/leaf/<task_id>/move")
def project_move_leaf(lineage_id, task_id):
    data = request.get_json(silent=True) or {}
    direction = (data.get("direction") or "").strip().lower()
    if direction not in ("up", "down"):
        return jsonify({"error": "direction must be 'up' or 'down'"}), 400

    parent_vid, latest_xml = _latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, leaf_name = _mutate_move_leaf(latest_xml, task_id, direction)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500

    saved = _save_after_mutation(
        lineage_id, parent_vid, new_xml,
        summary=f"Moved '{leaf_name}' {direction}",
    )
    return jsonify(saved)


@app.route("/m")
@app.route("/mobile")
def mobile_index():
    return send_from_directory(STATIC_DIR, "mobile.html")


@app.get("/api/version/<int:version_id>")
def get_version(version_id):
    with db() as conn:
        row = conn.execute(
            """
            SELECT id, lineage_id, parent_id, name, summary, user_prompt,
                   provider, llm_model, xml, created_at
              FROM versions WHERE id = ?
            """,
            (version_id,),
        ).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404
    return jsonify(dict(row))


if __name__ == "__main__":
    init_db()
    app.run(host="0.0.0.0", port=8082, debug=False)
