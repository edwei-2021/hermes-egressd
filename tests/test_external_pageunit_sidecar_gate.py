"""Synthetic CDP two-gate probe, isolated from optional browser packages.

The child interpreter stubs the unused WebSocket import. It opens no socket
and does not add the browser extra to the unit-test environment.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.xfail(strict=False, reason=(
    "58a9608 _classify_paused checks bucket page mode but not self.page_unit; "
    "Page.frameNavigated from diagnostics can fill main_frame_id even when "
    "the sidecar gate is disabled"))
def test_sidecar_page_unit_false_must_never_emit_page_open():
    repo = Path(__file__).resolve().parents[1]
    script = r'''
import asyncio
import sys
import types
sys.modules["websockets"] = types.ModuleType("websockets")
from egressd_sidecar.cdp import ManagedBrowser, _CdpPaused

class Conn:
    async def send(self, method, params=None, session_id=None, **kw):
        return {}

class Gov:
    async def bucket_for(self, url):
        return "site"
    async def page_enabled(self, bucket):
        return True

class Gate:
    ledger = types.SimpleNamespace(gov=Gov())

async def main():
    browser = ManagedBrowser(Conn(), None, Gate(), None,
                             page_unit=False, on_event=lambda _: None)
    browser.bctx_to_context["bctx"] = "ctx"
    await browser._on_attached({"sessionId": "sid", "targetInfo": {
        "targetId": "tab", "type": "page", "browserContextId": "bctx"}}, None)
    # Diagnostics enabled Page and its real frameNavigated event may arrive.
    await browser._on_frame_navigated({"frame": {
        "id": "main", "url": "https://site.test/p"}}, "sid")
    event = {"requestId": "fetch-1", "frameId": "main",
             "resourceType": "Document",
             "request": {"url": "https://site.test/p", "method": "GET"}}
    req = _CdpPaused(browser, "sid", event)
    await browser._classify_paused(req, event, "sid")
    assert req.phase == "per_request", req.phase

asyncio.run(main())
'''
    env = dict(os.environ, PYTHONPATH=str(repo))
    result = subprocess.run([sys.executable, "-c", script], cwd=repo,
                            env=env, text=True, capture_output=True,
                            timeout=5, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
