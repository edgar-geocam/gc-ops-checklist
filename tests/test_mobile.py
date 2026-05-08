"""Playwright tests for the mobile/iframe page (mobile.html)."""

from __future__ import annotations

import re

import requests
from playwright.sync_api import expect


def _open_stage_and_hl(page, stage_id, hl_id):
    """Stages and HLs default to collapsed in mobile.html. Tests that need to
    interact with leaves inside them must open both ancestors first."""
    page.evaluate(
        """
        ([sid, hid]) => {
            const s = document.querySelector(`[data-stage-id="${CSS.escape(sid)}"]`);
            if (s) s.classList.add('open');
            const h = document.querySelector(`[data-hl-id="${CSS.escape(hid)}"]`);
            if (h) h.classList.add('open');
        }
        """,
        [stage_id, hl_id],
    )


def test_mobile_home_lists_projects(page, fresh_project, base_url):
    page.goto(base_url + "/m")
    expect(page.locator("#view")).to_be_visible()
    # At least the project we just created should appear as a card
    expect(page.locator("#view .card")).to_have_count_at_least_(1) if False else None
    cards = page.locator("#view .card")
    page.wait_for_function(
        "() => document.querySelectorAll('#view .card').length >= 1",
        timeout=5_000,
    )


def test_mobile_project_renders_tree(page, fresh_project, base_url):
    page.goto(f"{base_url}/m#p={fresh_project.lineage_id}")
    page.wait_for_function(
        "() => document.querySelectorAll('.stage').length >= 5",
        timeout=5_000,
    )
    stages = page.locator(".stage")
    expect(stages).to_have_count(5)
    # Title shows the project name
    expect(page.locator("#title")).to_have_text(fresh_project.name)


def test_mobile_focus_param_flashes_target(page, fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    # Use ?f= but NOT ?t= — applyFocus opens the form for leaf focus by default,
    # so to just verify the flash we focus a non-leaf (HL).
    hl_id = fresh_project.hl_id()
    page.goto(f"{base_url}/m#p={fresh_project.lineage_id}&f={hl_id}")
    page.wait_for_selector(f'[data-hl-id="{hl_id}"].focus-flash', timeout=5_000)


def test_mobile_focus_leaf_opens_form(page, fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    page.goto(f"{base_url}/m#p={fresh_project.lineage_id}&f={leaf_id}")
    expect(page.locator("#form-sheet")).to_have_class(re.compile(r"\bopen\b"), timeout=5_000)


def test_mobile_submit_marks_done(page, fresh_project, base_url):
    tree = fresh_project.tree()
    stage_id = tree["stages"][0]["id"]
    hl_id = fresh_project.hl_id()
    leaf_id = fresh_project.leaf_id()
    page.goto(f"{base_url}/m#p={fresh_project.lineage_id}")
    page.wait_for_selector(f'[data-stage-id="{stage_id}"]', timeout=5_000)
    _open_stage_and_hl(page, stage_id, hl_id)
    page.wait_for_selector(f'[data-leaf-id="{leaf_id}"]', state="visible", timeout=5_000)
    page.click(f'[data-leaf-id="{leaf_id}"]')
    expect(page.locator("#form-sheet")).to_have_class(re.compile(r"\bopen\b"), timeout=3_000)
    page.fill("#submitted-by", "tester")
    page.click("#form-submit")
    # API confirms status flipped
    page.wait_for_function(
        f"""async () => {{
            const r = await fetch('/api/project/{fresh_project.lineage_id}/tree');
            const t = await r.json();
            for (const s of t.stages) for (const h of s.children) for (const l of h.children)
                if (l.id === '{leaf_id}') return l.status === 'done';
            return false;
        }}""",
        timeout=5_000,
    )


def test_mobile_edit_mode_add_step(page, fresh_project, base_url):
    tree = fresh_project.tree()
    stage_id = tree["stages"][0]["id"]
    hl_id = fresh_project.hl_id()
    page.goto(f"{base_url}/m#p={fresh_project.lineage_id}")
    page.wait_for_selector(f'[data-stage-id="{stage_id}"]', timeout=5_000)
    _open_stage_and_hl(page, stage_id, hl_id)
    page.wait_for_selector(f'[data-hl-id="{hl_id}"]', state="visible", timeout=5_000)
    # Click the HL's Edit button
    hl_locator = page.locator(f'[data-hl-id="{hl_id}"]')
    hl_locator.locator(".hl-edit").click()
    expect(hl_locator).to_have_class(re.compile(r"\bediting\b"))
    # Type a step name, hit + Add
    add_input = hl_locator.locator(".add-leaf-row input")
    add_input.fill("E2E new step")
    hl_locator.locator(".add-leaf-row button").click()
    # The new leaf shows up at the end of the HL
    page.wait_for_function(
        f"""() => {{
            const hl = document.querySelector('[data-hl-id="{hl_id}"]');
            if (!hl) return false;
            const names = [...hl.querySelectorAll('.leaf-name')].map(n => n.textContent);
            return names.some(n => n.includes('E2E new step'));
        }}""",
        timeout=5_000,
    )


def test_mobile_edit_mode_remove_step(page, fresh_project, base_url):
    """Add then remove via the API (server-side already verified) but
    drive the remove via the UI."""
    tree = fresh_project.tree()
    stage_id = tree["stages"][0]["id"]
    hl_id = fresh_project.hl_id()
    # Add a leaf via API so we have a known one to remove
    new_leaf = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/hl/{hl_id}/leaves",
        json={"name": "E2E remove me"},
    ).json()
    leaf_id = new_leaf["leaf_id"]
    page.goto(f"{base_url}/m#p={fresh_project.lineage_id}")
    page.wait_for_selector(f'[data-stage-id="{stage_id}"]', timeout=5_000)
    _open_stage_and_hl(page, stage_id, hl_id)
    page.wait_for_selector(f'[data-leaf-id="{leaf_id}"]', state="visible", timeout=5_000)
    hl_locator = page.locator(f'[data-hl-id="{hl_id}"]')
    hl_locator.locator(".hl-edit").click()
    leaf_locator = page.locator(f'[data-leaf-id="{leaf_id}"]')
    leaf_locator.locator(".btn-remove").click()
    # Confirm dialog is now an in-app modal — click the OK button.
    page.wait_for_selector("#ui-dialog.open", timeout=2_000)
    page.click("#ui-dialog-ok")
    # Leaf disappears
    page.wait_for_selector(f'[data-leaf-id="{leaf_id}"]', state="detached", timeout=5_000)


def test_mobile_edit_mode_inline_rename(page, fresh_project, base_url):
    """Add a leaf via API, then rename via the inline input in edit mode."""
    tree = fresh_project.tree()
    stage_id = tree["stages"][0]["id"]
    hl_id = fresh_project.hl_id()
    new_leaf = requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/hl/{hl_id}/leaves",
        json={"name": "E2E original"},
    ).json()
    leaf_id = new_leaf["leaf_id"]
    page.goto(f"{base_url}/m#p={fresh_project.lineage_id}")
    page.wait_for_selector(f'[data-stage-id="{stage_id}"]', timeout=5_000)
    _open_stage_and_hl(page, stage_id, hl_id)
    page.wait_for_selector(f'[data-leaf-id="{leaf_id}"]', state="visible", timeout=5_000)
    page.locator(f'[data-hl-id="{hl_id}"]').locator(".hl-edit").click()
    # Tap the leaf name to swap to input
    page.locator(f'[data-leaf-id="{leaf_id}"]').locator(".leaf-name").click()
    inp = page.locator(f'[data-leaf-id="{leaf_id}"]').locator(".leaf-name-edit")
    inp.fill("E2E renamed by UI")
    inp.press("Enter")
    # Tree now has the new name
    page.wait_for_function(
        f"""async () => {{
            const r = await fetch('/api/project/{fresh_project.lineage_id}/tree');
            const t = await r.json();
            for (const s of t.stages) for (const h of s.children) for (const l of h.children)
                if (l.id === '{leaf_id}') return l.name === 'E2E renamed by UI';
            return false;
        }}""",
        timeout=5_000,
    )


def test_mobile_notes_autosaves_on_blur(page, fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    page.goto(f"{base_url}/m#p={fresh_project.lineage_id}&f={leaf_id}")
    expect(page.locator("#form-sheet")).to_have_class(re.compile(r"\bopen\b"), timeout=5_000)
    notes_box = page.locator(".form-notes textarea")
    expect(notes_box).to_be_visible()
    notes_box.fill("E2E notes content")
    notes_box.blur()
    # API reflects the saved notes
    page.wait_for_function(
        f"""async () => {{
            const r = await fetch('/api/project/{fresh_project.lineage_id}/task/{leaf_id}/form');
            const d = await r.json();
            return (d.notes || '').includes('E2E notes content');
        }}""",
        timeout=5_000,
    )


def test_mobile_my_tasks_filter(page, fresh_project, base_url):
    """Pick a user from the profile picker, toggle 'My tasks', and verify only
    tasks whose owner_primary matches one of the user's roles remain."""
    # Seed a user with the Operator role; the indoor template's Stage_PrePlan
    # has at least one HL with Operator-owned leaves.
    suffix = str(int(__import__("time").time() * 1000))[-6:]
    user = requests.post(
        f"{base_url}/api/users",
        json={"name": f"E2E Tester {suffix}", "email": f"t{suffix}@e2e.test", "roles": "Operator"},
    ).json()
    try:
        page.goto(f"{base_url}/m#p={fresh_project.lineage_id}")
        page.wait_for_function(
            "() => document.querySelectorAll('.stage').length > 0",
            timeout=5_000,
        )
        unfiltered_leaves = page.locator(".leaf").count()

        # Open profile picker, click our user
        page.click("#profile-btn")
        page.click(f"#profile-list .row >> nth=0")  # we'll find ours by the first matching name; fallback below
        page.evaluate(f"""
            () => {{
                const rows = [...document.querySelectorAll('#profile-list .row')];
                const me = rows.find(r => r.querySelector('.em').textContent === 't{suffix}@e2e.test');
                if (me) me.click();
            }}
        """)
        # Filter button now visible
        page.wait_for_selector("#filter-toggle:not([style*='display: none'])", timeout=3_000)
        page.click("#filter-toggle")
        page.wait_for_function(
            "() => document.getElementById('filter-toggle').textContent === 'All tasks'",
            timeout=3_000,
        )
        filtered_leaves = page.locator(".leaf").count()
        # Filter should have reduced the count
        assert filtered_leaves < unfiltered_leaves, (
            f"filter did not reduce visible leaves ({unfiltered_leaves} → {filtered_leaves})"
        )
        # Every visible leaf should be assigned to Operator (primary or secondary)
        owners = page.evaluate("""
            () => [...document.querySelectorAll('.leaf')].map(el => el.dataset.leafId)
        """)
        tree = requests.get(f"{base_url}/api/project/{fresh_project.lineage_id}/tree").json()
        for s in tree["stages"]:
            for h in s["children"]:
                for l in h["children"]:
                    if l["id"] in owners:
                        assert (l["owner_primary"].lower() == "operator"
                                or l.get("owner_secondary","").lower() == "operator")
    finally:
        requests.delete(f"{base_url}/api/users/{user['id']}")


def test_mobile_app_link_button_opens_url(page, fresh_project, base_url):
    """When app_link is set, the form sheet shows an Open ↗ link with the right href."""
    leaf_id = fresh_project.leaf_id()
    test_url = "https://e2e-test.example.com/x/y"
    requests.post(
        f"{base_url}/api/project/{fresh_project.lineage_id}/leaf/{leaf_id}/app-link",
        json={"url": test_url},
    )
    page.goto(f"{base_url}/m#p={fresh_project.lineage_id}&f={leaf_id}")
    open_link = page.locator(".form-app-link a")
    expect(open_link).to_be_visible(timeout=3_000)
    expect(open_link).to_have_attribute("href", test_url)
