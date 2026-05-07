"""SMTP transport + handoff notification dispatcher.

Two responsibilities:
  - send_email() — wraps smtplib with env-driven config + dry-run fallback.
  - dispatch_handoff_notifications() — finds the next not-done leaf after a
    just-completed one, compares owners, emails the new owner(s) if it's a
    handoff, and records every send (success / dry-run / failure) in the
    notifications table.

Both `users_for_role` and `record_notification` are exposed because route
handlers also need them (e.g. for the Activity tab).
"""

from __future__ import annotations

import os
import smtplib
import xml.etree.ElementTree as ET
from email.message import EmailMessage

from .bpmn import (
    all_leaves_in_doc_order,
    project_name_from_xml,
    read_documentation,
    read_spiff_props,
)
from .db import db, now_iso


# ---------------------------------------------------------- SMTP config
def smtp_config() -> dict:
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


def send_email(to_email: str, subject: str, body: str) -> tuple[str, str | None]:
    """Send an email via the configured SMTP server. Returns (status, error)
    where status is 'sent', 'dry-run', or 'failed'."""
    cfg = smtp_config()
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


# ---------------------------------------------------------- DB helpers
def record_notification(*, lineage_id, task_id, task_name, to_email, to_name,
                        role, subject, body, status, error=None) -> int:
    """Insert a notifications row. Returns the new row id."""
    now = now_iso()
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


def users_for_role(role: str) -> list[dict]:
    """Find users whose `roles` (csv) contains the given role string,
    case-insensitive. Returns list of {id, name, email, roles}."""
    role = (role or "").strip()
    if not role:
        return []
    role_lc = role.lower()
    out: list = []
    with db() as conn:
        rows = conn.execute("SELECT id, name, email, roles FROM users").fetchall()
    for r in rows:
        roles = [s.strip().lower() for s in (r["roles"] or "").split(",") if s.strip()]
        if role_lc in roles:
            out.append(dict(r))
    return out


# ---------------------------------------------------------- handoff
def dispatch_handoff_notifications(*, lineage_id: str, completed_leaf_id: str,
                                   new_xml: str) -> int:
    """After a leaf flips to done, find the next not-done leaf in document
    order. If its owner_primary differs from the just-completed leaf's owner,
    that's a handoff — email primary + secondary owners (resolved via the
    users table). Returns the number of notification records created."""
    try:
        root = ET.fromstring(new_xml)
    except ET.ParseError:
        return 0

    leaves = all_leaves_in_doc_order(root)
    completed_idx = next(
        (i for i, l in enumerate(leaves) if l.get("id") == completed_leaf_id),
        -1,
    )
    if completed_idx < 0:
        return 0
    completed = leaves[completed_idx]
    completed_owner = read_spiff_props(completed).get("owner_primary", "")

    next_leaf = None
    for j in range(completed_idx + 1, len(leaves)):
        if read_spiff_props(leaves[j]).get("status") != "done":
            next_leaf = leaves[j]
            break
    if next_leaf is None:
        return 0
    next_props = read_spiff_props(next_leaf)
    next_primary = next_props.get("owner_primary", "")
    next_secondary = next_props.get("owner_secondary", "")

    if next_primary and next_primary == completed_owner:
        return 0  # same owner, no handoff

    project_name = project_name_from_xml(new_xml)
    next_id = next_leaf.get("id")
    next_name = next_leaf.get("name") or next_id
    next_app_link = next_props.get("app_link", "")
    next_notes = read_documentation(next_leaf)

    sent = 0
    seen_emails: set = set()
    for role in [next_primary, next_secondary]:
        if not role:
            continue
        for u in users_for_role(role):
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
            status, err = send_email(email, subject, body)
            record_notification(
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
