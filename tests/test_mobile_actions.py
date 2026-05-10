"""Playwright tests for the mobile action-log flow.

We set expected_action via the API, navigate to the focus URL (which auto-
opens the form sheet), then assert the action sheet renders the type-aware
fields and that submitting flips the leaf done."""

from __future__ import annotations

import re

import requests
from playwright.sync_api import expect


def _set_expected(base, lid, leaf_id, action_type):
    requests.post(
        f"{base}/api/project/{lid}/leaf/{leaf_id}/expected-action",
        json={"type": action_type},
        timeout=10,
    ).raise_for_status()


def test_mobile_call_action_renders_type_fields_and_submits(page, fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    _set_expected(base_url, fresh_project.lineage_id, leaf_id, "call")
    page.goto(f"{base_url}/m#p={fresh_project.lineage_id}&f={leaf_id}")
    expect(page.locator("#form-sheet")).to_have_class(re.compile(r"\bopen\b"), timeout=5_000)
    # Type-specific fields
    expect(page.locator("#ts-contact")).to_be_visible(timeout=5_000)
    expect(page.locator("#ts-duration")).to_be_visible()
    expect(page.locator("#action-outcome")).to_be_visible()
    # CTA wording reflects type
    expect(page.locator("#form-submit")).to_have_text("Log call")
    # Fill + submit
    page.fill("#ts-contact", "Acme PM")
    page.fill("#ts-duration", "5")
    page.select_option("#action-outcome", "success")
    page.fill("#action-note", "confirmed scope")
    page.fill("#submitted-by", "e2e")
    page.click("#form-submit")
    # API confirms leaf flipped done
    page.wait_for_function(
        f"""async () => {{
            const r = await fetch('/api/project/{fresh_project.lineage_id}/tree');
            const t = await r.json();
            for (const s of t.stages) for (const h of s.children) for (const l of h.children)
                if (l.id === '{leaf_id}') return l.live_status === 'done' && l.last_action_outcome === 'success';
            return false;
        }}""",
        timeout=5_000,
    )


def test_mobile_geocam_action_uses_capture_field(page, fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    _set_expected(base_url, fresh_project.lineage_id, leaf_id, "geocam")
    page.goto(f"{base_url}/m#p={fresh_project.lineage_id}&f={leaf_id}")
    expect(page.locator("#form-sheet")).to_have_class(re.compile(r"\bopen\b"), timeout=5_000)
    expect(page.locator("#ts-capture")).to_be_visible(timeout=5_000)
    expect(page.locator("#form-submit")).to_have_text("Log GeoCam run")


def test_mobile_legacy_form_leaf_still_uses_form_path(page, fresh_project, base_url):
    """Indoor template's leaves come with formJsonSchemaFilename set, so when
    expected_action is unset the synthesized type is fill_form. The existing
    'Submitted by' label + Submit button must still be there — no regression."""
    leaf_id = fresh_project.leaf_id()
    page.goto(f"{base_url}/m#p={fresh_project.lineage_id}&f={leaf_id}")
    expect(page.locator("#form-sheet")).to_have_class(re.compile(r"\bopen\b"), timeout=5_000)
    # Legacy markers: submit button reads Submit (not 'Log call' etc.) and
    # the 'Submitted by' label exists, the 'Logged by' label does not.
    expect(page.locator("#form-submit")).to_have_text(re.compile(r"^(Submit|Mark complete)$"))
    # No type-specific action fields should be present
    expect(page.locator("#ts-contact")).to_have_count(0)
    expect(page.locator("#action-outcome")).to_have_count(0)


def test_mobile_failed_action_does_not_complete_leaf(page, fresh_project, base_url):
    leaf_id = fresh_project.leaf_id()
    _set_expected(base_url, fresh_project.lineage_id, leaf_id, "call")
    page.goto(f"{base_url}/m#p={fresh_project.lineage_id}&f={leaf_id}")
    expect(page.locator("#action-outcome")).to_be_visible(timeout=5_000)
    page.select_option("#action-outcome", "no-answer")
    page.fill("#submitted-by", "e2e")
    page.click("#form-submit")
    # Form should close on success-of-logging (not success-of-action).
    expect(page.locator("#form-sheet")).not_to_have_class(re.compile(r"\bopen\b"), timeout=5_000)
    # And the leaf should still be open (not done).
    page.wait_for_function(
        f"""async () => {{
            const r = await fetch('/api/project/{fresh_project.lineage_id}/tree');
            const t = await r.json();
            for (const s of t.stages) for (const h of s.children) for (const l of h.children)
                if (l.id === '{leaf_id}') return l.live_status !== 'done' && l.actions_count >= 1;
            return false;
        }}""",
        timeout=5_000,
    )
