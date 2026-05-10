"""Action-log persistence and file-attachment storage.

The route layer calls `record_action` to insert a row, then `attach_files`
to save uploads under UPLOADS_DIR/<lineage>/<task>/<action_id>/. Queries
(`actions_for_task`, `actions_for_lineage`) feed the per-leaf history strip
in mobile and the future manager dashboard.

Pure logic — no Flask, no HTTP. Mirrors the shape of `app.email`.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import UPLOADS_DIR
from .db import db, now_iso


# ---------------------------------------------------------- enums + limits
ACTION_TYPES = {"call", "text", "geocam", "app", "manual", "fill_form"}
USER_FACING_TYPES = ("call", "text", "geocam", "app", "manual")  # fill_form is synthesized
OUTCOMES = {"success", "partial", "failed", "pending"}

MAX_FILE_BYTES   = 25 * 1024 * 1024   # 25 MB
MAX_ACTION_BYTES = 100 * 1024 * 1024  # 100 MB total per action

# Whitelist — common photo / audio / doc / text formats. No executables.
ALLOWED_MIMES = {
    "image/jpeg", "image/png", "image/gif", "image/webp", "image/heic", "image/heif",
    "audio/mpeg", "audio/mp4", "audio/m4a", "audio/wav", "audio/x-wav",
    "audio/ogg", "audio/webm",
    "video/mp4", "video/quicktime", "video/webm",
    "application/pdf",
    "text/plain", "text/csv", "text/markdown",
    "application/json",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/zip",
}


# ---------------------------------------------------------- sanitize
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_filename(name: str) -> str:
    """Strip path separators, NULL bytes, control chars; collapse to
    [A-Za-z0-9._-]+. Cap at 200 chars. Empty input raises ValueError."""
    if name is None:
        raise ValueError("filename is empty")
    s = str(name).replace("\x00", "").strip()
    # Drop any directory parts the client may have sent (Path() handles
    # both / and \ on Windows for the original name string).
    s = Path(s).name
    s = _SAFE_FILENAME_RE.sub("_", s)
    s = s.strip("._-") or ""
    if not s:
        raise ValueError("filename is empty after sanitization")
    return s[:200]


# ---------------------------------------------------------- record
def record_action(*, lineage_id, task_id, type, outcome, note=None,
                  payload=None, actor_id=None, actor_name=None,
                  source="manual") -> dict:
    """Insert an actions row. Returns the saved record (no files attached
    yet — call attach_files separately)."""
    if type not in ACTION_TYPES:
        raise ValueError(f"type must be one of {sorted(ACTION_TYPES)}")
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome must be one of {sorted(OUTCOMES)}")
    payload_json = json.dumps(payload) if payload else None
    now = now_iso()
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO actions
                  (lineage_id, task_id, type, outcome, note, payload,
                   actor_id, actor_name, source, created_at)
                  VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (lineage_id, task_id, type, outcome, note, payload_json,
             actor_id, actor_name, source, now),
        )
        conn.commit()
        action_id = cur.lastrowid
    return {
        "id": action_id,
        "lineage_id": lineage_id,
        "task_id": task_id,
        "type": type,
        "outcome": outcome,
        "note": note,
        "payload": payload or None,
        "actor_id": actor_id,
        "actor_name": actor_name,
        "source": source,
        "created_at": now,
    }


# ---------------------------------------------------------- file attach
class FileTooLarge(ValueError):
    pass


class DisallowedMime(ValueError):
    pass


def _action_dir(lineage_id: str, task_id: str, action_id: int) -> Path:
    """Compute the on-disk directory for an action's uploads. Components are
    sanitized so a malicious lineage_id or task_id can't escape UPLOADS_DIR."""
    lid = sanitize_filename(lineage_id)
    tid = sanitize_filename(task_id)
    return UPLOADS_DIR / lid / tid / str(int(action_id))


def attach_files(action_id: int, lineage_id: str, task_id: str,
                 files: list) -> list[dict]:
    """Save uploaded files under UPLOADS_DIR and INSERT action_files rows.

    `files` is a list of objects each with:
      .filename   — client-supplied name (sanitized here)
      .mimetype   — client-supplied MIME (validated against ALLOWED_MIMES)
      .stream     — readable stream OR `.read()` returns bytes
      .save(path) — Werkzeug FileStorage convenience (preferred when present)

    Returns the list of saved file metadata. Raises FileTooLarge or
    DisallowedMime on policy violations (no partial state — caller should
    decide whether to delete the parent action row)."""
    if not files:
        return []
    target_dir = _action_dir(lineage_id, task_id, action_id)
    target_dir.mkdir(parents=True, exist_ok=True)

    saved: list[dict] = []
    total_bytes = 0
    now = now_iso()

    for f in files:
        raw_name = getattr(f, "filename", None)
        if not raw_name:
            continue
        clean_name = sanitize_filename(raw_name)
        mime = (getattr(f, "mimetype", None) or "application/octet-stream").lower()
        if mime not in ALLOWED_MIMES:
            raise DisallowedMime(f"mime '{mime}' is not allowed")

        # Resolve final path; ensure containment under UPLOADS_DIR.
        target = (target_dir / clean_name).resolve()
        if not str(target).startswith(str(UPLOADS_DIR.resolve())):
            raise ValueError("upload path escapes UPLOADS_DIR")
        if target.exists():
            stem = target.stem
            suffix = target.suffix
            i = 1
            while target.exists():
                target = (target_dir / f"{stem}_{i}{suffix}").resolve()
                i += 1

        # Save. Prefer Werkzeug's .save (streams without loading into memory),
        # otherwise read .stream into bytes.
        if hasattr(f, "save"):
            f.save(str(target))
        else:
            data = f.stream.read() if hasattr(f, "stream") else f.read()
            target.write_bytes(data)

        size = target.stat().st_size
        if size > MAX_FILE_BYTES:
            target.unlink(missing_ok=True)
            raise FileTooLarge(f"file '{clean_name}' is {size} bytes (max {MAX_FILE_BYTES})")
        total_bytes += size
        if total_bytes > MAX_ACTION_BYTES:
            target.unlink(missing_ok=True)
            raise FileTooLarge(f"total upload size exceeds {MAX_ACTION_BYTES} bytes")

        # Store path relative to UPLOADS_DIR so the file-serve handler can
        # resolve it back without trusting any client input.
        rel_path = str(target.relative_to(UPLOADS_DIR.resolve())).replace("\\", "/")

        with db() as conn:
            cur = conn.execute(
                """INSERT INTO action_files
                      (action_id, filename, mime, size_bytes, rel_path, created_at)
                      VALUES (?, ?, ?, ?, ?, ?)""",
                (action_id, clean_name, mime, size, rel_path, now),
            )
            conn.commit()
            file_id = cur.lastrowid
        saved.append({
            "id": file_id,
            "action_id": action_id,
            "filename": clean_name,
            "mime": mime,
            "size_bytes": size,
            "rel_path": rel_path,
            "created_at": now,
        })
    return saved


# ---------------------------------------------------------- queries
def _hydrate_action_row(row) -> dict:
    d = dict(row)
    if d.get("payload"):
        try:
            d["payload"] = json.loads(d["payload"])
        except (TypeError, ValueError):
            pass
    return d


def actions_for_task(lineage_id: str, task_id: str,
                     limit: int | None = None) -> list[dict]:
    """Return all actions for a leaf, newest-first, with file_count overlay."""
    sql = (
        "SELECT a.*, "
        "   (SELECT COUNT(*) FROM action_files af WHERE af.action_id = a.id) AS file_count "
        "FROM actions a WHERE a.lineage_id = ? AND a.task_id = ? "
        "ORDER BY a.created_at DESC, a.id DESC"
    )
    args = (lineage_id, task_id)
    if limit:
        sql += " LIMIT ?"
        args = (lineage_id, task_id, int(limit))
    with db() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [_hydrate_action_row(r) for r in rows]


def files_for_action(action_id: int) -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            """SELECT id, action_id, filename, mime, size_bytes, rel_path, created_at
                 FROM action_files WHERE action_id = ?
                 ORDER BY id ASC""",
            (action_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def actions_for_lineage(lineage_id: str, limit: int = 200) -> list[dict]:
    """Newest-first list of all actions in a lineage. For the future manager
    dashboard; tested but not yet rendered."""
    with db() as conn:
        rows = conn.execute(
            """SELECT a.*, (SELECT COUNT(*) FROM action_files af WHERE af.action_id = a.id) AS file_count
                 FROM actions a WHERE a.lineage_id = ?
                 ORDER BY a.created_at DESC, a.id DESC
                 LIMIT ?""",
            (lineage_id, int(limit)),
        ).fetchall()
    return [_hydrate_action_row(r) for r in rows]


def latest_action_overlay(lineage_id: str) -> dict[str, dict]:
    """For tree-builder overlay: per task_id, return {last_outcome,
    last_at, count}."""
    with db() as conn:
        rows = conn.execute(
            """SELECT task_id,
                      COUNT(*) AS count,
                      MAX(created_at) AS last_at
                 FROM actions
                WHERE lineage_id = ?
                GROUP BY task_id""",
            (lineage_id,),
        ).fetchall()
        # Then fetch the latest outcome per task_id (one query, joined).
        outcomes = conn.execute(
            """SELECT a.task_id, a.outcome
                 FROM actions a
                 JOIN (SELECT task_id, MAX(created_at) AS m FROM actions
                        WHERE lineage_id = ? GROUP BY task_id) latest
                   ON a.task_id = latest.task_id AND a.created_at = latest.m
                WHERE a.lineage_id = ?""",
            (lineage_id, lineage_id),
        ).fetchall()
    last_outcome = {r["task_id"]: r["outcome"] for r in outcomes}
    return {
        r["task_id"]: {
            "actions_count": r["count"],
            "last_action_at": r["last_at"],
            "last_action_outcome": last_outcome.get(r["task_id"]),
        }
        for r in rows
    }


def find_file(action_id: int, file_id: int) -> dict | None:
    """Look up a file by its compound id. Returns the row or None.
    Caller is responsible for resolving rel_path against UPLOADS_DIR."""
    with db() as conn:
        row = conn.execute(
            """SELECT id, action_id, filename, mime, size_bytes, rel_path, created_at
                 FROM action_files WHERE id = ? AND action_id = ?""",
            (int(file_id), int(action_id)),
        ).fetchone()
    return dict(row) if row else None
