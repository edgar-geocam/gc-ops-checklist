"""Project tree builder, version persistence, and on-disk mirror.

The tree is the JSON shape the mobile UI consumes: a project_name plus a
list of stages, each with HL children, each with leaf children. Submission
state is overlayed from the `submissions` table at build time.

`save_version` is the single write path for new BPMN versions — it inserts a
versions row AND mirrors the latest XML to projects/<slug>-<lid8>.bpmn.
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET

from . import PROJECTS_DIR
from .actions import latest_action_overlay
from .bpmn import (
    BPMN_NS,
    LEAF_TAGS,
    local_name,
    read_documentation,
    read_spiff_props,
)
from .db import db, now_iso

log = logging.getLogger(__name__)


# ---------------------------------------------------------- on-disk mirror
def project_filename(xml: str, lineage_id: str) -> str:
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
    slug = "".join(c.lower() if c.isalnum() else "-" for c in name).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    if not slug:
        slug = "project"
    return f"{slug}-{lineage_id[:8]}.bpmn"


def mirror_to_projects_dir(lineage_id: str, xml: str) -> None:
    """Write the latest XML for a lineage to projects/<slug>-<lid8>.bpmn.
    Failure is logged but never propagated — disk-mirror is a courtesy, not
    a critical path."""
    PROJECTS_DIR.mkdir(exist_ok=True)
    fname = project_filename(xml, lineage_id)
    target = PROJECTS_DIR / fname
    try:
        target.write_text(xml, encoding="utf-8")
    except OSError as e:
        log.warning("project mirror failed for %s: %s", lineage_id, e)


# ---------------------------------------------------------- versions
def save_version(*, lineage_id, parent_id, summary, xml,
                 user_prompt=None, provider="manual", llm_model=""):
    """Insert a versions row + mirror the XML to disk. Returns the inserted
    row's metadata (no XML) for the API response."""
    now = now_iso()
    name = f"{now} - {summary}"
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO versions (lineage_id, parent_id, name, summary, user_prompt, provider, llm_model, xml, created_at)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (lineage_id, parent_id, name, summary, user_prompt, provider, llm_model, xml, now),
        )
        conn.commit()
        version_id = cur.lastrowid
    mirror_to_projects_dir(lineage_id, xml)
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


def latest_version_xml(lineage_id: str) -> tuple[int | None, str | None]:
    """Return (version_id, xml) for the most-recent version of a lineage,
    or (None, None) if the lineage has no versions yet."""
    with db() as conn:
        row = conn.execute(
            "SELECT id, xml FROM versions WHERE lineage_id = ? ORDER BY created_at DESC LIMIT 1",
            (lineage_id,),
        ).fetchone()
    if not row:
        return None, None
    return row["id"], row["xml"]


# ---------------------------------------------------------- tree builder
def _walk_for_leaves(parent) -> list[dict]:
    """Collect leaf tasks (userTask, manualTask, etc) that are direct
    children of `parent`. Does NOT recurse into nested subProcesses."""
    leaves: list = []
    for child in list(parent):
        if not child.tag.startswith(f"{{{BPMN_NS}}}"):
            continue
        ln = local_name(child.tag)
        if ln in LEAF_TAGS and child.get("id"):
            props = read_spiff_props(child)
            form_path = props.get("formJsonSchemaFilename")
            # `expected_action` defaults: fill_form when a JSON-Schema form is
            # attached, else manual. Synthesis is read-time only — XML is
            # never rewritten with the default.
            expected_action = props.get("expected_action") or (
                "fill_form" if form_path else "manual"
            )
            leaves.append({
                "id": child.get("id"),
                "name": child.get("name") or child.get("id"),
                "type": ln,
                "tier": "leaf",
                "owner_primary": props.get("owner_primary", ""),
                "owner_secondary": props.get("owner_secondary", ""),
                "poc": props.get("poc", ""),
                "status": props.get("status", "pending"),
                "form": form_path,
                "app_link": props.get("app_link", ""),
                "notes": read_documentation(child),
                "expected_action": expected_action,
            })
    return leaves


def _walk_subprocesses(parent, tier: str) -> list[dict]:
    """Collect immediate subProcess children at the given tier."""
    out: list = []
    for child in list(parent):
        if child.tag != f"{{{BPMN_NS}}}subProcess":
            continue
        if not child.get("id"):
            continue
        props = read_spiff_props(child)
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


def build_project_tree(xml: str, lineage_id: str) -> dict:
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

    # Per-task overlay from the actions table: count, last outcome, last_at.
    # A leaf with a successful action counts as "done" for live_status, in
    # addition to the legacy submissions check.
    actions_overlay = latest_action_overlay(lineage_id)

    def deco_leaf(leaf):
        leaf["submitted"] = leaf["id"] in submitted_ids
        if leaf["submitted"]:
            leaf["submission"] = submission_data.get(leaf["id"])
        ov = actions_overlay.get(leaf["id"]) or {}
        leaf["actions_count"] = ov.get("actions_count", 0)
        leaf["last_action_at"] = ov.get("last_action_at")
        leaf["last_action_outcome"] = ov.get("last_action_outcome")
        action_done = ov.get("last_action_outcome") == "success"
        if leaf["submitted"] or action_done:
            leaf["live_status"] = "done"
        else:
            leaf["live_status"] = leaf["status"] or "pending"
        return leaf

    stages: list = []
    if proc is None:
        return {"project_name": project_name, "stages": []}

    sub_stages = _walk_subprocesses(proc, "stage")
    for stage in sub_stages:
        s_node = stage.pop("_node")
        hls: list = []
        for hl in _walk_subprocesses(s_node, "hl"):
            hl_node = hl.pop("_node")
            leaves = [deco_leaf(l) for l in _walk_for_leaves(hl_node)]
            done = sum(1 for l in leaves if l["live_status"] == "done")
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

    # Flat-process fallback: BPMNs that don't follow the Stage→HL→Leaf shape
    # (e.g. an imported Camunda 8 workflow with serviceTasks and userTasks
    # directly under <bpmn:process>) still need to surface their tasks for
    # editing. Wrap the direct leaves in one synthetic stage/HL so the mobile
    # UI's accordion can render them without special-casing.
    if not stages:
        flat_leaves = [deco_leaf(l) for l in _walk_for_leaves(proc)]
        if flat_leaves:
            done = sum(1 for l in flat_leaves if l["live_status"] == "done")
            label = project_name or "Tasks"
            synthetic_hl = {
                "id": "__flat_hl__",
                "name": label,
                "tier": "hl",
                "owner_primary": "",
                "owner_secondary": "",
                "poc": "",
                "completed": str(done),
                "total": str(len(flat_leaves)),
                "children": flat_leaves,
                "completed_live": done,
                "total_live": len(flat_leaves),
                "synthetic": True,
            }
            stages.append({
                "id": "__flat_stage__",
                "name": label,
                "tier": "stage",
                "owner_primary": "",
                "owner_secondary": "",
                "poc": "",
                "completed": str(done),
                "total": str(len(flat_leaves)),
                "children": [synthetic_hl],
                "completed_live": done,
                "total_live": len(flat_leaves),
                "synthetic": True,
            })

    return {"project_name": project_name, "stages": stages}
