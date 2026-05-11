"""HTTP tests for the palette mutators — phase / HL / gateway creation and
the extended leaf endpoint (capture_mode / assignee / cadence / is_hard_stop).

Server must be running on :8082. Uses the existing `fresh_project` fixture
(indoor-walking-capture template = 5-stage shape) so we also implicitly test
mixed-mode: adding new Phase_* nodes alongside legacy Stage_* nodes.
"""

from __future__ import annotations

import requests


def _tree(base, lid):
    r = requests.get(f"{base}/api/project/{lid}/tree", timeout=10)
    r.raise_for_status()
    return r.json()


def _has_node_with_id(tree, target_id):
    for stage in tree.get("stages", []):
        if stage["id"] == target_id:
            return True
        for hl in stage.get("children", []):
            if hl["id"] == target_id:
                return True
            for leaf in hl.get("children", []):
                if leaf["id"] == target_id:
                    return True
    return False


def _find_leaf(tree, leaf_id):
    for stage in tree.get("stages", []):
        for hl in stage.get("children", []):
            for leaf in hl.get("children", []):
                if leaf["id"] == leaf_id:
                    return leaf
    return None


# ---------------------------------------------------- phases
def test_add_phase_creates_top_level_subprocess(fresh_project, base_url):
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/phases",
        json={"phase_id": "Phase_0_PreCaptureSetup", "name": "Pre-Capture Setup",
              "owner_primary": "PM"},
        timeout=10,
    )
    assert r.ok, r.text
    body = r.json()
    assert body["phase_id"] == "Phase_0_PreCaptureSetup"
    tree = _tree(base_url, fresh_project.lineage_id)
    assert _has_node_with_id(tree, "Phase_0_PreCaptureSetup")


def test_add_phase_rejects_missing_fields(fresh_project, base_url):
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/phases",
        json={"name": "Missing id"},
        timeout=10,
    )
    assert r.status_code == 400


def test_add_phase_rejects_duplicate_id(fresh_project, base_url):
    # 'Stage_PrePlan' exists in the indoor template — collide with that.
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/phases",
        json={"phase_id": "Stage_PrePlan", "name": "Dup"},
        timeout=10,
    )
    assert r.status_code == 400
    assert "already exists" in r.json().get("error", "").lower()


# ---------------------------------------------------- HL
def test_add_hl_inside_phase(fresh_project, base_url):
    requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/phases",
        json={"phase_id": "Phase_3_CaptureUpload", "name": "Capture & Upload",
              "owner_primary": "Operator"},
        timeout=10,
    ).raise_for_status()
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/phase/Phase_3_CaptureUpload/hls",
        json={"name": "Site Capture", "owner_primary": "Operator"},
        timeout=10,
    )
    assert r.ok, r.text
    hl_id = r.json()["hl_id"]
    assert hl_id.startswith("HL_")
    tree = _tree(base_url, fresh_project.lineage_id)
    assert _has_node_with_id(tree, hl_id)


def test_add_hl_rejects_missing_parent(fresh_project, base_url):
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/phase/Phase_NotThere/hls",
        json={"name": "Nope"},
        timeout=10,
    )
    assert r.status_code == 400


# ---------------------------------------------------- gateway
def test_add_gateway_to_existing_hl(fresh_project, base_url):
    hl_id = fresh_project.hl_id()
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/hl/{hl_id}/gateways",
        json={"label": "Equipment Ready?", "is_hard_stop": False},
        timeout=10,
    )
    assert r.ok, r.text
    gw_id = r.json()["gateway_id"]
    assert gw_id.startswith("Gateway_")
    # gateway should be inside the HL's chain (visible in the tree's leaves
    # under that HL — gateways aren't in LEAF_TAGS but they appear as
    # children of the HL element when reading the XML)
    tree = _tree(base_url, fresh_project.lineage_id)
    # The tree only walks LEAF_TAGS for leaves; gateways are not surfaced
    # in `children`. Existence in the BPMN itself is verified by re-fetching
    # the version XML.
    versions = fresh_project.versions()
    latest_id = versions[-1]["id"]
    xml = requests.get(f"{base_url}/api/version/{latest_id}", timeout=10).json()["xml"]
    assert f'id="{gw_id}"' in xml
    assert 'name="Equipment Ready?"' in xml


def test_add_hard_stop_gateway_records_spiff_prop(fresh_project, base_url):
    hl_id = fresh_project.hl_id()
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/hl/{hl_id}/gateways",
        json={"label": "Registration 100%?", "is_hard_stop": True},
        timeout=10,
    )
    assert r.ok, r.text
    versions = fresh_project.versions()
    latest_id = versions[-1]["id"]
    xml = requests.get(f"{base_url}/api/version/{latest_id}", timeout=10).json()["xml"]
    # The hard-stop spiff property must be persisted on the gateway.
    assert 'name="is_hard_stop" value="true"' in xml


# ---------------------------------------------------- extended leaf
def test_add_leaf_with_capture_mode_persists(fresh_project, base_url):
    hl_id = fresh_project.hl_id()
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/hl/{hl_id}/leaves",
        json={
            "name": "Walking pass — Site A",
            "type": "userTask",
            "owner_primary": "Operator",
            "expected_action": "geocam",
            "capture_mode": "walking_small",
        },
        timeout=10,
    )
    assert r.ok, r.text
    leaf_id = r.json()["leaf_id"]
    # Verify via raw XML — tree builder doesn't yet surface capture_mode.
    versions = fresh_project.versions()
    latest_id = versions[-1]["id"]
    xml = requests.get(f"{base_url}/api/version/{latest_id}", timeout=10).json()["xml"]
    assert f'id="{leaf_id}"' in xml
    assert 'name="capture_mode" value="walking_small"' in xml
    assert 'name="expected_action" value="geocam"' in xml


def test_add_leaf_with_assignee_and_hardstop(fresh_project, base_url):
    hl_id = fresh_project.hl_id()
    r = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/hl/{hl_id}/leaves",
        json={
            "name": "Registration QAQC",
            "owner_primary": "Office",
            "expected_action": "app",
            "assignee": "Edgar",
            "cadence": "daily 5pm",
            "is_hard_stop": True,
        },
        timeout=10,
    )
    assert r.ok, r.text
    versions = fresh_project.versions()
    latest_id = versions[-1]["id"]
    xml = requests.get(f"{base_url}/api/version/{latest_id}", timeout=10).json()["xml"]
    assert 'name="assignee" value="Edgar"' in xml
    assert 'name="cadence" value="daily 5pm"' in xml
    assert 'name="is_hard_stop" value="true"' in xml


# ---------------------------------------------------- mixed-mode (5-stage + new phase)
def test_phase_added_to_5stage_project_does_not_break_tree(fresh_project, base_url):
    """Adding a Phase_* to a Stage_*-shape project should leave both visible
    in the tree builder (which is prefix-agnostic) and the existing 5 stages
    intact."""
    before = _tree(base_url, fresh_project.lineage_id)
    before_count = len(before["stages"])
    assert before_count == 5  # indoor template has 5 stages

    requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/phases",
        json={"phase_id": "Phase_0_PreCaptureSetup", "name": "Pre-Capture Setup"},
        timeout=10,
    ).raise_for_status()

    after = _tree(base_url, fresh_project.lineage_id)
    assert len(after["stages"]) == before_count + 1
    # Both prefixes should be present.
    ids = [s["id"] for s in after["stages"]]
    assert any(i.startswith("Stage_") for i in ids)
    assert any(i.startswith("Phase_") for i in ids)
