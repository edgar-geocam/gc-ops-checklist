"""Validate the blue drill-in arrow on each Stage / HL: clicking it should
expand that subProcess inline (vertically) and open the inline checklist
panel scoped to that subProcess."""

from __future__ import annotations

import re

from playwright.sync_api import expect


def test_blue_arrow_expands_inline_and_focuses_checklist(page, fresh_project, base_url):
    """Click the blue arrow on a Stage/HL: (1) the subProcess id is added to
    state.expandedIds so its children are inlined vertically, and (2) the
    inline checklist panel opens deep-linked to that node."""
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_selector("#canvas", state="visible")
    page.wait_for_function(
        "() => document.querySelectorAll('.drilldown-arrow').length > 0",
        timeout=10_000,
    )
    arrows = page.query_selector_all(".drilldown-arrow")
    assert len(arrows) >= 1
    target_id = arrows[0].get_attribute("data-drill-target")
    arrows[0].click()

    # 1) inline expansion: state.expandedIds now contains the target id
    page.wait_for_function(
        "(id) => window.__state && window.__state.expandedIds && window.__state.expandedIds.has(id)",
        arg=target_id,
        timeout=5_000,
    )

    # 2) checklist panel deep-linked to target
    panel = page.locator("#checklist-panel")
    expect(panel).to_have_class(re.compile(r"\bopen\b"), timeout=3_000)
    iframe_src = page.locator("#checklist-frame").get_attribute("src")
    assert iframe_src and f"f={target_id}" in iframe_src
    assert "p=" in iframe_src


def test_drilldown_arrows_appear_on_subprocesses_only(page, fresh_project, base_url):
    """No arrows on tasks (leaves) — only on subProcesses (Stages and HLs)."""
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_selector("#canvas", state="visible")
    page.wait_for_function(
        "() => document.querySelectorAll('.drilldown-arrow').length > 0",
        timeout=10_000,
    )
    arrow_targets = [a.get_attribute("data-drill-target") for a in page.query_selector_all(".drilldown-arrow")]
    # All targets should resolve to subProcesses (Stage_* or HL_* in our naming convention).
    for tid in arrow_targets:
        assert tid and (tid.startswith("Stage_") or tid.startswith("HL_")), (
            f"unexpected drilldown target {tid!r} — should be Stage_/HL_ only"
        )


def test_blue_arrow_collapses_when_clicked_again(page, fresh_project, base_url):
    """Re-clicking the same arrow collapses the inline expansion and closes
    the checklist panel — bidirectional toggle."""
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_selector("#canvas", state="visible")
    page.wait_for_function(
        "() => document.querySelectorAll('.drilldown-arrow').length > 0",
        timeout=10_000,
    )
    arrow = page.query_selector_all(".drilldown-arrow")[0]
    target_id = arrow.get_attribute("data-drill-target")
    arrow.click()
    page.wait_for_function(
        "(id) => window.__state.expandedIds.has(id)",
        arg=target_id,
        timeout=5_000,
    )
    # bpmn-js re-renders after import — re-fetch the arrow handle.
    page.wait_for_function(
        f"() => document.querySelector('.drilldown-arrow[data-drill-target=\"{target_id}\"]')",
        timeout=5_000,
    )
    page.locator(f'.drilldown-arrow[data-drill-target="{target_id}"]').click()
    page.wait_for_function(
        "(id) => !window.__state.expandedIds.has(id)",
        arg=target_id,
        timeout=5_000,
    )
    expect(page.locator("#checklist-panel")).not_to_have_class(re.compile(r"\bopen\b"))


def test_checklist_panel_starts_closed_on_project_load(page, fresh_project, base_url):
    """Loading a project URL leaves the inline checklist panel closed; the
    user opens it by expanding a stage or clicking Show Checklist."""
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_selector("#canvas", state="visible")
    expect(page.locator("#checklist-panel")).not_to_have_class(re.compile(r"\bopen\b"), timeout=5_000)
