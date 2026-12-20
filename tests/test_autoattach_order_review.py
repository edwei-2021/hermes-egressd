"""The first auto-attached target must not be lost before listener setup.

No Chromium, network connection, or daemon is required. The fake CDP replies
with Target.attachedToTarget *during* Target.setAutoAttach, which is a legal
event ordering. The frozen implementation registers its handler too late.
"""
import asyncio
from pathlib import Path

import pytest

# cdp.py 需要 websockets——repo 慣例：缺件自動 skip（unit job）；
# 真正執行閘在 CI browser job 的 B5 步驟（同 test_close_race 模式）。
pytest.importorskip("websockets", reason="browser extra not installed")

from egressd_sidecar import cdp  # noqa: E402


class FakeConnection:
    def __init__(self):
        self.handlers = {}
        self.commands = []

    def on(self, method, handler):
        self.handlers.setdefault(method, []).append(handler)

    async def send(self, method, params=None, session_id=None, timeout=20.0):
        self.commands.append(method)
        if method == "Target.setAutoAttach":
            event = {"sessionId": "first-session", "targetInfo": {
                "targetId": "first-target", "type": "page"}}
            for handler in self.handlers.get("Target.attachedToTarget", []):
                await handler(event, None)
        return {}

    async def close(self):
        pass


class FakeProcess:
    def __init__(self):
        self.running = True

    def poll(self):
        return None if self.running else 0

    def terminate(self):
        self.running = False

    def wait(self, timeout):
        return 0


class FakeLedger:
    async def quiesce(self):
        pass

    async def open_granted_keys(self):
        return []


def test_first_autoattach_event_is_observed(monkeypatch, tmp_path):
    async def scenario():
        (Path(tmp_path) / "DevToolsActivePort").write_text("1234\n")
        conn = FakeConnection()
        monkeypatch.setattr(cdp, "_mkdtemp", lambda: str(tmp_path))
        monkeypatch.setattr(cdp, "_browser_ws_url", lambda port: "ws://fixture")
        monkeypatch.setattr(cdp.subprocess, "Popen", lambda *a, **kw: FakeProcess())
        async def connect(cls, url):
            return conn
        monkeypatch.setattr(cdp.CDPConnection, "connect", classmethod(connect))
        monkeypatch.delenv("EGRESSD_CDP_TRACE", raising=False)
        gate = type("Gate", (), {"ledger": FakeLedger()})()
        browser = await cdp.ManagedBrowser.launch(
            gate, object(), 12345, executable="chromium")
        try:
            assert browser._targets["first-session"].target_id == "first-target"
            assert conn.commands.index("Fetch.enable") > conn.commands.index(
                "Target.setAutoAttach")
            assert conn.commands.index("Runtime.runIfWaitingForDebugger") > \
                   conn.commands.index("Fetch.enable")
        finally:
            await browser.close()

    asyncio.run(scenario())
