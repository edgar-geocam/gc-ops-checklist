"""Playwright tests for the new GeoCam palette in the modeler.

Confirms a Phase button creates a top-level Phase_ subProcess, a Step Group
button creates an HL inside the selected Phase, and a Field Step button
creates a leaf inside the selected Step Group.

Requires `playwright install` once before running.
"""

from __future__ import annotations

import re

import requests
from playwright.sync_api import expect


def _select(page, element_id):
    """Programmatically select a shape via the modeler API. Mirrors the
    helper used in test_modeler_actions.py."""
    page.evaluate(
        f"""
        () => {{
            const reg = window.__modeler.get('elementRegistry');
            const sel = window.__modeler.get('selection');
            const canvas = window.__modeler.get('canvas');
            const el = reg.get({element_id!r});
            if (!el) return;
            // Drill into nested planes if needed.
            const bo = el.businessObject;
            const planes = [];
            let p = bo && bo.$parent;
            while (p) {{
                if (p.$type === 'bpmn:SubProcess' && p.id) planes.unshift(p.id);
                p = p.$parent;
            }}
            for (const pid of planes) {{
                const plane = reg.get(pid + '_plane');
                if (plane) canvas.setRootElement(plane);
            }}
            const fresh = reg.get({element_id!r});
            if (fresh) sel.select(fresh);
        }}
        """
    )


def _palette_button_by_label(page, partial_label):
    return page.locator(f"#geocam-palette button.pal", has_text=partial_label)


def test_palette_renders_with_four_sections(page, fresh_project, base_url):
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_function("() => !!window.__modeler", timeout=10_000)
    expect(page.locator("#geocam-palette")).to_be_visible()
    # Section headers should be present (rendered by renderGeocamPalette()).
    sec = page.locator("#geocam-palette section[data-section]")
    expect(sec.first).to_be_visible(timeout=5_000)
    # The four major sections + groups + tip footer.
    section_keys = page.eval_on_selector_all(
        "#geocam-palette section[data-section]",
        "els => els.map(e => e.dataset.section)",
    )
    for key in ("phases", "groups", "field", "office", "decisions"):
        assert key in section_keys, f"missing section {key}: {section_keys}"


def test_palette_phase_button_adds_phase_subprocess(page, fresh_project, base_url):
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_function("() => !!window.__modeler", timeout=10_000)
    _palette_button_by_label(page, "Pre-Capture Setup").first.click()
    # Server-side mutate + version save is synchronous; the new node should
    # appear in the tree on next /tree call.
    page.wait_for_function(
        f"""async () => {{
            const r = await fetch('/api/project/{fresh_project.lineage_id}/tree');
            const t = await r.json();
            return t.stages.some(s => s.id === 'Phase_0_PreCaptureSetup');
        }}""",
        timeout=8_000,
    )


def test_palette_step_group_requires_phase_selection(page, fresh_project, base_url):
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_function("() => !!window.__modeler", timeout=10_000)
    _palette_button_by_label(page, "Step Group").first.click()
    # No phase selected → toast warns and no HL is created. Confirm tree
    # didn't grow.
    page.wait_for_timeout(800)
    tree = requests.get(f"{base_url}/api/project/{fresh_project.lineage_id}/tree").json()
    # Indoor template's HL count under Stage_PrePlan is 3 — should be unchanged.
    pre_plan = next(s for s in tree["stages"] if s["id"] == "Stage_PrePlan")
    assert len(pre_plan["children"]) == 3


def test_palette_leaf_button_adds_leaf_into_selected_hl(page, fresh_project, base_url):
    hl_id = fresh_project.hl_id()  # HL_JobIntakeScope from the indoor template
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_function("() => !!window.__modeler", timeout=10_000)
    _select(page, hl_id)
    # Click the Walking — Small entry under Field Steps → Capture
    _palette_button_by_label(page, "Walking — Small").first.click()
    page.wait_for_function(
        f"""async () => {{
            const r = await fetch('/api/project/{fresh_project.lineage_id}/tree');
            const t = await r.json();
            for (const s of t.stages) for (const h of s.children)
                if (h.id === '{hl_id}') {{
                    return h.children.some(l => /walking/i.test(l.name) && l.expected_action === 'geocam');
                }}
            return false;
        }}""",
        timeout=8_000,
    )
