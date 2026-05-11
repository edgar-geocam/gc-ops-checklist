"""GeoCam BPMN app — HTTP entry point.

Pure logic (DB, BPMN parsing/mutation, project tree, notifications, AI calls)
lives under the `app/` package. This file holds only HTTP-shaped concerns:
the Flask app, route handlers, and request/response shaping. A future cleanup
could split routes into Flask blueprints under `app/routes/`.

Run:
    ~/Documents/.venv/bin/python server.py

The dev server listens on 0.0.0.0:8082 and serves both UIs (modeler at /,
mobile at /m) plus the /api/* endpoints.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
import xml.etree.ElementTree as ET

from flask import Flask, abort, jsonify, request, send_from_directory

from app import APP_DIR, STATIC_DIR, TEMPLATES_DIR, UPLOADS_DIR
from app.actions import (
    DisallowedMime,
    FileTooLarge,
    actions_for_task,
    attach_files,
    files_for_action,
    find_file,
    record_action,
)
from app.ai import PROVIDERS
from app.bpmn import BPMN_NS, read_documentation, read_spiff_props
from app.db import db, init_db, now_iso
from app.email import (
    dispatch_handoff_notifications,
    smtp_config,
)
from app.mutators import (
    mutate_add_gateway,
    mutate_add_hl,
    mutate_add_leaf,
    mutate_add_phase,
    mutate_mark_done,
    mutate_move_leaf,
    mutate_remove_leaf,
    mutate_rename_leaf,
    mutate_set_app_link,
    mutate_set_expected_action,
    mutate_set_notes,
    mutate_set_owner,
    mutate_set_status,
    save_after_mutation,
)
from app.tree import build_project_tree, latest_version_xml, save_version


# ----------------------------------------------------------------------- Flask
app = Flask(__name__, static_folder=None)


# ----------------------------------------------------------------- static
@app.route("/")
def root():
    return send_from_directory(STATIC_DIR, "index.html")


@app.route("/m")
@app.route("/mobile")
def mobile_index():
    return send_from_directory(STATIC_DIR, "mobile.html")


@app.route("/<path:path>")
def static_files(path):
    return send_from_directory(STATIC_DIR, path)


# ----------------------------------------------------------------- AI chat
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

    saved = save_version(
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
def manual_save():
    data = request.get_json(silent=True) or {}
    xml = data.get("xml") or ""
    summary = (data.get("summary") or "Manual save").strip()[:200]
    lineage_id = data.get("lineage_id") or str(uuid.uuid4())
    parent_id = data.get("parent_id")
    if not xml.strip():
        return jsonify({"error": "xml required"}), 400
    saved = save_version(
        lineage_id=lineage_id,
        parent_id=parent_id,
        summary=summary,
        xml=xml,
        provider="manual",
    )
    return jsonify(saved)


# ----------------------------------------------------------------- templates
@app.get("/api/templates")
def list_templates():
    """List .bpmn files in bpmn-app/templates/, returning each one's display
    name (from the participant or process) and an optional description."""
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
                pass
            out.append({
                "filename": path.name,
                "url": f"/templates/{path.name}",
                "name": name,
                "description": description,
            })
    return jsonify(out)


# ----------------------------------------------------------------- users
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
    now = now_iso()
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


# ----------------------------------------------------------- project members
@app.get("/api/project/<lineage_id>/users")
def list_project_members(lineage_id):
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
                (lineage_id, user_id, now_iso()),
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


# ----------------------------------------------------------- notifications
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
    smtp = smtp_config()
    return jsonify({
        "smtp_enabled": smtp["enabled"],
        "smtp_host": smtp["host"],
        "smtp_from": smtp["from"],
        "notifications": [dict(r) for r in rows],
    })


# --------------------------------------------------------------- lineages
@app.get("/api/lineages")
def list_lineages():
    """List every project lineage. Optional `?user_id=<id>` filter narrows
    the response to projects the given user is a member of."""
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
            """SELECT id, parent_id, name, summary, provider, llm_model, created_at
                 FROM versions WHERE lineage_id = ? ORDER BY created_at ASC""",
            (lineage_id,),
        ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.get("/api/version/<int:version_id>")
def get_version(version_id):
    with db() as conn:
        row = conn.execute(
            """SELECT id, lineage_id, parent_id, name, summary, user_prompt,
                      provider, llm_model, xml, created_at
                 FROM versions WHERE id = ?""",
            (version_id,),
        ).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404
    return jsonify(dict(row))


# ------------------------------------------------------- project tree + form
@app.get("/api/project/<lineage_id>/tree")
def project_tree(lineage_id):
    vid, xml = latest_version_xml(lineage_id)
    if not xml:
        return jsonify({"error": "lineage not found or empty"}), 404
    try:
        tree = build_project_tree(xml, lineage_id)
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500
    tree["lineage_id"] = lineage_id
    tree["version_id"] = vid
    return jsonify(tree)


@app.get("/api/project/<lineage_id>/task/<task_id>/form")
def project_task_form(lineage_id, task_id):
    """Return the JSON Schema attached to a leaf task, plus any prior submission."""
    _, xml = latest_version_xml(lineage_id)
    if not xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse: {e}"}), 500
    target = next((el for el in root.iter() if el.get("id") == task_id), None)
    if target is None:
        return jsonify({"error": f"task {task_id} not found"}), 404
    props = read_spiff_props(target)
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
    expected_action = props.get("expected_action") or (
        "fill_form" if schema_path else "manual"
    )
    recent_actions = actions_for_task(lineage_id, task_id, limit=5)
    for r in recent_actions:
        r["files"] = files_for_action(r["id"])
    return jsonify({
        "task_id": task_id,
        "task_name": target.get("name") or task_id,
        "task_type": target.tag.split("}", 1)[1] if "}" in target.tag else target.tag,
        "owner_primary": props.get("owner_primary", ""),
        "poc": props.get("poc", ""),
        "schema": schema,
        "last_submission": last,
        "app_link": props.get("app_link", ""),
        "notes": read_documentation(target),
        "expected_action": expected_action,
        "recent_actions": recent_actions,
    })


# ----------------------------------------------------- task submit (handoff)
@app.post("/api/project/<lineage_id>/task/<task_id>/submit")
def project_task_submit(lineage_id, task_id):
    data = request.get_json(silent=True) or {}
    form_data = data.get("form_data") or {}
    submitted_by = (data.get("submitted_by") or "").strip()[:120]
    now = now_iso()

    with db() as conn:
        cur = conn.execute(
            """INSERT INTO submissions (lineage_id, task_id, form_data, submitted_by, submitted_at)
                 VALUES (?, ?, ?, ?, ?)""",
            (lineage_id, task_id, json.dumps(form_data), submitted_by, now),
        )
        conn.commit()
        sid = cur.lastrowid

    parent_vid, latest_xml = latest_version_xml(lineage_id)
    bpmn_version_id = None
    bpmn_changed = False
    task_name = task_id
    new_xml = None
    if latest_xml:
        try:
            new_xml, was_done, task_name = mutate_mark_done(latest_xml, task_id)
        except ET.ParseError as e:
            return jsonify({
                "submission_id": sid, "lineage_id": lineage_id, "task_id": task_id,
                "submitted_by": submitted_by, "submitted_at": now,
                "bpmn_update_error": f"parse error: {e}",
            })
        if not was_done and new_xml != latest_xml:
            saved = save_version(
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

    notifications_sent = 0
    if bpmn_changed and new_xml:
        try:
            notifications_sent = dispatch_handoff_notifications(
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


# --------------------------------------------------- per-task structural ops
@app.post("/api/project/<lineage_id>/hl/<hl_id>/leaves")
def project_add_leaf(lineage_id, hl_id):
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    leaf_type = (data.get("type") or "userTask").strip() or "userTask"
    owner_primary = (data.get("owner_primary") or "").strip()
    poc = (data.get("poc") or "").strip()
    # Palette pre-fills these spiff props on creation.
    expected_action = (data.get("expected_action") or "").strip()
    capture_mode = (data.get("capture_mode") or "").strip()
    assignee = (data.get("assignee") or "").strip()
    cadence = (data.get("cadence") or "").strip()
    is_hard_stop = bool(data.get("is_hard_stop"))

    parent_vid, latest_xml = latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, new_leaf_id = mutate_add_leaf(
            latest_xml, hl_id, name, leaf_type=leaf_type,
            owner_primary=owner_primary, poc=poc,
            expected_action=expected_action, capture_mode=capture_mode,
            assignee=assignee, cadence=cadence, is_hard_stop=is_hard_stop,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500
    saved = save_after_mutation(
        lineage_id, parent_vid, new_xml,
        summary=f"Added step '{name}' to {hl_id}",
    )
    return jsonify({**saved, "leaf_id": new_leaf_id})


# --------------------------------------------------- palette: phase / hl / gateway
@app.post("/api/project/<lineage_id>/phases")
def project_add_phase(lineage_id):
    """Add a top-level phase subProcess to the project. Phase id and name are
    chosen by the caller (the palette pre-fills both from the 9-phase model)."""
    data = request.get_json(silent=True) or {}
    phase_id = (data.get("phase_id") or "").strip()
    name = (data.get("name") or "").strip()
    if not phase_id or not name:
        return jsonify({"error": "phase_id and name required"}), 400
    owner_primary = (data.get("owner_primary") or "").strip()
    owner_secondary = (data.get("owner_secondary") or "").strip()
    poc = (data.get("poc") or "").strip()

    parent_vid, latest_xml = latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, new_phase_id = mutate_add_phase(
            latest_xml, phase_id=phase_id, name=name,
            owner_primary=owner_primary, owner_secondary=owner_secondary, poc=poc,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500
    saved = save_after_mutation(
        lineage_id, parent_vid, new_xml,
        summary=f"Added phase '{name}'",
    )
    return jsonify({**saved, "phase_id": new_phase_id})


@app.post("/api/project/<lineage_id>/phase/<phase_id>/hls")
def project_add_hl(lineage_id, phase_id):
    """Add a high-level subProcess inside a phase. Name is chosen by the caller."""
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    owner_primary = (data.get("owner_primary") or "").strip()
    poc = (data.get("poc") or "").strip()

    parent_vid, latest_xml = latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, hl_id = mutate_add_hl(
            latest_xml, parent_phase_id=phase_id, name=name,
            owner_primary=owner_primary, poc=poc,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500
    saved = save_after_mutation(
        lineage_id, parent_vid, new_xml,
        summary=f"Added step group '{name}' to {phase_id}",
    )
    return jsonify({**saved, "hl_id": hl_id})


@app.post("/api/project/<lineage_id>/hl/<hl_id>/gateways")
def project_add_gateway(lineage_id, hl_id):
    """Add an exclusiveGateway with Yes/No flows inside an HL's linear chain.
    Both outgoing flows initially terminate at the HL's endEvent; user rewires
    the No flow to a remediation step via AI chat or canvas edits."""
    data = request.get_json(silent=True) or {}
    label = (data.get("label") or "").strip()
    if not label:
        return jsonify({"error": "label required"}), 400
    is_hard_stop = bool(data.get("is_hard_stop"))

    parent_vid, latest_xml = latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, gw_id = mutate_add_gateway(
            latest_xml, parent_hl_id=hl_id, label=label, is_hard_stop=is_hard_stop,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500
    saved = save_after_mutation(
        lineage_id, parent_vid, new_xml,
        summary=f"Added decision '{label}' to {hl_id}",
    )
    return jsonify({**saved, "gateway_id": gw_id})


@app.post("/api/project/<lineage_id>/leaf/<task_id>/remove")
def project_remove_leaf(lineage_id, task_id):
    parent_vid, latest_xml = latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, leaf_name = mutate_remove_leaf(latest_xml, task_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500
    saved = save_after_mutation(
        lineage_id, parent_vid, new_xml,
        summary=f"Removed step '{leaf_name}'",
    )
    return jsonify(saved)


@app.post("/api/project/<lineage_id>/leaf/<task_id>/app-link")
def project_set_app_link(lineage_id, task_id):
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()

    parent_vid, latest_xml = latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, leaf_name, normalized = mutate_set_app_link(latest_xml, task_id, url)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500

    summary = (f"Set app link on '{leaf_name}'" if normalized
               else f"Cleared app link on '{leaf_name}'")
    saved = save_after_mutation(lineage_id, parent_vid, new_xml, summary=summary)
    return jsonify({**saved, "app_link": normalized})


@app.post("/api/project/<lineage_id>/leaf/<task_id>/notes")
def project_set_notes(lineage_id, task_id):
    data = request.get_json(silent=True) or {}
    notes = data.get("notes") or ""

    parent_vid, latest_xml = latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, leaf_name = mutate_set_notes(latest_xml, task_id, notes)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500

    summary = (f"Updated notes on '{leaf_name}'" if (notes or "").strip()
               else f"Cleared notes on '{leaf_name}'")
    saved = save_after_mutation(lineage_id, parent_vid, new_xml, summary=summary)
    return jsonify(saved)


@app.post("/api/project/<lineage_id>/leaf/<task_id>/rename")
def project_rename_leaf(lineage_id, task_id):
    data = request.get_json(silent=True) or {}
    new_name = (data.get("name") or "").strip()
    if not new_name:
        return jsonify({"error": "name required"}), 400

    parent_vid, latest_xml = latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, old_name, new_name = mutate_rename_leaf(latest_xml, task_id, new_name)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500

    if old_name == new_name:
        return jsonify({"unchanged": True, "name": new_name})
    saved = save_after_mutation(
        lineage_id, parent_vid, new_xml,
        summary=f"Renamed '{old_name}' → '{new_name}'",
    )
    return jsonify(saved)


@app.post("/api/project/<lineage_id>/leaf/<task_id>/owner")
def project_set_owner(lineage_id, task_id):
    data = request.get_json(silent=True) or {}
    primary   = data.get("primary",   None)
    secondary = data.get("secondary", None)
    poc       = data.get("poc",       None)

    parent_vid, latest_xml = latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, leaf_name, final = mutate_set_owner(
            latest_xml, task_id,
            primary=primary, secondary=secondary, poc=poc,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500

    parts = []
    if "owner_primary"   in final: parts.append(f"owner={final['owner_primary'] or '∅'}")
    if "owner_secondary" in final: parts.append(f"2nd={final['owner_secondary'] or '∅'}")
    if "poc"             in final: parts.append(f"poc={final['poc'] or '∅'}")
    summary = f"Set {', '.join(parts)} on '{leaf_name}'"
    saved = save_after_mutation(lineage_id, parent_vid, new_xml, summary=summary)
    return jsonify({**saved, **final})


@app.post("/api/project/<lineage_id>/leaf/<task_id>/status")
def project_set_status(lineage_id, task_id):
    data = request.get_json(silent=True) or {}
    status = (data.get("status") or "").strip().lower()

    parent_vid, latest_xml = latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, leaf_name, final = mutate_set_status(latest_xml, task_id, status)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500

    saved = save_after_mutation(
        lineage_id, parent_vid, new_xml,
        summary=f"Set status={final} on '{leaf_name}'",
    )
    return jsonify({**saved, "status": final})


@app.post("/api/project/<lineage_id>/leaf/<task_id>/move")
def project_move_leaf(lineage_id, task_id):
    data = request.get_json(silent=True) or {}
    direction = (data.get("direction") or "").strip().lower()
    if direction not in ("up", "down"):
        return jsonify({"error": "direction must be 'up' or 'down'"}), 400

    parent_vid, latest_xml = latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, leaf_name = mutate_move_leaf(latest_xml, task_id, direction)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500

    saved = save_after_mutation(
        lineage_id, parent_vid, new_xml,
        summary=f"Moved '{leaf_name}' {direction}",
    )
    return jsonify(saved)


# ----------------------------------------------------- expected action (modeler)
@app.post("/api/project/<lineage_id>/leaf/<task_id>/expected-action")
def project_set_expected_action(lineage_id, task_id):
    data = request.get_json(silent=True) or {}
    action_type = (data.get("type") or "").strip()

    parent_vid, latest_xml = latest_version_xml(lineage_id)
    if not latest_xml:
        return jsonify({"error": "lineage not found"}), 404
    try:
        new_xml, leaf_name, normalized = mutate_set_expected_action(
            latest_xml, task_id, action_type,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except ET.ParseError as e:
        return jsonify({"error": f"BPMN parse error: {e}"}), 500

    summary = (f"Set expected action='{normalized}' on '{leaf_name}'"
               if normalized else f"Cleared expected action on '{leaf_name}'")
    saved = save_after_mutation(lineage_id, parent_vid, new_xml, summary=summary)
    return jsonify({**saved, "expected_action": normalized})


# ----------------------------------------------------- action log (mobile)
@app.post("/api/project/<lineage_id>/task/<task_id>/actions")
def project_log_action(lineage_id, task_id):
    """Multipart form. Required fields: type, outcome. Optional: note,
    payload (JSON string), submitted_by, files[]. If outcome=='success',
    we mark the leaf done in the BPMN and dispatch handoff notifications,
    matching the existing /submit semantics."""
    type_ = (request.form.get("type") or "").strip()
    outcome = (request.form.get("outcome") or "").strip()
    note = (request.form.get("note") or "").strip() or None
    submitted_by = (request.form.get("submitted_by") or "").strip()[:120] or None
    payload_raw = request.form.get("payload") or ""
    payload = None
    if payload_raw:
        try:
            payload = json.loads(payload_raw)
            if not isinstance(payload, dict):
                raise ValueError("payload must be a JSON object")
        except (ValueError, TypeError) as e:
            return jsonify({"error": f"invalid payload JSON: {e}"}), 400

    try:
        action = record_action(
            lineage_id=lineage_id, task_id=task_id,
            type=type_, outcome=outcome, note=note,
            payload=payload, actor_id=None, actor_name=submitted_by,
            source="manual",
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    files = request.files.getlist("files") if request.files else []
    saved_files: list = []
    if files:
        try:
            saved_files = attach_files(action["id"], lineage_id, task_id, files)
        except FileTooLarge as e:
            return jsonify({"error": str(e), "action_id": action["id"]}), 413
        except DisallowedMime as e:
            return jsonify({"error": str(e), "action_id": action["id"]}), 415
        except ValueError as e:
            return jsonify({"error": str(e), "action_id": action["id"]}), 400

    bpmn_changed = False
    bpmn_version_id = None
    notifications_sent = 0
    new_xml = None
    if outcome == "success":
        parent_vid, latest_xml = latest_version_xml(lineage_id)
        if latest_xml:
            try:
                new_xml, was_done, task_name = mutate_mark_done(latest_xml, task_id)
            except ET.ParseError as e:
                return jsonify({
                    "action_id": action["id"], "files": saved_files,
                    "bpmn_update_error": f"parse error: {e}",
                })
            if not was_done and new_xml != latest_xml:
                saved = save_version(
                    lineage_id=lineage_id,
                    parent_id=parent_vid,
                    summary=f"Action: {task_name} — {type_}/{outcome}",
                    xml=new_xml,
                    user_prompt=(f"Action by {submitted_by}" if submitted_by else None),
                    provider="action-log",
                    llm_model="",
                )
                bpmn_version_id = saved["version_id"]
                bpmn_changed = True
                try:
                    notifications_sent = dispatch_handoff_notifications(
                        lineage_id=lineage_id,
                        completed_leaf_id=task_id,
                        new_xml=new_xml,
                    )
                except Exception as e:
                    app.logger.warning("notification dispatch failed for %s: %s", task_id, e)

    return jsonify({
        "action_id": action["id"],
        "action": action,
        "files": saved_files,
        "bpmn_changed": bpmn_changed,
        "bpmn_version_id": bpmn_version_id,
        "notifications_sent": notifications_sent,
    })


@app.get("/api/project/<lineage_id>/task/<task_id>/actions")
def project_list_actions(lineage_id, task_id):
    limit = request.args.get("limit", type=int)
    rows = actions_for_task(lineage_id, task_id, limit=limit)
    # Hydrate file metadata so the mobile history strip can render attachments
    # without an extra round-trip per action.
    for r in rows:
        r["files"] = files_for_action(r["id"])
    return jsonify({"actions": rows})


@app.get("/api/action/<int:action_id>/file/<int:file_id>")
def action_file_get(action_id, file_id):
    """Serve a single uploaded file. Path containment via UPLOADS_DIR.resolve()
    guards against any rel_path that tries to escape (defense-in-depth — paths
    are also sanitized at write time)."""
    rec = find_file(action_id, file_id)
    if not rec:
        abort(404)
    uploads_root = UPLOADS_DIR.resolve()
    target = (UPLOADS_DIR / rec["rel_path"]).resolve()
    try:
        target.relative_to(uploads_root)
    except ValueError:
        abort(404)
    if not target.exists() or not target.is_file():
        abort(404)
    rel = target.relative_to(uploads_root)
    return send_from_directory(
        str(uploads_root),
        str(rel).replace("\\", "/"),
        as_attachment=True,
        download_name=rec["filename"],
        mimetype=rec.get("mime") or "application/octet-stream",
    )


# --------------------------------------------------------------------- main
if __name__ == "__main__":
    init_db()
    UPLOADS_DIR.mkdir(exist_ok=True)
    app.run(host="0.0.0.0", port=8082, debug=False)
