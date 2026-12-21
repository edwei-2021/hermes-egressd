"""F1 回歸測（探測 2026-12-21 發現）：launch() 必須透傳 page_unit。

放 unit job 而非 browser job：L0-2 發布閘（tools/check_browser_evidence.py）
規定 browser job 只准 E1–E10 十二支以內的證據測例，新測混入即紅。
本測驗證的是**引數傳遞鏈**（launch→构造器），不是 Chromium 行為，
所以用假 Popen＋假 CDP 連線即可，不需 browser extra。
"""
import asyncio

import pytest

from egressd_sidecar import cdp


class _FakeProc:
    def __init__(self, *a, **k):
        self.terminated = False

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0


class _FakeConn:
    def __init__(self):
        self.closed = asyncio.Event()
        self.handlers = {}

    def on(self, method, cb):
        self.handlers[method] = cb

    async def send(self, method, params=None):
        return {}

    async def close(self):
        self.closed.set()


@pytest.fixture
def fake_launch_env(tmp_path, monkeypatch):
    udd = tmp_path / "udd"
    udd.mkdir()
    (udd / "DevToolsActivePort").write_text("9222\n/devtools/browser/fake\n")
    monkeypatch.setattr(cdp, "_mkdtemp", lambda: str(udd))
    monkeypatch.setattr(cdp.subprocess, "Popen",
                        lambda *a, **k: _FakeProc())
    # /json/version 的 ws URL 探測也必須假（否則去打 127.0.0.1:9222 真埠）
    monkeypatch.setattr(cdp, "_browser_ws_url", lambda port: "ws://fake/browser")

    async def fake_connect(cls, url):
        return _FakeConn()
    monkeypatch.setattr(cdp.CDPConnection, "connect",
                        classmethod(fake_connect))


def test_launch_passes_page_unit(fake_launch_env):
    async def main():
        gate, registry = object(), object()
        mb_on = await cdp.ManagedBrowser.launch(
            gate, registry, 8080, executable="x", page_unit=True)
        try:
            assert mb_on.page_unit is True
        finally:
            await mb_on.close()
        mb_off = await cdp.ManagedBrowser.launch(
            gate, registry, 8080, executable="x")
        try:
            assert mb_off.page_unit is False
        finally:
            await mb_off.close()
    asyncio.run(main())
