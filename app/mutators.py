"""Structural mutations of a BPMN payload.

Every public mutator takes the current XML string and returns a new XML
string (with the standard `<?xml … ?>` prolog) plus enough metadata for the
caller to record a useful version-summary. Mutators do NOT save themselves —
that's the route layer's job via `save_after_mutation`.

Linear-chain assumption: the leaf-edit mutators (add/remove/move) refuse
non-linear flow structure (gateways, multi-in/out) with a ValueError so the
mobile UI can surface a friendly error rather than corrupt the chain.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

from .bpmn import (
    BPMN_NS,
    BPMNDI_NS,
    DC_NS,
    DI_NS,
    LEAF_TAGS,
    SPIFF_NS,
    di_edge_for,
    di_plane_for,
    di_shape_for,
    find_with_chain,
    flows_into,
    flows_outof,
    local_name,
    read_spiff_props,
    set_documentation,
    set_flow_endpoint_text,
    set_spiff_prop,
    shape_bounds,
    short_id,
)
from .tree import save_version


def _xml_out(root) -> str:
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")


# ---------------------------------------------------------- "is done" + counters
def _is_node_done(node) -> bool:
    """A node is 'done' if it's a leaf with status=done, or a subProcess
    whose completed >= total (and total > 0)."""
    ln = local_name(node.tag)
    props = read_spiff_props(node)
    if ln in LEAF_TAGS:
        return props.get("status") == "done"
    if ln == "subProcess":
        try:
            c = int(props.get("completed") or "0")
            t = int(props.get("total") or "0")
        except ValueError:
            return False
        return t > 0 and c >= t
    return False


def _recompute_subprocess_counters(node) -> None:
    """Post-order walk: for each subProcess, set `completed` to the count of
    its immediate done children. `total` is left alone."""
    for child in list(node):
        _recompute_subprocess_counters(child)
    if local_name(node.tag) == "subProcess":
        done = 0
        for child in list(node):
            ln = local_name(child.tag)
            if ln == "subProcess" or ln in LEAF_TAGS:
                if _is_node_done(child):
                    done += 1
        set_spiff_prop(node, "completed", str(done))


# ---------------------------------------------------------- mark done
def mutate_mark_done(xml: str, task_id: str) -> tuple[str, bool, str | None]:
    """Set status=done on the leaf, then recompute parent counters. Idempotent
    — re-marking an already-done task returns the original XML unchanged."""
    root = ET.fromstring(xml)
    chain = find_with_chain(root, task_id)
    if not chain:
        return xml, False, None
    target = chain[-1]
    name = target.get("name") or task_id
    if read_spiff_props(target).get("status") == "done":
        return xml, True, name
    set_spiff_prop(target, "status", "done")
    proc = root.find(f"{{{BPMN_NS}}}process")
    if proc is not None:
        _recompute_subprocess_counters(proc)
    return _xml_out(root), False, name


# ---------------------------------------------------------- add leaf
def mutate_add_leaf(xml: str, hl_id: str, leaf_name: str,
                    leaf_type: str = "userTask",
                    owner_primary: str = "", poc: str = "",
                    expected_action: str = "", capture_mode: str = "",
                    assignee: str = "", cadence: str = "",
                    is_hard_stop: bool = False) -> tuple[str, str]:
    """Append a new leaf at the end of the HL's linear chain (just before its
    EndEvent). Optional kwargs pre-fill spiff properties used by the palette
    and the Action Log (expected_action / capture_mode / assignee / cadence /
    is_hard_stop). Returns (new_xml, new_leaf_id)."""
    if leaf_type not in LEAF_TAGS:
        leaf_type = "userTask"
    root = ET.fromstring(xml)
    chain = find_with_chain(root, hl_id)
    if not chain:
        raise ValueError(f"HL {hl_id} not found")
    hl = chain[-1]
    if local_name(hl.tag) != "subProcess":
        raise ValueError(f"{hl_id} is not a subProcess")

    end = hl.find(f"{{{BPMN_NS}}}endEvent")
    if end is None:
        raise ValueError(f"HL {hl_id} has no endEvent")
    end_id = end.get("id")

    in_flows = flows_into(hl, end_id)
    if len(in_flows) != 1:
        raise ValueError(f"HL {hl_id} endEvent has {len(in_flows)} incoming flows; non-linear, can't auto-append")
    incoming_flow = in_flows[0]
    incoming_flow_id = incoming_flow.get("id")

    new_leaf_id = short_id("UserTask" if leaf_type == "userTask"
                           else leaf_type[0].upper() + leaf_type[1:])
    new_flow_id = short_id("Flow")

    new_leaf = ET.Element(f"{{{BPMN_NS}}}{leaf_type}", {"id": new_leaf_id, "name": leaf_name})
    ext = ET.SubElement(new_leaf, f"{{{BPMN_NS}}}extensionElements")
    props_el = ET.SubElement(ext, f"{{{SPIFF_NS}}}properties")
    spiff_pairs = [
        ("tier", "leaf"),
        ("status", "pending"),
        ("owner_primary", owner_primary),
        ("poc", poc),
        ("expected_action", expected_action),
        ("capture_mode", capture_mode),
        ("assignee", assignee),
        ("cadence", cadence),
    ]
    if is_hard_stop:
        spiff_pairs.append(("is_hard_stop", "true"))
    for k, v in spiff_pairs:
        if v:
            p = ET.SubElement(props_el, f"{{{SPIFF_NS}}}property")
            p.set("name", k)
            p.set("value", v)
    inc = ET.SubElement(new_leaf, f"{{{BPMN_NS}}}incoming")
    inc.text = incoming_flow_id
    outg = ET.SubElement(new_leaf, f"{{{BPMN_NS}}}outgoing")
    outg.text = new_flow_id

    end_index = list(hl).index(end)
    hl.insert(end_index, new_leaf)
    incoming_flow.set("targetRef", new_leaf_id)

    new_flow = ET.Element(f"{{{BPMN_NS}}}sequenceFlow", {
        "id": new_flow_id, "sourceRef": new_leaf_id, "targetRef": end_id,
    })
    hl.append(new_flow)
    set_flow_endpoint_text(end, "incoming", incoming_flow_id, new_flow_id)

    cur_total = int(read_spiff_props(hl).get("total", "0") or "0")
    set_spiff_prop(hl, "total", str(cur_total + 1))

    # Minimal DI: place a shape in the HL's plane next to the EndEvent.
    plane = di_plane_for(root, hl_id)
    if plane is not None:
        end_shape = di_shape_for(root, end_id)
        end_b = shape_bounds(end_shape) if end_shape is not None else None
        prev_node_id = incoming_flow.get("sourceRef")
        prev_shape = di_shape_for(root, prev_node_id)
        prev_b = shape_bounds(prev_shape) if prev_shape is not None else None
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
        edge = ET.SubElement(plane, f"{{{BPMNDI_NS}}}BPMNEdge", {
            "id": new_flow_id + "_di", "bpmnElement": new_flow_id,
        })
        ET.SubElement(edge, f"{{{DI_NS}}}waypoint", {"x": f"{x + w}", "y": f"{y + h/2}"})
        if end_b is not None:
            ET.SubElement(edge, f"{{{DI_NS}}}waypoint", {"x": f"{end_b['x']}", "y": f"{end_b['y'] + end_b['h']/2}"})
        else:
            ET.SubElement(edge, f"{{{DI_NS}}}waypoint", {"x": f"{x + w + 80}", "y": f"{y + h/2}"})

    proc = root.find(f"{{{BPMN_NS}}}process")
    if proc is not None:
        _recompute_subprocess_counters(proc)
    return _xml_out(root), new_leaf_id


# ---------------------------------------------------------- palette helpers
def _id_in_use(root, candidate_id: str) -> bool:
    for el in root.iter():
        if el.get("id") == candidate_id:
            return True
    return False


def _make_bounds(parent, x, y, w, h):
    ET.SubElement(parent, f"{{{DC_NS}}}Bounds", {
        "x": str(x), "y": str(y), "width": str(w), "height": str(h),
    })


def _build_subprocess_shell(*, sub_id: str, name: str, tier: str,
                            spiff_props: dict | None = None):
    """Create a new <subProcess> with a startEvent → endEvent scaffold and
    spiff:properties block. Returns (sub_element, start_id, end_id, flow_id)."""
    sub = ET.Element(f"{{{BPMN_NS}}}subProcess", {"id": sub_id, "name": name})
    ext = ET.SubElement(sub, f"{{{BPMN_NS}}}extensionElements")
    props_el = ET.SubElement(ext, f"{{{SPIFF_NS}}}properties")
    pairs = [("tier", tier)]
    if spiff_props:
        for k, v in spiff_props.items():
            if v not in (None, "", False):
                pairs.append((k, "true" if v is True else str(v)))
    pairs.append(("completed", "0"))
    pairs.append(("total", "0"))
    for k, v in pairs:
        p = ET.SubElement(props_el, f"{{{SPIFF_NS}}}property")
        p.set("name", k); p.set("value", v)
    start_id = short_id(f"StartEvent_{sub_id}")
    end_id = short_id(f"EndEvent_{sub_id}")
    flow_id = short_id("Flow")
    start_evt = ET.SubElement(sub, f"{{{BPMN_NS}}}startEvent", {"id": start_id})
    ET.SubElement(start_evt, f"{{{BPMN_NS}}}outgoing").text = flow_id
    end_evt = ET.SubElement(sub, f"{{{BPMN_NS}}}endEvent", {"id": end_id})
    ET.SubElement(end_evt, f"{{{BPMN_NS}}}incoming").text = flow_id
    ET.SubElement(sub, f"{{{BPMN_NS}}}sequenceFlow", {
        "id": flow_id, "sourceRef": start_id, "targetRef": end_id,
    })
    return sub, start_id, end_id, flow_id


def _make_drillable_plane(root, *, sub_id: str, start_id: str, end_id: str,
                          flow_id: str) -> None:
    """Append a new BPMNDiagram + BPMNPlane bound to sub_id, pre-populated with
    the inner start/end/flow scaffold's DI so users can drill in and see something."""
    diag = ET.SubElement(root, f"{{{BPMNDI_NS}}}BPMNDiagram", {
        "id": f"BPMNDiagram_{sub_id}",
    })
    plane = ET.SubElement(diag, f"{{{BPMNDI_NS}}}BPMNPlane", {
        "id": f"BPMNPlane_{sub_id}", "bpmnElement": sub_id,
    })
    start_shape = ET.SubElement(plane, f"{{{BPMNDI_NS}}}BPMNShape", {
        "id": start_id + "_di", "bpmnElement": start_id,
    })
    _make_bounds(start_shape, 200, 200, 36, 36)
    end_shape = ET.SubElement(plane, f"{{{BPMNDI_NS}}}BPMNShape", {
        "id": end_id + "_di", "bpmnElement": end_id,
    })
    _make_bounds(end_shape, 400, 200, 36, 36)
    edge = ET.SubElement(plane, f"{{{BPMNDI_NS}}}BPMNEdge", {
        "id": flow_id + "_di", "bpmnElement": flow_id,
    })
    ET.SubElement(edge, f"{{{DI_NS}}}waypoint", {"x": "236", "y": "218"})
    ET.SubElement(edge, f"{{{DI_NS}}}waypoint", {"x": "400", "y": "218"})


# ---------------------------------------------------------- add phase
def mutate_add_phase(xml: str, *, phase_id: str, name: str,
                     owner_primary: str = "", owner_secondary: str = "",
                     poc: str = "") -> tuple[str, str]:
    """Append a new phase (top-level subProcess, tier=stage) to the project's
    process. Wires it into the linear project chain before EndEvent_Project,
    adds a BPMNShape to the project plane, and creates a drillable BPMNPlane
    for the phase. Returns (new_xml, phase_id)."""
    root = ET.fromstring(xml)
    proc = root.find(f"{{{BPMN_NS}}}process")
    if proc is None:
        raise ValueError("no bpmn:process found")
    if _id_in_use(root, phase_id):
        raise ValueError(f"id '{phase_id}' already exists in the document")
    end = proc.find(f"{{{BPMN_NS}}}endEvent")
    if end is None:
        raise ValueError("project has no endEvent")
    end_proj_id = end.get("id")
    in_flows = flows_into(proc, end_proj_id)
    if len(in_flows) != 1:
        raise ValueError(f"project endEvent has {len(in_flows)} incoming flows; non-linear, can't auto-append")
    incoming_flow = in_flows[0]
    incoming_flow_id = incoming_flow.get("id")

    phase, p_start_id, p_end_id, p_flow_id = _build_subprocess_shell(
        sub_id=phase_id, name=name, tier="stage",
        spiff_props={"owner_primary": owner_primary,
                     "owner_secondary": owner_secondary, "poc": poc},
    )
    new_proj_flow_id = short_id("Flow")
    ET.SubElement(phase, f"{{{BPMN_NS}}}incoming").text = incoming_flow_id
    ET.SubElement(phase, f"{{{BPMN_NS}}}outgoing").text = new_proj_flow_id

    end_index = list(proc).index(end)
    proc.insert(end_index, phase)
    incoming_flow.set("targetRef", phase_id)
    new_proj_flow = ET.Element(f"{{{BPMN_NS}}}sequenceFlow", {
        "id": new_proj_flow_id, "sourceRef": phase_id, "targetRef": end_proj_id,
    })
    proc.append(new_proj_flow)
    set_flow_endpoint_text(end, "incoming", incoming_flow_id, new_proj_flow_id)

    # ---- DI in the project plane (keyed to the collaboration, or the process) ----
    proj_plane = None
    coll = root.find(f"{{{BPMN_NS}}}collaboration")
    if coll is not None and coll.get("id"):
        proj_plane = di_plane_for(root, coll.get("id"))
    if proj_plane is None and proc.get("id"):
        proj_plane = di_plane_for(root, proc.get("id"))
    if proj_plane is not None:
        max_x = 250.0
        ref_y = 150.0
        for shape in proj_plane.findall(f"{{{BPMNDI_NS}}}BPMNShape"):
            be = shape.get("bpmnElement")
            target = next((c for c in proc if c.get("id") == be), None)
            if target is None or local_name(target.tag) != "subProcess":
                continue
            b = shape_bounds(shape)
            if b is None:
                continue
            right = b["x"] + b["w"]
            if right > max_x:
                max_x = right
                ref_y = b["y"]
        x = max_x + 50.0
        y = ref_y
        w, h = 200.0, 100.0
        end_shape = di_shape_for(root, end_proj_id)
        end_b = shape_bounds(end_shape) if end_shape is not None else None
        new_end_x = x + w + 50.0
        if end_b is not None and end_b["x"] < new_end_x:
            for child in end_shape:
                if child.tag.endswith("Bounds"):
                    child.set("x", str(new_end_x))
        phase_shape = ET.SubElement(proj_plane, f"{{{BPMNDI_NS}}}BPMNShape", {
            "id": phase_id + "_di", "bpmnElement": phase_id, "isExpanded": "false",
        })
        _make_bounds(phase_shape, x, y, w, h)
        prev_edge = di_edge_for(root, incoming_flow_id)
        if prev_edge is not None:
            wps = list(prev_edge.findall(f"{{{DI_NS}}}waypoint"))
            if wps:
                wps[-1].set("x", str(x))
                wps[-1].set("y", str(y + h/2))
        new_edge = ET.SubElement(proj_plane, f"{{{BPMNDI_NS}}}BPMNEdge", {
            "id": new_proj_flow_id + "_di", "bpmnElement": new_proj_flow_id,
        })
        ET.SubElement(new_edge, f"{{{DI_NS}}}waypoint", {"x": str(x + w), "y": str(y + h/2)})
        if end_b is not None:
            ET.SubElement(new_edge, f"{{{DI_NS}}}waypoint", {
                "x": str(new_end_x), "y": str(end_b["y"] + end_b["h"]/2),
            })
        else:
            ET.SubElement(new_edge, f"{{{DI_NS}}}waypoint", {
                "x": str(x + w + 80), "y": str(y + h/2),
            })
    _make_drillable_plane(root, sub_id=phase_id,
                          start_id=p_start_id, end_id=p_end_id, flow_id=p_flow_id)
    _recompute_subprocess_counters(proc)
    return _xml_out(root), phase_id


# ---------------------------------------------------------- add HL
def mutate_add_hl(xml: str, *, parent_phase_id: str, name: str,
                  owner_primary: str = "", poc: str = "") -> tuple[str, str]:
    """Append a new HL (subProcess, tier=hl) inside a phase, before the phase's
    endEvent. Adds DI shape in the phase's plane + creates a drillable plane
    for the HL. Returns (new_xml, hl_id)."""
    root = ET.fromstring(xml)
    chain = find_with_chain(root, parent_phase_id)
    if not chain:
        raise ValueError(f"phase {parent_phase_id} not found")
    phase = chain[-1]
    if local_name(phase.tag) != "subProcess":
        raise ValueError(f"{parent_phase_id} is not a subProcess")
    end = phase.find(f"{{{BPMN_NS}}}endEvent")
    if end is None:
        raise ValueError(f"phase {parent_phase_id} has no endEvent")
    end_id = end.get("id")
    in_flows = flows_into(phase, end_id)
    if len(in_flows) != 1:
        raise ValueError(f"phase {parent_phase_id} endEvent has {len(in_flows)} incoming flows; non-linear, can't auto-append")
    incoming_flow = in_flows[0]
    incoming_flow_id = incoming_flow.get("id")

    hl_id = short_id("HL")
    new_flow_id = short_id("Flow")
    hl, h_start_id, h_end_id, h_flow_id = _build_subprocess_shell(
        sub_id=hl_id, name=name, tier="hl",
        spiff_props={"owner_primary": owner_primary, "poc": poc},
    )
    ET.SubElement(hl, f"{{{BPMN_NS}}}incoming").text = incoming_flow_id
    ET.SubElement(hl, f"{{{BPMN_NS}}}outgoing").text = new_flow_id

    end_index = list(phase).index(end)
    phase.insert(end_index, hl)
    incoming_flow.set("targetRef", hl_id)
    new_flow = ET.Element(f"{{{BPMN_NS}}}sequenceFlow", {
        "id": new_flow_id, "sourceRef": hl_id, "targetRef": end_id,
    })
    phase.append(new_flow)
    set_flow_endpoint_text(end, "incoming", incoming_flow_id, new_flow_id)

    # phase counter bump
    cur_total = int(read_spiff_props(phase).get("total", "0") or "0")
    set_spiff_prop(phase, "total", str(cur_total + 1))

    # DI in the phase's plane
    plane = di_plane_for(root, parent_phase_id)
    if plane is not None:
        end_shape = di_shape_for(root, end_id)
        end_b = shape_bounds(end_shape) if end_shape is not None else None
        prev_node_id = incoming_flow.get("sourceRef")
        prev_shape = di_shape_for(root, prev_node_id)
        prev_b = shape_bounds(prev_shape) if prev_shape is not None else None
        if end_b is not None:
            x = end_b["x"] - 220.0
            y = end_b["y"] - 32.0
        elif prev_b is not None:
            x = prev_b["x"] + prev_b["w"] + 50.0
            y = prev_b["y"]
        else:
            x, y = 200.0, 200.0
        w, h = 180.0, 100.0
        new_end_x = x + w + 50.0
        if end_b is not None and end_b["x"] < new_end_x:
            for child in end_shape:
                if child.tag.endswith("Bounds"):
                    child.set("x", str(new_end_x))
        hl_shape = ET.SubElement(plane, f"{{{BPMNDI_NS}}}BPMNShape", {
            "id": hl_id + "_di", "bpmnElement": hl_id, "isExpanded": "false",
        })
        _make_bounds(hl_shape, x, y, w, h)
        prev_edge = di_edge_for(root, incoming_flow_id)
        if prev_edge is not None:
            wps = list(prev_edge.findall(f"{{{DI_NS}}}waypoint"))
            if wps:
                wps[-1].set("x", str(x))
                wps[-1].set("y", str(y + h/2))
        new_edge = ET.SubElement(plane, f"{{{BPMNDI_NS}}}BPMNEdge", {
            "id": new_flow_id + "_di", "bpmnElement": new_flow_id,
        })
        ET.SubElement(new_edge, f"{{{DI_NS}}}waypoint", {"x": str(x + w), "y": str(y + h/2)})
        end_x_now = end_b["x"] if end_b is not None else (x + w + 80)
        end_y_center = (end_b["y"] + end_b["h"]/2) if end_b is not None else (y + h/2)
        # if we shifted end_b, use the shifted coord
        if end_b is not None and end_b["x"] < new_end_x:
            end_x_now = new_end_x
        ET.SubElement(new_edge, f"{{{DI_NS}}}waypoint", {"x": str(end_x_now), "y": str(end_y_center)})

    _make_drillable_plane(root, sub_id=hl_id,
                          start_id=h_start_id, end_id=h_end_id, flow_id=h_flow_id)
    proc = root.find(f"{{{BPMN_NS}}}process")
    if proc is not None:
        _recompute_subprocess_counters(proc)
    return _xml_out(root), hl_id


# ---------------------------------------------------------- add gateway
def mutate_add_gateway(xml: str, *, parent_hl_id: str, label: str,
                       is_hard_stop: bool = False) -> tuple[str, str]:
    """Insert an exclusiveGateway in the HL's linear chain just before its
    endEvent. Creates two outgoing flows: 'Yes' (default → endEvent) and 'No'
    (also → endEvent for now — user rewires to a remediation step). Refuses if
    the HL's endEvent isn't reached via a single incoming flow. Returns
    (new_xml, gateway_id)."""
    root = ET.fromstring(xml)
    chain = find_with_chain(root, parent_hl_id)
    if not chain:
        raise ValueError(f"HL {parent_hl_id} not found")
    hl = chain[-1]
    if local_name(hl.tag) != "subProcess":
        raise ValueError(f"{parent_hl_id} is not a subProcess")
    end = hl.find(f"{{{BPMN_NS}}}endEvent")
    if end is None:
        raise ValueError(f"HL {parent_hl_id} has no endEvent")
    end_id = end.get("id")
    in_flows = flows_into(hl, end_id)
    if len(in_flows) != 1:
        raise ValueError(f"HL {parent_hl_id} endEvent has {len(in_flows)} incoming flows; non-linear, can't auto-append gateway")
    incoming_flow = in_flows[0]
    incoming_flow_id = incoming_flow.get("id")

    gw_id = short_id("Gateway")
    yes_flow_id = short_id("Flow")
    no_flow_id = short_id("Flow")
    gw = ET.Element(f"{{{BPMN_NS}}}exclusiveGateway", {"id": gw_id, "name": label})
    ext = ET.SubElement(gw, f"{{{BPMN_NS}}}extensionElements")
    props_el = ET.SubElement(ext, f"{{{SPIFF_NS}}}properties")
    pairs = [("tier", "leaf")]
    if is_hard_stop:
        pairs.append(("is_hard_stop", "true"))
    for k, v in pairs:
        p = ET.SubElement(props_el, f"{{{SPIFF_NS}}}property")
        p.set("name", k); p.set("value", v)
    ET.SubElement(gw, f"{{{BPMN_NS}}}incoming").text = incoming_flow_id
    ET.SubElement(gw, f"{{{BPMN_NS}}}outgoing").text = yes_flow_id
    ET.SubElement(gw, f"{{{BPMN_NS}}}outgoing").text = no_flow_id

    end_index = list(hl).index(end)
    hl.insert(end_index, gw)
    incoming_flow.set("targetRef", gw_id)
    # rewire endEvent incoming to receive the Yes flow
    set_flow_endpoint_text(end, "incoming", incoming_flow_id, yes_flow_id)
    # add a second incoming on the endEvent for the No flow
    ET.SubElement(end, f"{{{BPMN_NS}}}incoming").text = no_flow_id
    yes_flow = ET.Element(f"{{{BPMN_NS}}}sequenceFlow", {
        "id": yes_flow_id, "sourceRef": gw_id, "targetRef": end_id, "name": "Yes",
    })
    no_flow = ET.Element(f"{{{BPMN_NS}}}sequenceFlow", {
        "id": no_flow_id, "sourceRef": gw_id, "targetRef": end_id, "name": "No",
    })
    hl.append(yes_flow)
    hl.append(no_flow)

    # DI: place the gateway diamond near the existing end-event, add two edges
    plane = di_plane_for(root, parent_hl_id)
    if plane is not None:
        end_shape = di_shape_for(root, end_id)
        end_b = shape_bounds(end_shape) if end_shape is not None else None
        if end_b is not None:
            gx = end_b["x"] - 110.0
            gy = end_b["y"] + (end_b["h"] - 50.0) / 2
        else:
            gx, gy = 300.0, 200.0
        gwid, ghei = 50.0, 50.0
        new_end_x = gx + gwid + 70.0
        if end_b is not None and end_b["x"] < new_end_x:
            for child in end_shape:
                if child.tag.endswith("Bounds"):
                    child.set("x", str(new_end_x))
        gw_shape = ET.SubElement(plane, f"{{{BPMNDI_NS}}}BPMNShape", {
            "id": gw_id + "_di", "bpmnElement": gw_id, "isMarkerVisible": "true",
        })
        _make_bounds(gw_shape, gx, gy, gwid, ghei)
        prev_edge = di_edge_for(root, incoming_flow_id)
        if prev_edge is not None:
            wps = list(prev_edge.findall(f"{{{DI_NS}}}waypoint"))
            if wps:
                wps[-1].set("x", str(gx))
                wps[-1].set("y", str(gy + ghei/2))
        end_x_now = end_b["x"] if end_b is not None else (gx + gwid + 80)
        if end_b is not None and end_b["x"] < new_end_x:
            end_x_now = new_end_x
        end_y_center = (end_b["y"] + end_b["h"]/2) if end_b is not None else (gy + ghei/2)
        yes_edge = ET.SubElement(plane, f"{{{BPMNDI_NS}}}BPMNEdge", {
            "id": yes_flow_id + "_di", "bpmnElement": yes_flow_id,
        })
        ET.SubElement(yes_edge, f"{{{DI_NS}}}waypoint", {"x": str(gx + gwid), "y": str(gy + ghei/2)})
        ET.SubElement(yes_edge, f"{{{DI_NS}}}waypoint", {"x": str(end_x_now), "y": str(end_y_center)})
        no_edge = ET.SubElement(plane, f"{{{BPMNDI_NS}}}BPMNEdge", {
            "id": no_flow_id + "_di", "bpmnElement": no_flow_id,
        })
        # route No around below
        ET.SubElement(no_edge, f"{{{DI_NS}}}waypoint", {"x": str(gx + gwid/2), "y": str(gy + ghei)})
        ET.SubElement(no_edge, f"{{{DI_NS}}}waypoint", {"x": str(gx + gwid/2), "y": str(gy + ghei + 40)})
        ET.SubElement(no_edge, f"{{{DI_NS}}}waypoint", {"x": str(end_x_now), "y": str(gy + ghei + 40)})
        ET.SubElement(no_edge, f"{{{DI_NS}}}waypoint", {"x": str(end_x_now), "y": str(end_y_center)})

    proc = root.find(f"{{{BPMN_NS}}}process")
    if proc is not None:
        _recompute_subprocess_counters(proc)
    return _xml_out(root), gw_id


# ---------------------------------------------------------- remove leaf
def mutate_remove_leaf(xml: str, leaf_id: str) -> tuple[str, str]:
    """Remove a leaf and stitch the chain. Returns (new_xml, leaf_name).
    Refuses non-linear leaves."""
    root = ET.fromstring(xml)
    chain = find_with_chain(root, leaf_id)
    if not chain or len(chain) < 2:
        raise ValueError(f"leaf {leaf_id} not found")
    leaf = chain[-1]
    hl = chain[-2]
    if local_name(hl.tag) != "subProcess":
        raise ValueError(f"parent of {leaf_id} is not a subProcess")
    if local_name(leaf.tag) not in LEAF_TAGS:
        raise ValueError(f"{leaf_id} is not a leaf task")

    in_flows = flows_into(hl, leaf_id)
    out_flows = flows_outof(hl, leaf_id)
    if len(in_flows) != 1 or len(out_flows) != 1:
        raise ValueError(f"{leaf_id} has non-linear flow ({len(in_flows)} in / {len(out_flows)} out); cannot auto-remove")
    in_flow = in_flows[0]
    out_flow = out_flows[0]

    next_node_id = out_flow.get("targetRef")
    next_node = next((c for c in hl if c.get("id") == next_node_id), None)

    leaf_name = leaf.get("name") or leaf_id

    in_flow.set("targetRef", next_node_id)
    if next_node is not None:
        set_flow_endpoint_text(next_node, "incoming", out_flow.get("id"), in_flow.get("id"))

    hl.remove(leaf)
    hl.remove(out_flow)

    plane = di_plane_for(root, hl.get("id"))
    if plane is not None:
        ds = di_shape_for(root, leaf_id)
        if ds is not None:
            plane.remove(ds)
        de = di_edge_for(root, out_flow.get("id"))
        if de is not None:
            plane.remove(de)

    cur_total = int(read_spiff_props(hl).get("total", "0") or "0")
    if cur_total > 0:
        set_spiff_prop(hl, "total", str(cur_total - 1))

    proc = root.find(f"{{{BPMN_NS}}}process")
    if proc is not None:
        _recompute_subprocess_counters(proc)
    return _xml_out(root), leaf_name


# ---------------------------------------------------------- rename / move
def mutate_rename_leaf(xml: str, leaf_id: str, new_name: str) -> tuple[str, str, str]:
    """Update a leaf's name attribute. Returns (new_xml, old_name, new_name)."""
    if not new_name or not new_name.strip():
        raise ValueError("name required")
    new_name = new_name.strip()[:200]
    root = ET.fromstring(xml)
    chain = find_with_chain(root, leaf_id)
    if not chain:
        raise ValueError(f"leaf {leaf_id} not found")
    leaf = chain[-1]
    if local_name(leaf.tag) not in LEAF_TAGS and local_name(leaf.tag) != "subProcess":
        raise ValueError(f"{leaf_id} is not a renamable element")
    old_name = leaf.get("name") or leaf_id
    if old_name == new_name:
        return xml, old_name, new_name
    leaf.set("name", new_name)
    return _xml_out(root), old_name, new_name


def mutate_move_leaf(xml: str, leaf_id: str, direction: str) -> tuple[str, str]:
    """Reorder a leaf one position up or down within its HL (doc order swap;
    flow geometry is left untouched — the diagram may show a back-tracked
    flow until re-laid-out via AI chat)."""
    if direction not in ("up", "down"):
        raise ValueError("direction must be 'up' or 'down'")
    root = ET.fromstring(xml)
    chain = find_with_chain(root, leaf_id)
    if not chain or len(chain) < 2:
        raise ValueError(f"leaf {leaf_id} not found")
    leaf = chain[-1]
    hl = chain[-2]
    if local_name(hl.tag) != "subProcess":
        raise ValueError(f"parent of {leaf_id} is not a subProcess")

    leaves = [c for c in hl if local_name(c.tag) in LEAF_TAGS]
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

    return _xml_out(root), (leaf.get("name") or leaf_id)


# ---------------------------------------------------------- app link / notes
def mutate_set_app_link(xml: str, leaf_id: str, url: str) -> tuple[str, str, str]:
    """Set or clear the `app_link` spiff property on a leaf. Refuses
    `javascript:` / `data:` schemes (XSS-via-link guard)."""
    url = (url or "").strip()
    root = ET.fromstring(xml)
    chain = find_with_chain(root, leaf_id)
    if not chain:
        raise ValueError(f"leaf {leaf_id} not found")
    leaf = chain[-1]
    if local_name(leaf.tag) not in LEAF_TAGS and local_name(leaf.tag) != "subProcess":
        raise ValueError(f"{leaf_id} is not a task")
    if url:
        lower = url.lower()
        if lower.startswith("javascript:") or lower.startswith("data:"):
            raise ValueError("unsupported URL scheme")
        set_spiff_prop(leaf, "app_link", url)
    else:
        ext = leaf.find(f"{{{BPMN_NS}}}extensionElements")
        if ext is not None:
            props_el = ext.find(f"{{{SPIFF_NS}}}properties")
            if props_el is not None:
                for p in list(props_el.findall(f"{{{SPIFF_NS}}}property")):
                    if p.get("name") == "app_link":
                        props_el.remove(p)
    return _xml_out(root), leaf.get("name") or leaf_id, url


def mutate_set_notes(xml: str, leaf_id: str, notes: str) -> tuple[str, str]:
    """Set or clear bpmn:documentation on a leaf. Returns (new_xml, leaf_name)."""
    root = ET.fromstring(xml)
    chain = find_with_chain(root, leaf_id)
    if not chain:
        raise ValueError(f"leaf {leaf_id} not found")
    leaf = chain[-1]
    if local_name(leaf.tag) not in LEAF_TAGS and local_name(leaf.tag) != "subProcess":
        raise ValueError(f"{leaf_id} is not a task")
    set_documentation(leaf, notes or "")
    return _xml_out(root), leaf.get("name") or leaf_id


# ---------------------------------------------------------- expected action
_VALID_EXPECTED_ACTIONS = {"call", "text", "geocam", "app", "manual", "fill_form"}


def mutate_set_expected_action(xml: str, leaf_id: str,
                               action_type: str) -> tuple[str, str, str]:
    """Set or clear the `expected_action` spiff property on a leaf. An empty
    string clears the property entirely (tree-builder will re-synthesize a
    default at read time). Returns (new_xml, leaf_name, normalized_value)."""
    val = (action_type or "").strip()
    if val and val not in _VALID_EXPECTED_ACTIONS:
        raise ValueError(f"action_type must be one of {sorted(_VALID_EXPECTED_ACTIONS)} or empty")
    root = ET.fromstring(xml)
    chain = find_with_chain(root, leaf_id)
    if not chain:
        raise ValueError(f"leaf {leaf_id} not found")
    leaf = chain[-1]
    if local_name(leaf.tag) not in LEAF_TAGS:
        raise ValueError(f"{leaf_id} is not a leaf task")
    if val:
        set_spiff_prop(leaf, "expected_action", val)
    else:
        ext = leaf.find(f"{{{BPMN_NS}}}extensionElements")
        if ext is not None:
            props = ext.find(f"{{{SPIFF_NS}}}properties")
            if props is not None:
                for p in list(props.findall(f"{{{SPIFF_NS}}}property")):
                    if p.get("name") == "expected_action":
                        props.remove(p)
    return _xml_out(root), leaf.get("name") or leaf_id, val


# ---------------------------------------------------------- owner / status
_VALID_STATUSES = {"pending", "done", "blocked"}


def mutate_set_owner(xml: str, leaf_id: str, *, primary=None, secondary=None,
                    poc=None) -> tuple[str, str, dict]:
    """Set any of the owner spiff props on a leaf or subProcess. Each kwarg
    is optional — None means "don't change", empty string means "clear".
    Returns (new_xml, element_name, {primary, secondary, poc} as actually set)."""
    if primary is None and secondary is None and poc is None:
        raise ValueError("at least one of primary/secondary/poc must be set")
    root = ET.fromstring(xml)
    chain = find_with_chain(root, leaf_id)
    if not chain:
        raise ValueError(f"element {leaf_id} not found")
    el = chain[-1]
    ln = local_name(el.tag)
    if ln not in LEAF_TAGS and ln != "subProcess":
        raise ValueError(f"{leaf_id} is not a task or subProcess")

    final = {}
    for key, value in [("owner_primary", primary), ("owner_secondary", secondary), ("poc", poc)]:
        if value is None:
            continue
        v = (value or "").strip()
        if v:
            set_spiff_prop(el, key, v)
            final[key] = v
        else:
            # remove the prop entirely
            ext = el.find(f"{{{BPMN_NS}}}extensionElements")
            if ext is not None:
                props = ext.find(f"{{{SPIFF_NS}}}properties")
                if props is not None:
                    for p in list(props.findall(f"{{{SPIFF_NS}}}property")):
                        if p.get("name") == key:
                            props.remove(p)
            final[key] = ""
    return _xml_out(root), el.get("name") or leaf_id, final


def mutate_set_status(xml: str, leaf_id: str, status: str) -> tuple[str, str, str]:
    """Set status (pending|done|blocked) on a leaf and recompute parent
    counters. Returns (new_xml, leaf_name, normalized_status)."""
    s = (status or "").strip().lower()
    if s not in _VALID_STATUSES:
        raise ValueError(f"status must be one of {sorted(_VALID_STATUSES)}")
    root = ET.fromstring(xml)
    chain = find_with_chain(root, leaf_id)
    if not chain:
        raise ValueError(f"leaf {leaf_id} not found")
    leaf = chain[-1]
    if local_name(leaf.tag) not in LEAF_TAGS:
        raise ValueError(f"{leaf_id} is not a leaf task")
    set_spiff_prop(leaf, "status", s)
    proc = root.find(f"{{{BPMN_NS}}}process")
    if proc is not None:
        _recompute_subprocess_counters(proc)
    return _xml_out(root), leaf.get("name") or leaf_id, s


# ---------------------------------------------------------- save helper
def save_after_mutation(lineage_id: str, parent_vid, new_xml: str, summary: str):
    """Convenience: persist a mutator's output as a new version under the
    'checklist-edit' provider tag."""
    return save_version(
        lineage_id=lineage_id,
        parent_id=parent_vid,
        summary=summary,
        xml=new_xml,
        provider="checklist-edit",
        llm_model="",
    )
