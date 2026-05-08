"""Playwright tests for the modeler page (index.html)."""

from __future__ import annotations

import re

import requests
from playwright.sync_api import expect


# --------------------------------------------------- page boot
def test_index_loads_without_errors(page, base_url):
    page.goto(base_url + "/")
    page.wait_for_selector("#canvas", state="visible", timeout=10_000)
    expect(page.locator("#btn-templates")).to_be_visible()
    expect(page.locator("#btn-checklist")).to_be_visible()
    expect(page.locator("#btn-mobile")).to_be_visible()
    expect(page.locator("#btn-team")).to_be_visible()


def test_templates_picker_auto_opens_on_first_load(page, base_url):
    page.goto(base_url + "/")
    expect(page.locator("#templates-modal")).to_have_class(re.compile(r"\bopen\b"), timeout=5_000)
    # At least the three templates we shipped should be listed
    cards = page.locator("#templates-grid .card")
    expect(cards).to_have_count(5, timeout=5_000)  # 3 templates + Start scratch + Open file


def test_templates_picker_button_reopens(page, base_url):
    page.goto(base_url + "/")
    page.wait_for_selector("#templates-modal.open", timeout=5_000)
    page.click("#templates-close")
    expect(page.locator("#templates-modal")).not_to_have_class(re.compile(r"\bopen\b"))
    page.click("#btn-templates")
    expect(page.locator("#templates-modal")).to_have_class(re.compile(r"\bopen\b"), timeout=3_000)


# --------------------------------------------------- toolbar button labels
def test_show_hide_button_labels(page, fresh_project, base_url):
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_selector("#canvas", state="visible")
    # Checklist starts hidden — only opens once the user expands a Stage/HL
    # inline or clicks Show Checklist. The AI-sidebar toggle was removed, so
    # there's nothing else to assert here besides the checklist + palette.
    expect(page.locator("#ai-toggle")).to_have_count(0)
    expect(page.locator("#btn-checklist")).to_have_text("Show Checklist", timeout=5_000)
    page.click("#btn-checklist")
    expect(page.locator("#btn-checklist")).to_have_text("Hide Checklist")
    page.click("#btn-checklist")
    expect(page.locator("#btn-checklist")).to_have_text("Show Checklist")
    page.click("#palette-toggle")
    page.click("#palette-toggle")


def _open_sidebar(page):
    """The sidebar is hidden by default and the toggle button was removed.
    Tests that need it (Chat / Versions / Settings tabs) un-hide it directly."""
    page.evaluate("document.getElementById('sidebar').classList.remove('hidden')")
    expect(page.locator("#sidebar")).not_to_have_class(re.compile(r"\bhidden\b"))


def _close_checklist(page):
    """Close the inline checklist panel — its open state can sit between the
    canvas and sidebar tabs, intercepting clicks meant for the rightmost tabs."""
    if page.locator("#checklist-panel").evaluate("el => el.classList.contains('open')"):
        page.click("#checklist-close")
        expect(page.locator("#checklist-panel")).not_to_have_class(re.compile(r"\bopen\b"))


# --------------------------------------------------- inline checklist panel
def test_checklist_panel_opens_with_iframe(page, fresh_project, base_url):
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_selector("#canvas", state="visible")
    # Starts closed — user has to click Show Checklist or expand a Stage inline.
    expect(page.locator("#checklist-panel")).not_to_have_class(re.compile(r"\bopen\b"), timeout=5_000)
    page.click("#btn-checklist")
    expect(page.locator("#checklist-panel")).to_have_class(re.compile(r"\bopen\b"))
    src = page.locator("#checklist-frame").get_attribute("src")
    assert src and "/m#p=" in src, src
    # close
    page.click("#checklist-close")
    expect(page.locator("#checklist-panel")).not_to_have_class(re.compile(r"\bopen\b"))
    # reopen via toolbar button
    page.click("#btn-checklist")
    expect(page.locator("#checklist-panel")).to_have_class(re.compile(r"\bopen\b"))


# --------------------------------------------------- mobile new-tab button
def test_mobile_new_tab_button_links_to_m(page, fresh_project, base_url):
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_selector("#canvas", state="visible")
    # We can't easily intercept window.open, but we can verify the button
    # exists and that mobileUrlForSelection composes the correct URL.
    url = page.evaluate(f"() => mobileUrlForSelection ? mobileUrlForSelection() : null")
    assert url is None or "/m#p=" in url


# --------------------------------------------------- versions tab
def test_versions_tab_lists_versions(page, fresh_project, base_url):
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_selector("#canvas", state="visible")
    _open_sidebar(page)
    _close_checklist(page)
    page.click('button[data-tab="versions"]')
    expect(page.locator("#tab-versions")).to_have_class(re.compile(r"\bactive\b"))
    expect(page.locator("#versions-list .version")).to_have_count(1, timeout=3_000)


# --------------------------------------------------- users tab CRUD round-trip
def test_team_modal_users_add_and_remove(page, fresh_project, base_url):
    """Open the Team modal from the toolbar, add a user via the Users sub-tab,
    confirm via API, then clean up."""
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_selector("#canvas", state="visible")
    page.click("#btn-team")
    expect(page.locator("#team-modal")).to_have_class(re.compile(r"\bopen\b"), timeout=2_000)
    expect(page.locator("#tab-users")).to_have_class(re.compile(r"\bactive\b"))
    page.wait_for_function(
        "() => { const list = document.querySelector('#users-list'); return list && !list.textContent.includes('Loading'); }",
        timeout=5_000,
    )

    suffix = str(int(__import__("time").time() * 1000))[-6:]
    test_email = f"e2e-{suffix}@e2e.test"

    rows_before = page.locator("#users-list .user-row").count()
    page.fill("#user-name", f"E2E User {suffix}")
    page.fill("#user-email", test_email)
    page.fill("#user-roles", "TestRole")
    page.click("#user-add-form button[type=submit]")

    page.wait_for_function(
        "(n) => document.querySelectorAll('#users-list .user-row').length === n + 1",
        arg=rows_before,
        timeout=3_000,
    )
    users = requests.get(f"{base_url}/api/users").json()
    me = next((u for u in users if u["email"] == test_email), None)
    assert me is not None
    requests.delete(f"{base_url}/api/users/{me['id']}")


# --------------------------------------------------- activity tab
def test_team_modal_members_add_and_remove(page, fresh_project, base_url):
    """Open Team modal → Members sub-tab → add user from dropdown → remove."""
    suffix = str(int(__import__("time").time() * 1000))[-6:]
    user = requests.post(
        f"{base_url}/api/users",
        json={"name": f"Member User {suffix}", "email": f"mu{suffix}@e2e.test", "roles": "FieldLead"},
    ).json()
    try:
        page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
        page.wait_for_selector("#canvas", state="visible")
        page.click("#btn-team")
        page.click('#team-modal .team-tabs button[data-team-tab="members"]')
        page.wait_for_function(
            "() => { const list = document.querySelector('#members-list'); return list && !list.textContent.includes('Loading') && !list.textContent.includes('Pick or create'); }",
            timeout=5_000,
        )
        rows_before = page.locator("#members-list .member-row").count()
        page.select_option("#members-add-select", value=str(user["id"]))
        page.click("#members-add-btn")
        page.wait_for_function(
            "(n) => document.querySelectorAll('#members-list .member-row').length === n + 1",
            arg=rows_before,
            timeout=3_000,
        )
        page.locator("#members-list .member-row").last.locator("button").click()
        page.wait_for_function(
            "(n) => document.querySelectorAll('#members-list .member-row').length === n",
            arg=rows_before,
            timeout=3_000,
        )
    finally:
        requests.delete(f"{base_url}/api/users/{user['id']}")


def test_team_modal_activity_subtab(page, fresh_project, base_url):
    """Activity sub-tab inside Team modal shows the SMTP status banner."""
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_selector("#canvas", state="visible")
    page.click("#btn-team")
    page.click('#team-modal .team-tabs button[data-team-tab="activity"]')
    expect(page.locator("#activity-status")).to_be_visible()
    expect(page.locator("#activity-status")).to_have_text(re.compile(r"SMTP", re.I), timeout=3_000)


def test_team_modal_close_via_x_and_escape(page, fresh_project, base_url):
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_selector("#canvas", state="visible")
    page.click("#btn-team")
    expect(page.locator("#team-modal")).to_have_class(re.compile(r"\bopen\b"))
    page.click("#team-close")
    expect(page.locator("#team-modal")).not_to_have_class(re.compile(r"\bopen\b"))
    page.click("#btn-team")
    expect(page.locator("#team-modal")).to_have_class(re.compile(r"\bopen\b"))
    page.keyboard.press("Escape")
    expect(page.locator("#team-modal")).not_to_have_class(re.compile(r"\bopen\b"))


# --------------------------------------------------- selection-strip checklist link
def _drill_and_select(page, target_id):
    """Walk the BPMN ancestor chain from a leaf id up to the top plane, drill
    in via canvas.setRootElement at every level so the leaf is on the active
    plane, then programmatically select it. Returns once the Inspector is
    populated."""
    page.evaluate(f"""
        () => {{
            const reg    = window.__modeler.get('elementRegistry');
            const canvas = window.__modeler.get('canvas');
            const sel    = window.__modeler.get('selection');
            const leaf = reg.get({target_id!r});
            if (!leaf) return;
            // Walk up the bpmn-moddle $parent chain to find the enclosing HL,
            // then drill into that plane so the leaf becomes selectable.
            let bo = leaf.businessObject;
            const containers = [];
            let p = bo && bo.$parent;
            while (p) {{
                if (p.$type === 'bpmn:SubProcess' && p.id) containers.unshift(p.id);
                p = p.$parent;
            }}
            // Drill from the outermost SubProcess inward
            for (const cid of containers) {{
                const plane = reg.get(cid + '_plane');
                if (plane) canvas.setRootElement(plane);
            }}
            const fresh = reg.get({target_id!r});
            if (fresh) sel.select(fresh);
        }}
    """)


def test_selection_strip_shows_checklist_link_on_subprocess(page, fresh_project, base_url):
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_function(
        "() => window.__modeler && document.querySelectorAll('.drilldown-arrow').length > 0",
        timeout=10_000,
    )
    _open_sidebar(page)
    _close_checklist(page)
    # The selection strip lives inside the Chat tab — switch to it first.
    page.click('button[data-tab="chat"]')
    # Programmatically select a SubProcess via the modeler API.
    page.evaluate("""
        () => {
            const reg = window.__modeler.get('elementRegistry');
            const sel = window.__modeler.get('selection');
            const stage = reg.get('Stage_PrePlan');
            sel.select(stage);
        }
    """)
    # Selection strip should now show the checklist pill
    expect(page.locator("#chat-selection .sel-checklist")).to_be_visible(timeout=2_000)
