"""Playwright test for the modeler Inspector Expected-action select."""

from __future__ import annotations

import re

import requests
from playwright.sync_api import expect


def _select_leaf(page, leaf_id):
    """Drill into the leaf's enclosing SubProcess plane(s), then select the
    leaf via the modeler API. Mirrors the helper in test_modeler.py but is
    inlined here to keep this file self-contained."""
    page.evaluate(
        f"""
        () => {{
            const reg    = window.__modeler.get('elementRegistry');
            const canvas = window.__modeler.get('canvas');
            const sel    = window.__modeler.get('selection');
            const leaf = reg.get({leaf_id!r});
            if (!leaf) return;
            const containers = [];
            let p = leaf.businessObject && leaf.businessObject.$parent;
            while (p) {{
                if (p.$type === 'bpmn:SubProcess' && p.id) containers.unshift(p.id);
                p = p.$parent;
            }}
            for (const cid of containers) {{
                const plane = reg.get(cid + '_plane');
                if (plane) canvas.setRootElement(plane);
            }}
            const fresh = reg.get({leaf_id!r});
            if (fresh) sel.select(fresh);
        }}
        """
    )


def test_inspector_expected_action_persists(page, fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    page.goto(f"{base_url}/?version={fresh_project.first_version_id}")
    page.wait_for_function("() => !!window.__modeler", timeout=10_000)
    # Open the sidebar to access the Inspector tab
    page.evaluate("document.getElementById('sidebar').classList.remove('hidden')")
    page.click('button[data-tab="inspector"]')
    _select_leaf(page, leaf_id)
    expect(page.locator("#insp-expected-action")).to_be_visible(timeout=5_000)
    # Default: empty (synthesized at runtime — not written to XML)
    expect(page.locator("#insp-expected-action")).to_have_value("")
    # Pick 'call' — the change handler POSTs synchronously
    page.select_option("#insp-expected-action", "call")
    # Wait for server-side save by polling the API directly (fast; avoids the
    # 5 s version poll cadence in the modeler).
    page.wait_for_function(
        f"""async () => {{
            const r = await fetch('/api/project/{fresh_project.lineage_id}/tree');
            const t = await r.json();
            for (const s of t.stages) for (const h of s.children) for (const l of h.children)
                if (l.id === '{leaf_id}') return l.expected_action === 'call';
            return false;
        }}""",
        timeout=8_000,
    )
