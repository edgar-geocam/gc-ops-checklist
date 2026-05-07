"""Shared test fixtures.

Tests run against the existing dev server on :8082. To keep tests independent
each one mints its own fresh lineage by POSTing the indoor template to /api/save
(via the `fresh_project` fixture). This avoids the headache of starting/stopping
the server per test, and won't pollute production state because lineages are UUIDs.

If the server isn't running, tests are skipped with a clear message.
"""

from __future__ import annotations

import json
import socket
import time
from pathlib import Path

import pytest
import requests

BASE_URL = "http://localhost:8082"
APP_DIR = Path(__file__).resolve().parents[1]
TEMPLATES_DIR = APP_DIR / "templates"


def _server_alive(url: str = BASE_URL, timeout: float = 1.5) -> bool:
    try:
        host_port = url.replace("http://", "").split("/")[0]
        host, port = host_port.split(":")
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


@pytest.fixture(scope="session", autouse=True)
def require_server():
    if not _server_alive():
        pytest.skip(
            f"Test server not running at {BASE_URL}. "
            "Start it with: ~/Documents/.venv/bin/python ~/Documents/bpmn-app/server.py"
        )


@pytest.fixture
def base_url() -> str:
    return BASE_URL


def _read_template(name: str = "indoor-walking-capture.bpmn") -> str:
    path = TEMPLATES_DIR / name
    return path.read_text(encoding="utf-8")


def _rename_participant(xml: str, new_name: str) -> str:
    """Tiny helper: replace the participant's name attribute. Mirrors what the
    modeler does client-side before saving a templated project."""
    import re
    return re.sub(
        r'(<bpmn:participant\b[^>]*\bname=")[^"]*(")',
        lambda m: m.group(1) + new_name + m.group(2),
        xml,
        count=1,
    )


@pytest.fixture
def fresh_project(base_url):
    """Create a fresh test project from the indoor template, return its
    lineage_id and a small helper to fetch the latest tree.

    Yields a dict: {lineage_id, project_name, base_url, tree(), versions()}.
    """
    project_name = f"E2E test {int(time.time() * 1000)}"
    xml = _rename_participant(_read_template(), project_name)
    resp = requests.post(
        f"{base_url}/api/save",
        json={"xml": xml, "summary": f"Created '{project_name}' from template"},
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    lid = data["lineage_id"]

    class Project:
        lineage_id = lid
        name = project_name
        first_version_id = data["version_id"]

        def tree(self):
            r = requests.get(f"{base_url}/api/project/{lid}/tree", timeout=10)
            r.raise_for_status()
            return r.json()

        def versions(self):
            r = requests.get(f"{base_url}/api/versions/{lid}", timeout=10)
            r.raise_for_status()
            return r.json()

        def hl_id(self, stage_idx=0, hl_idx=0):
            return self.tree()["stages"][stage_idx]["children"][hl_idx]["id"]

        def leaf_id(self, stage_idx=0, hl_idx=0, leaf_idx=0):
            return self.tree()["stages"][stage_idx]["children"][hl_idx]["children"][leaf_idx]["id"]

    yield Project()


@pytest.fixture(scope="session")
def browser():
    """Single Chromium instance for the whole session — saves several seconds
    per test. Each test gets its own context+page via the `page` fixture."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        yield b
        b.close()


@pytest.fixture
def page(browser):
    """A fresh page per test. We don't share auth/state between tests so a
    new context is the safest default."""
    ctx = browser.new_context(viewport={"width": 1400, "height": 900})
    page = ctx.new_page()
    # Surface JS console errors as test failures — we want to know if anything
    # in the loaded page logged an error.
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("console", lambda msg: errors.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" else None)
    yield page
    ctx.close()
    # If the page logged any uncaught error, fail the test.
    real_errors = [
        e for e in errors
        if "favicon" not in e.lower()
        and "appspecific/com.chrome.devtools.json" not in e.lower()
    ]
    if real_errors:
        pytest.fail("Page logged errors:\n  " + "\n  ".join(real_errors))
