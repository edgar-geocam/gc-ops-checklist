"""HTTP tests for the action-log endpoints — set-expected-action, POST/GET
actions (with file uploads), and per-file serving. Mirrors test_api.py's
shape and uses the existing `fresh_project` fixture for a clean lineage.

Server must be running on :8082 (the conftest-level fixture skips otherwise)."""

from __future__ import annotations

import io
import time

import pytest
import requests


# ------------------------------------------------------- helpers
def _leaves_in_first_hl(tree):
    return tree["stages"][0]["children"][0]["children"]


def _set_expected(base, lid, leaf_id, action_type):
    return requests.post(
        f"{base}/api/project/{lid}/leaf/{leaf_id}/expected-action",
        json={"type": action_type},
        timeout=10,
    )


def _post_action(base, lid, leaf_id, *, type_, outcome, note=None,
                 payload=None, submitted_by="tester", files=None):
    """POST a multipart action. Returns the requests.Response."""
    data = {"type": type_, "outcome": outcome, "submitted_by": submitted_by}
    if note is not None:
        data["note"] = note
    if payload is not None:
        import json as _json
        data["payload"] = _json.dumps(payload)
    return requests.post(
        f"{base}/api/project/{lid}/task/{leaf_id}/actions",
        data=data,
        files=files,
        timeout=15,
    )


# ------------------------------------------------------- expected-action
def test_set_expected_action_persists_in_tree(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    r = _set_expected(base_url, fresh_project.lineage_id, leaf_id, "call")
    assert r.ok, r.text
    leaves = _leaves_in_first_hl(fresh_project.tree())
    leaf = next(l for l in leaves if l["id"] == leaf_id)
    assert leaf["expected_action"] == "call"


def test_set_expected_action_clears_back_to_synthesis(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    _set_expected(base_url, fresh_project.lineage_id, leaf_id, "call")
    r = _set_expected(base_url, fresh_project.lineage_id, leaf_id, "")
    assert r.ok, r.text
    leaves = _leaves_in_first_hl(fresh_project.tree())
    leaf = next(l for l in leaves if l["id"] == leaf_id)
    # synthesized: indoor template's first leaf has a form schema → fill_form
    assert leaf["expected_action"] in ("fill_form", "manual")


def test_set_expected_action_rejects_invalid(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    r = _set_expected(base_url, fresh_project.lineage_id, leaf_id, "videocall")
    assert r.status_code == 400


# ------------------------------------------------------- actions: outcome=failed
def test_failed_action_records_row_but_does_not_complete(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    _set_expected(base_url, fresh_project.lineage_id, leaf_id, "call")
    r = _post_action(base_url, fresh_project.lineage_id, leaf_id,
                     type_="call", outcome="failed", note="no answer")
    assert r.ok, r.text
    body = r.json()
    assert body["action_id"]
    assert body["bpmn_changed"] is False
    leaf = next(l for l in _leaves_in_first_hl(fresh_project.tree())
                if l["id"] == leaf_id)
    assert leaf["live_status"] != "done"
    assert leaf["actions_count"] == 1


# ------------------------------------------------------- actions: outcome=success
def test_successful_action_completes_leaf_and_creates_version(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    _set_expected(base_url, fresh_project.lineage_id, leaf_id, "call")
    n_before = len(fresh_project.versions())
    r = _post_action(base_url, fresh_project.lineage_id, leaf_id,
                     type_="call", outcome="success",
                     note="Spoke to client, confirmed schedule",
                     payload={"contact": "Acme PM", "duration_min": 7})
    assert r.ok, r.text
    body = r.json()
    assert body["bpmn_changed"] is True
    assert body["bpmn_version_id"]
    assert len(fresh_project.versions()) == n_before + 1
    leaf = next(l for l in _leaves_in_first_hl(fresh_project.tree())
                if l["id"] == leaf_id)
    assert leaf["live_status"] == "done"
    assert leaf["last_action_outcome"] == "success"


def test_successful_action_idempotent_on_already_done(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    _set_expected(base_url, fresh_project.lineage_id, leaf_id, "manual")
    _post_action(base_url, fresh_project.lineage_id, leaf_id,
                 type_="manual", outcome="success")
    n = len(fresh_project.versions())
    r = _post_action(base_url, fresh_project.lineage_id, leaf_id,
                     type_="manual", outcome="success", note="follow-up")
    assert r.ok
    body = r.json()
    # Action row created, but no second BPMN version (mark_done is idempotent).
    assert body["action_id"]
    assert body["bpmn_changed"] is False
    assert len(fresh_project.versions()) == n


# ------------------------------------------------------- file uploads
def test_action_with_files_round_trips_through_serve_endpoint(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    _set_expected(base_url, fresh_project.lineage_id, leaf_id, "geocam")
    payload = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64  # minimally-PNG-shaped bytes
    files = [
        ("files", ("evidence.png", io.BytesIO(payload), "image/png")),
        ("files", ("notes.txt", io.BytesIO(b"hello world"), "text/plain")),
    ]
    r = _post_action(base_url, fresh_project.lineage_id, leaf_id,
                     type_="geocam", outcome="partial",
                     note="captured indoor pass", files=files)
    assert r.ok, r.text
    body = r.json()
    assert len(body["files"]) == 2
    aid = body["action_id"]
    fids = [f["id"] for f in body["files"]]

    # GET each file
    for fid, expect in zip(fids, [payload, b"hello world"]):
        rg = requests.get(f"{base_url}/api/action/{aid}/file/{fid}", timeout=10)
        assert rg.ok, rg.text
        assert rg.content == expect


def test_disallowed_mime_rejected(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    _set_expected(base_url, fresh_project.lineage_id, leaf_id, "manual")
    files = [("files", ("malicious.exe", io.BytesIO(b"MZ"), "application/x-msdownload"))]
    r = _post_action(base_url, fresh_project.lineage_id, leaf_id,
                     type_="manual", outcome="success", files=files)
    assert r.status_code == 415, r.text


def test_path_traversal_filename_is_sanitized(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    _set_expected(base_url, fresh_project.lineage_id, leaf_id, "manual")
    files = [("files", ("../../etc/passwd", io.BytesIO(b"x"), "text/plain"))]
    r = _post_action(base_url, fresh_project.lineage_id, leaf_id,
                     type_="manual", outcome="partial", files=files)
    assert r.ok, r.text
    saved = r.json()["files"]
    # filename strips path parts and forbidden chars
    assert all("/" not in f["filename"] and "\\" not in f["filename"]
               and ".." not in f["filename"] for f in saved)


# ------------------------------------------------------- list endpoint
def test_list_actions_newest_first_with_file_counts(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    _set_expected(base_url, fresh_project.lineage_id, leaf_id, "manual")
    _post_action(base_url, fresh_project.lineage_id, leaf_id,
                 type_="manual", outcome="failed", note="first")
    files = [("files", ("a.txt", io.BytesIO(b"x"), "text/plain"))]
    _post_action(base_url, fresh_project.lineage_id, leaf_id,
                 type_="manual", outcome="partial", note="second", files=files)
    r = requests.get(
        f"{base_url}/api/project/{fresh_project.lineage_id}/task/{leaf_id}/actions",
        timeout=10,
    )
    assert r.ok
    actions = r.json()["actions"]
    assert len(actions) == 2
    # newest-first: 'second' came after 'first'
    assert actions[0]["note"] == "second"
    assert actions[0]["file_count"] == 1
    assert actions[1]["note"] == "first"
    assert actions[1]["file_count"] == 0


# ------------------------------------------------------- file serve guards
def test_file_get_with_bad_action_id_returns_404(fresh_project, base_url):
    # post a file then ask for it under a different action id
    leaf_id = fresh_project.leaf_id()
    _set_expected(base_url, fresh_project.lineage_id, leaf_id, "manual")
    files = [("files", ("a.txt", io.BytesIO(b"x"), "text/plain"))]
    r = _post_action(base_url, fresh_project.lineage_id, leaf_id,
                     type_="manual", outcome="failed", files=files)
    fid = r.json()["files"][0]["id"]
    rg = requests.get(f"{base_url}/api/action/999999/file/{fid}", timeout=10)
    assert rg.status_code == 404


# ------------------------------------------------------- form endpoint surfaces
def test_form_endpoint_includes_expected_action_and_recent(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    _set_expected(base_url, fresh_project.lineage_id, leaf_id, "text")
    _post_action(base_url, fresh_project.lineage_id, leaf_id,
                 type_="text", outcome="failed", note="ping")
    r = requests.get(
        f"{base_url}/api/project/{fresh_project.lineage_id}/task/{leaf_id}/form",
        timeout=10,
    )
    assert r.ok
    data = r.json()
    assert data["expected_action"] == "text"
    assert isinstance(data["recent_actions"], list)
    assert len(data["recent_actions"]) >= 1
    assert data["recent_actions"][0]["note"] == "ping"
