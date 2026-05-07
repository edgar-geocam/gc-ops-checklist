"""Validate the blue drill-in arrow on each Stage / HL: clicking it should
do BOTH (a) drill into the BPMN canvas root, and (b) open the inline checklist
panel scoped to that subProcess. Failure here = the user's reported regression."""

from __future__ import annotations

import re

from playwright.sync_api import expect


def test_blue_arrow_drills_in_and_focuses_checklist(page, fresh_project, base_url):
    """Click the blue arrow on a Stage/HL: (1) the canvas drills into that
    subProcess plane (breadcrumb grows), and (2) the inline checklist panel
    opens deep-linked to that node."""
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

    # 1) drill-in
    page.wait_for_function(
        "() => document.querySelectorAll('#breadcrumb .crumb').length >= 2",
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


def test_breadcrumb_returns_to_project(page, fresh_project, base_url):
    """After drilling, clicking the Project crumb returns to the top root."""
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_function(
        "() => document.querySelectorAll('.drilldown-arrow').length > 0",
        timeout=10_000,
    )
    page.query_selector_all(".drilldown-arrow")[0].click()
    page.wait_for_function(
        "() => document.querySelectorAll('#breadcrumb .crumb').length >= 2",
        timeout=5_000,
    )
    page.locator("#breadcrumb .crumb").first.click()
    page.wait_for_function(
        "() => document.querySelectorAll('#breadcrumb .crumb').length === 1",
        timeout=5_000,
    )


def test_checklist_panel_auto_opens_on_project_load(page, fresh_project, base_url):
    """Loading a project URL automatically opens the inline checklist panel."""
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_selector("#canvas", state="visible")
    expect(page.locator("#checklist-panel")).to_have_class(re.compile(r"\bopen\b"), timeout=5_000)
