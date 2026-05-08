"""Direct HTTP tests for the backend API. Fast — no browser. Covers every
mutation endpoint, the project-tree, users CRUD, notifications, the handoff
trigger, and the dry-run path."""

from __future__ import annotations

import time

import pytest
import requests


def _get_tree(base, lid):
    r = requests.get(f"{base}/api/project/{lid}/tree", timeout=10)
    r.raise_for_status()
    return r.json()


def _hl_with_leaves(tree, count=2):
    """Find an HL that has at least `count` leaves, returning (stage, hl)."""
    for stage in tree["stages"]:
        for hl in stage["children"]:
            if len(hl["children"]) >= count:
                return stage, hl
    raise AssertionError(f"no HL with >= {count} leaves")


# --------------------------------------------------- /api/templates
def test_list_templates(base_url):
    r = requests.get(f"{base_url}/api/templates", timeout=10)
    assert r.ok
    data = r.json()
    assert isinstance(data, list)
    names = [t["name"] for t in data]
    assert any("Indoor" in n for n in names), names
    assert any("Driving" in n for n in names), names


# --------------------------------------------------- /api/save + /api/lineages
def test_save_creates_lineage(fresh_project, base_url):
    lineages = requests.get(f"{base_url}/api/lineages").json()
    assert any(l["lineage_id"] == fresh_project.lineage_id for l in lineages)


def test_tree_reports_project_name(fresh_project):
    t = fresh_project.tree()
    assert t["project_name"] == fresh_project.name
    assert len(t["stages"]) == 5  # template has 5 stages


# --------------------------------------------------- task submission
def test_submit_flips_status_and_creates_version(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    n_before = len(fresh_project.versions())
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/task/{leaf_id}/submit",
        json={"submitted_by": "tester", "form_data": {}},
    )
    assert r.ok
    body = r.json()
    assert body["bpmn_changed"] is True
    assert body["bpmn_version_id"]
    # Version count grew
    assert len(fresh_project.versions()) == n_before + 1
    # Status now done
    leaf = next(
        l for s in fresh_project.tree()["stages"] for h in s["children"]
        for l in h["children"] if l["id"] == leaf_id
    )
    assert leaf["status"] == "done"


def test_resubmit_is_idempotent(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/task/{leaf_id}/submit",
        json={"submitted_by": "tester", "form_data": {}},
    )
    n = len(fresh_project.versions())
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/task/{leaf_id}/submit",
        json={"submitted_by": "tester", "form_data": {}},
    )
    assert r.ok
    assert r.json()["bpmn_changed"] is False
    assert len(fresh_project.versions()) == n  # unchanged


# --------------------------------------------------- add leaf
def test_add_leaf(fresh_project, base_url):
    hl_id = fresh_project.hl_id()
    n_before = len(fresh_project.tree()["stages"][0]["children"][0]["children"])
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/hl/{hl_id}/leaves",
        json={"name": "API-test added step"},
    )
    assert r.ok, r.text
    body = r.json()
    assert "leaf_id" in body
    assert body["leaf_id"].startswith("UserTask_")
    after = fresh_project.tree()["stages"][0]["children"][0]["children"]
    assert len(after) == n_before + 1
    assert after[-1]["name"] == "API-test added step"
    assert fresh_project.tree()["stages"][0]["children"][0]["total"] == str(n_before + 1)


def test_add_leaf_requires_name(fresh_project, base_url):
    hl_id = fresh_project.hl_id()
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/hl/{hl_id}/leaves",
        json={"name": ""},
    )
    assert r.status_code == 400


# --------------------------------------------------- rename leaf
def test_rename_leaf(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{leaf_id}/rename",
        json={"name": "API-test renamed"},
    )
    assert r.ok, r.text
    leaf = next(
        l for s in fresh_project.tree()["stages"] for h in s["children"]
        for l in h["children"] if l["id"] == leaf_id
    )
    assert leaf["name"] == "API-test renamed"


def test_rename_unchanged_is_noop(fresh_project, base_url):
    tree = fresh_project.tree()
    leaf = tree["stages"][0]["children"][0]["children"][0]
    n_before = len(fresh_project.versions())
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{leaf['id']}/rename",
        json={"name": leaf["name"]},
    )
    assert r.ok
    assert r.json().get("unchanged") is True
    assert len(fresh_project.versions()) == n_before


# --------------------------------------------------- remove leaf
def test_remove_leaf_stitches_chain(fresh_project, base_url):
    tree = fresh_project.tree()
    _, hl = _hl_with_leaves(tree, count=3)
    middle_leaf = hl["children"][1]
    n_before = len(hl["children"])
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{middle_leaf['id']}/remove",
    )
    assert r.ok, r.text
    # Re-fetch the same HL by id (doc order may have shifted in other HLs)
    new_tree = fresh_project.tree()
    new_hl = next(
        h for s in new_tree["stages"] for h in s["children"] if h["id"] == hl["id"]
    )
    assert len(new_hl["children"]) == n_before - 1
    assert all(l["id"] != middle_leaf["id"] for l in new_hl["children"])


# --------------------------------------------------- move leaf
def test_move_leaf_swaps_doc_order(fresh_project, base_url):
    tree = fresh_project.tree()
    _, hl = _hl_with_leaves(tree, count=3)
    second = hl["children"][1]
    first_id = hl["children"][0]["id"]
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{second['id']}/move",
        json={"direction": "up"},
    )
    assert r.ok, r.text
    new_tree = fresh_project.tree()
    new_hl = next(
        h for s in new_tree["stages"] for h in s["children"] if h["id"] == hl["id"]
    )
    assert new_hl["children"][0]["id"] == second["id"]
    assert new_hl["children"][1]["id"] == first_id


def test_move_first_up_errors(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{leaf_id}/move",
        json={"direction": "up"},
    )
    assert r.status_code == 400


# --------------------------------------------------- app link
def test_set_app_link(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{leaf_id}/app-link",
        json={"url": "https://production.geocam.io/p/123"},
    )
    assert r.ok, r.text
    leaf = next(
        l for s in fresh_project.tree()["stages"] for h in s["children"]
        for l in h["children"] if l["id"] == leaf_id
    )
    assert leaf["app_link"] == "https://production.geocam.io/p/123"


def test_app_link_blocks_javascript_scheme(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{leaf_id}/app-link",
        json={"url": "javascript:alert(1)"},
    )
    assert r.status_code == 400


def test_clear_app_link(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{leaf_id}/app-link",
        json={"url": "https://example.test/x"},
    )
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{leaf_id}/app-link",
        json={"url": ""},
    )
    assert r.ok
    leaf = next(
        l for s in fresh_project.tree()["stages"] for h in s["children"]
        for l in h["children"] if l["id"] == leaf_id
    )
    assert leaf["app_link"] == ""


# --------------------------------------------------- notes
def test_set_notes(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{leaf_id}/notes",
        json={"notes": "API-test note body\nwith two lines"},
    )
    assert r.ok, r.text
    # Form endpoint exposes notes
    f = requests.get(
        f"{base_url}/api/project/{fresh_project.lineage_id}/task/{leaf_id}/form"
    ).json()
    assert "API-test note body" in f["notes"]


# --------------------------------------------------- users CRUD
def test_set_owner(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{leaf_id}/owner",
        json={"primary": "PM", "secondary": "FieldLead", "poc": "Office"},
    )
    assert r.ok, r.text
    leaf = next(
        l for s in fresh_project.tree()["stages"] for h in s["children"]
        for l in h["children"] if l["id"] == leaf_id
    )
    assert leaf["owner_primary"] == "PM"
    assert leaf["owner_secondary"] == "FieldLead"
    assert leaf["poc"] == "Office"


def test_clear_owner_secondary(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{leaf_id}/owner",
        json={"secondary": "FieldLead"},
    )
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{leaf_id}/owner",
        json={"secondary": ""},
    )
    assert r.ok
    leaf = next(
        l for s in fresh_project.tree()["stages"] for h in s["children"]
        for l in h["children"] if l["id"] == leaf_id
    )
    assert leaf["owner_secondary"] == ""


def test_set_status(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{leaf_id}/status",
        json={"status": "blocked"},
    )
    assert r.ok, r.text
    leaf = next(
        l for s in fresh_project.tree()["stages"] for h in s["children"]
        for l in h["children"] if l["id"] == leaf_id
    )
    assert leaf["status"] == "blocked"
    # Done status flips parent counters too
    requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{leaf_id}/status",
        json={"status": "done"},
    )
    hl = fresh_project.tree()["stages"][0]["children"][0]
    assert int(hl["completed"]) >= 1


def test_status_validates_value(fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{leaf_id}/status",
        json={"status": "garbage"},
    )
    assert r.status_code == 400


def test_users_crud(base_url):
    # Create
    name = f"Test User {int(time.time() * 1000)}"
    email = f"u{int(time.time() * 1000)}@e2e.test"
    created = requests.post(
        f"{base_url}/api/users",
        json={"name": name, "email": email, "roles": "TestRoleX"},
    ).json()
    uid = created["id"]
    try:
        # List finds it
        users = requests.get(f"{base_url}/api/users").json()
        assert any(u["id"] == uid for u in users)
        # Update
        r = requests.patch(
            f"{base_url}/api/users/{uid}",
            json={"roles": "TestRoleX,TestRoleY"},
        )
        assert r.ok
        assert "TestRoleY" in r.json()["roles"]
    finally:
        requests.delete(f"{base_url}/api/users/{uid}")
    # Verify delete
    users = requests.get(f"{base_url}/api/users").json()
    assert all(u["id"] != uid for u in users)


def test_create_user_validates_email(base_url):
    r = requests.post(
        f"{base_url}/api/users",
        json={"name": "x", "email": "not-an-email"},
    )
    assert r.status_code == 400


# --------------------------------------------------- notifications + handoff
def test_project_membership_crud(fresh_project, base_url):
    name = f"Member Test {int(time.time() * 1000)}"
    user = requests.post(
        f"{base_url}/api/users",
        json={"name": name, "email": f"m{int(time.time()*1000)}@e2e.test", "roles": "Operator"},
    ).json()
    try:
        # Initially not a member
        members = requests.get(f"{base_url}/api/project/{fresh_project.lineage_id}/users").json()
        assert all(m["id"] != user["id"] for m in members)
        # /api/lineages?user_id sees nothing yet
        ls = requests.get(f"{base_url}/api/lineages?user_id={user['id']}").json()
        assert all(l["lineage_id"] != fresh_project.lineage_id for l in ls)
        # Add
        r = requests.post(
            f"{base_url}/api/project/{fresh_project.lineage_id}/users",
            json={"user_id": user["id"]},
        )
        assert r.ok, r.text
        # List shows them
        members = requests.get(f"{base_url}/api/project/{fresh_project.lineage_id}/users").json()
        assert any(m["id"] == user["id"] for m in members)
        # Lineage filter shows the project
        ls = requests.get(f"{base_url}/api/lineages?user_id={user['id']}").json()
        assert any(l["lineage_id"] == fresh_project.lineage_id for l in ls)
        # Adding again is 409
        r = requests.post(
            f"{base_url}/api/project/{fresh_project.lineage_id}/users",
            json={"user_id": user["id"]},
        )
        assert r.status_code == 409
        # Remove
        r = requests.delete(f"{base_url}/api/project/{fresh_project.lineage_id}/users/{user['id']}")
        assert r.ok
        ls = requests.get(f"{base_url}/api/lineages?user_id={user['id']}").json()
        assert all(l["lineage_id"] != fresh_project.lineage_id for l in ls)
    finally:
        requests.delete(f"{base_url}/api/users/{user['id']}")


def test_handoff_triggers_notification(fresh_project, base_url):
    """Completing a task whose successor has a different owner_primary should
    create at least one notification record."""
    # Make sure a user exists for the successor's role. The indoor template's
    # third leaf in the first HL is the SendTask owned by "Dispatcher", whose
    # successor is in the next HL owned by "Operator".
    name = f"Handoff Tester {int(time.time() * 1000)}"
    email = f"handoff{int(time.time() * 1000)}@e2e.test"
    user = requests.post(
        f"{base_url}/api/users",
        json={"name": name, "email": email, "roles": "Operator"},
    ).json()
    try:
        # Find the SendTask_Dispatch (last task of Dispatcher HL) and submit it.
        # In our indoor template that's stage 0, hl 0, leaf 2.
        leaf = fresh_project.tree()["stages"][0]["children"][0]["children"][2]
        prev_n = requests.get(
            f"{base_url}/api/notifications?lineage_id={fresh_project.lineage_id}"
        ).json()["notifications"]
        r = requests.post(
            f"{base_url}/api/project/{fresh_project.lineage_id}/task/{leaf['id']}/submit",
            json={"submitted_by": "handoff-test", "form_data": {}},
        )
        assert r.ok, r.text
        body = r.json()
        # Expect at least one notification dispatched (dry-run is fine).
        assert body["notifications_sent"] >= 1
        # And the notifications endpoint should reflect it.
        new_n = requests.get(
            f"{base_url}/api/notifications?lineage_id={fresh_project.lineage_id}"
        ).json()["notifications"]
        assert len(new_n) > len(prev_n)
        # The new ones should target our test email.
        latest = new_n[0]
        assert latest["to_email"] == email
        assert latest["status"] in ("sent", "dry-run")
    finally:
        requests.delete(f"{base_url}/api/users/{user['id']}")


# --------------------------------------------------- flat-process tree fallback
def test_flat_bpmn_surfaces_tasks_via_synthetic_stage(base_url):
    """A BPMN that doesn't follow Stage→HL→Leaf (e.g. a Camunda 8 workflow
    with serviceTasks + a userTask directly under <bpmn:process>) should
    still produce a renderable tree: one synthetic stage wrapping one
    synthetic HL whose children are the direct leaves."""
    from pathlib import Path
    xml = (Path(__file__).resolve().parent / "fixtures" / "pii-web-qaqc.bpmn").read_text()
    r = requests.post(
        f"{base_url}/api/save",
        json={"xml": xml, "summary": "flat-bpmn test"},
        timeout=10,
    )
    r.raise_for_status()
    lid = r.json()["lineage_id"]
    tree = requests.get(f"{base_url}/api/project/{lid}/tree", timeout=10).json()
    assert tree["project_name"] == "PII Web QAQC"
    assert len(tree["stages"]) == 1, tree
    stage = tree["stages"][0]
    assert stage.get("synthetic") is True
    assert stage["id"] == "__flat_stage__"
    assert len(stage["children"]) == 1
    hl = stage["children"][0]
    assert hl.get("synthetic") is True
    assert hl["id"] == "__flat_hl__"
    leaf_ids = {l["id"] for l in hl["children"]}
    # qaqc_pii_output is the userTask we want surfaced for editing
    assert "qaqc_pii_output" in leaf_ids, leaf_ids
    # service tasks come along too — they're status-trackable leaves
    assert {"download", "run_pii", "upload", "check_outputs"} <= leaf_ids


def test_flat_bpmn_leaf_status_round_trips(base_url):
    """Setting status on a leaf inside a synthetic-HL flat BPMN should
    persist via the same /leaf/<id>/status mutation path used by tree BPMNs."""
    from pathlib import Path
    xml = (Path(__file__).resolve().parent / "fixtures" / "pii-web-qaqc.bpmn").read_text()
    r = requests.post(
        f"{base_url}/api/save",
        json={"xml": xml, "summary": "flat-bpmn status test"},
        timeout=10,
    )
    r.raise_for_status()
    lid = r.json()["lineage_id"]
    r = requests.post(
        f"{base_url}/api/project/{lid}/leaf/qaqc_pii_output/status",
        json={"status": "blocked"},
        timeout=10,
    )
    r.raise_for_status()
    tree = requests.get(f"{base_url}/api/project/{lid}/tree", timeout=10).json()
    leaves = tree["stages"][0]["children"][0]["children"]
    leaf = next(l for l in leaves if l["id"] == "qaqc_pii_output")
    assert leaf["status"] == "blocked"
