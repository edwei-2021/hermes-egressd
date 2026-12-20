"""B6: diagnostic transit and fail-open diagnostics, fail-closed egress.

This file runs only in the browser job. The JUnit gate rejects all-skipped
collection, and the final case uses the real governed Chromium loopback stack.
"""
import asyncio

import pytest

pytest.importorskip("websockets")
from egressd_sidecar.cdp import ManagedBrowser, _Target
from test_sidecar_browser import build_stack, open_page, settle_state, url


class Connection:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    async def send(self, method, params=None, session_id=None):
        self.calls.append(method)
        if method == self.fail:
            raise RuntimeError("injected diagnostic enable failure")
        return {}


def browser(conn, sink):
    mb = ManagedBrowser(conn, None, None, None, on_event=sink)
    mb._targets["s"] = _Target("s", "b", "t", "page")
    mb.bctx_to_context["b"] = "ctx"
    return mb


def test_b6_transport_status_drop_and_callback():
    received = []
    mb = browser(Connection(), received.append)
    mb._on_diagnostic("Log.entryAdded", {"entry": {"level": "error"}}, "s")
    assert received[0]["target_id"] == "t"
    assert received[0]["context_id"] == "ctx"
    assert mb.diagnostic_status()["incomplete"] is False
    mb._on_diagnostic("Log.entryAdded", {"entry": {"text": "x" * 9000}}, "s")
    assert len(received) == 1
    assert mb.diagnostic_status()["dispatch_dropped"] == 1
    mb._on_event = lambda _: (_ for _ in ()).throw(RuntimeError("sink failed"))
    mb._on_diagnostic("Runtime.consoleAPICalled", {}, "s")
    assert mb.diagnostic_status()["callback_failures"] == 1
    assert mb.diagnostic_status()["incomplete"] is True


def test_b6_enable_order_and_failure():
    async def run():
        c = Connection(fail="Log.enable")
        mb = ManagedBrowser(c, None, None, None, on_event=lambda _: None)
        await mb._on_attached({"sessionId": "s", "targetInfo":
                               {"targetId": "t", "browserContextId": "b",
                                "type": "page"}}, None)
        assert c.calls == ["Fetch.enable", "Network.enable", "Runtime.enable",
                           "Log.enable", "Page.enable",
                           "Runtime.runIfWaitingForDebugger"]
        assert mb.diagnostic_status()["enable_failures"] == 1
        assert mb.diagnostic_status()["incomplete"] is True
    asyncio.run(run())


def test_b6_no_sink_keeps_original_enable_order():
    async def run():
        c = Connection()
        mb = ManagedBrowser(c, None, None, None)
        await mb._on_attached({"sessionId": "s", "targetInfo":
                               {"targetId": "t", "browserContextId": "b",
                                "type": "page"}}, None)
        assert c.calls == ["Fetch.enable", "Network.enable",
                           "Runtime.runIfWaitingForDebugger"]
    asyncio.run(run())


def test_b6_all_six_methods_dispatch():
    received = []
    mb = browser(Connection(), received.append)
    methods = ("Runtime.exceptionThrown", "Runtime.consoleAPICalled",
               "Log.entryAdded", "Page.frameNavigated",
               "Page.domContentEventFired", "Page.loadEventFired")
    for method in methods:
        mb._on_diagnostic(method, {}, "s")
    assert [e["method"] for e in received] == list(methods)


def test_b6_real_chromium_loopback(tmp_path):
    async def run():
        events = []
        stack = await build_stack(tmp_path, on_event=events.append)
        try:
            tid = await open_page(stack, "diag")
            result = await stack["mb"].navigate(tid, url(stack, "/diag"))
            assert not result.get("errorText"), result
            await asyncio.sleep(0.5)
            await stack["mb"].close()
            selected = [e for e in events if e["context_id"] == "diag"]
            methods = {e["method"] for e in selected}
            assert {"Runtime.exceptionThrown", "Runtime.consoleAPICalled",
                    "Page.loadEventFired"} <= methods, methods
            assert stack["mb"].diagnostic_status()["incomplete"] is False
            state = await settle_state(stack)
            assert state["counters"]["acquired"] == state["counters"]["completed"]
            assert await stack["ledger"].snapshot() == {}
        finally:
            await stack["cleanup"]()
    asyncio.run(run())
