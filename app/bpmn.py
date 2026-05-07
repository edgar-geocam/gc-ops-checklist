"""BPMN parsing helpers — namespaces, leaf detection, spiff property
read/write, sequence-flow lookup, BPMNDI accessors, documentation read/write.

This module is **pure**: no DB, no HTTP, no globals beyond namespace constants.
Mutators live in `app.mutators`; the project tree builder lives in `app.tree`.
Importers should expect every helper to be safe to call against an
ElementTree node parsed from a versioned BPMN payload.
"""

from __future__ import annotations

import uuid
import xml.etree.ElementTree as ET


# Namespaces — must match the templates/* XML.
BPMN_NS   = "http://www.omg.org/spec/BPMN/20100524/MODEL"
SPIFF_NS  = "http://spiffworkflow.org/bpmn/schema/1.0/core"
BPMNDI_NS = "http://www.omg.org/spec/BPMN/20100524/DI"
DC_NS     = "http://www.omg.org/spec/DD/20100524/DC"
DI_NS     = "http://www.omg.org/spec/DD/20100524/DI"

# Element tags we treat as "leaf tasks" — anything that holds a status,
# can be checked off in the mobile UI, and counts toward the parent HL's
# completed/total. SubProcess is not a leaf.
LEAF_TAGS = {
    "userTask", "manualTask", "serviceTask", "scriptTask",
    "sendTask", "receiveTask", "businessRuleTask", "task",
}

# Register prefixes so ET.tostring emits `bpmn:`/`spiff:` aliases instead of
# `ns0:`/`ns1:`. Idempotent.
ET.register_namespace("bpmn",          BPMN_NS)
ET.register_namespace("spiffworkflow", SPIFF_NS)
ET.register_namespace("bpmndi",        BPMNDI_NS)
ET.register_namespace("dc",            DC_NS)
ET.register_namespace("di",            DI_NS)
ET.register_namespace("xsi",           "http://www.w3.org/2001/XMLSchema-instance")


# ---------------------------------------------------------- tag helpers
def local_name(tag: str) -> str:
    """Strip the `{ns}` prefix from an ET tag, returning just the local name."""
    return tag.split("}", 1)[1] if "}" in tag else tag


def short_id(prefix: str) -> str:
    """Generate a new BPMN id like `UserTask_8c91ab02`."""
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


# ---------------------------------------------------------- spiff props
def read_spiff_props(node) -> dict:
    """Read all spiffworkflow:property name/value pairs declared inside a
    flow node's bpmn:extensionElements."""
    out: dict = {}
    ext = node.find(f"{{{BPMN_NS}}}extensionElements")
    if ext is None:
        return out
    for prop in ext.iter(f"{{{SPIFF_NS}}}property"):
        name = prop.get("name")
        value = prop.get("value")
        if name:
            out[name] = value
    return out


def set_spiff_prop(node, name: str, value: str) -> None:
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


def remove_spiff_prop(node, name: str) -> None:
    """Remove a single spiffworkflow:property by name (no-op if absent)."""
    ext = node.find(f"{{{BPMN_NS}}}extensionElements")
    if ext is None:
        return
    props = ext.find(f"{{{SPIFF_NS}}}properties")
    if props is None:
        return
    for p in list(props.findall(f"{{{SPIFF_NS}}}property")):
        if p.get("name") == name:
            props.remove(p)


# ---------------------------------------------------------- documentation
def read_documentation(node) -> str:
    """Return the concatenated text of all bpmn:documentation children
    (typically just one — preserves bpmn-native notes that round-trip in .bpmn)."""
    parts = []
    for d in node.findall(f"{{{BPMN_NS}}}documentation"):
        if d.text:
            parts.append(d.text)
    return "\n".join(parts)


def set_documentation(node, text: str) -> None:
    """Replace all bpmn:documentation children with a single one carrying
    `text`. Empty/whitespace-only text removes the documentation."""
    for d in list(node.findall(f"{{{BPMN_NS}}}documentation")):
        node.remove(d)
    text = (text or "").strip()
    if not text:
        return
    doc = ET.Element(f"{{{BPMN_NS}}}documentation")
    doc.text = text
    node.insert(0, doc)


# ---------------------------------------------------------- ancestor lookup
def find_with_chain(node, task_id: str):
    """DFS that returns the ancestor chain [root, ..., parent, target] or None."""
    for child in list(node):
        if child.get("id") == task_id:
            return [node, child]
        sub = find_with_chain(child, task_id)
        if sub is not None:
            return [node] + sub
    return None


# ---------------------------------------------------------- sequence flows
def flow_in(parent, target_id: str):
    """Return the single sequenceFlow whose targetRef matches (linear-chain)."""
    for f in parent.findall(f"{{{BPMN_NS}}}sequenceFlow"):
        if f.get("targetRef") == target_id:
            return f
    return None


def flow_out(parent, source_id: str):
    """Return the single sequenceFlow whose sourceRef matches (linear-chain)."""
    for f in parent.findall(f"{{{BPMN_NS}}}sequenceFlow"):
        if f.get("sourceRef") == source_id:
            return f
    return None


def flows_into(parent, target_id: str) -> list:
    return [f for f in parent.findall(f"{{{BPMN_NS}}}sequenceFlow")
            if f.get("targetRef") == target_id]


def flows_outof(parent, source_id: str) -> list:
    return [f for f in parent.findall(f"{{{BPMN_NS}}}sequenceFlow")
            if f.get("sourceRef") == source_id]


def set_flow_endpoint_text(node, side: str, old_flow_id: str, new_flow_id: str) -> None:
    """Update node's <bpmn:incoming>/<bpmn:outgoing> child whose text == old_flow_id."""
    tag = f"{{{BPMN_NS}}}{side}"
    for child in node.findall(tag):
        if (child.text or "").strip() == old_flow_id:
            child.text = new_flow_id
            return


# ---------------------------------------------------------- BPMNDI lookups
def di_plane_for(root, plane_element_id: str):
    for plane in root.iter(f"{{{BPMNDI_NS}}}BPMNPlane"):
        if plane.get("bpmnElement") == plane_element_id:
            return plane
    return None


def di_shape_for(root, element_id: str):
    for shape in root.iter(f"{{{BPMNDI_NS}}}BPMNShape"):
        if shape.get("bpmnElement") == element_id:
            return shape
    return None


def di_edge_for(root, element_id: str):
    for edge in root.iter(f"{{{BPMNDI_NS}}}BPMNEdge"):
        if edge.get("bpmnElement") == element_id:
            return edge
    return None


def shape_bounds(shape):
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


# ---------------------------------------------------------- traversal
def all_leaves_in_doc_order(root) -> list:
    """DFS through the BPMN model in document order, returning every leaf-task
    element we encounter."""
    out: list = []

    def walk(node):
        for c in node:
            if not c.tag.startswith(f"{{{BPMN_NS}}}"):
                continue
            ln = local_name(c.tag)
            if ln in LEAF_TAGS and c.get("id"):
                out.append(c)
            else:
                walk(c)

    walk(root)
    return out


def project_name_from_xml(xml: str) -> str:
    """Pull the human-readable project name from the BPMN — participant first,
    then process; falls back to a literal default."""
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
