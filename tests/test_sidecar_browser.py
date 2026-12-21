"""P5-A2 真瀏覽器驗收（SPEC §13 的 E1–E8，全部跑真實 Chromium＋真 daemon）。

本檔案是 sidecar 瀏覽器路徑的交付物本身：沒有真瀏覽器證據，准入覆蓋的
宣稱就不成立。CI 分離：缺 websockets∕playwright∕chromium 時整體 skip
（CI 3.11∕3.13 未釘版前不混跑），marker=`browser`。

只打 `127.0.0.1` 本地 fixture——不對任何外部站點發請求。
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

websockets = pytest.importorskip("websockets")
pytest.importorskip("playwright")

from conftest import DaemonCtl, base_policy  # noqa: E402

from egressd_sidecar.cdp import ManagedBrowser  # noqa: E402
from egressd_sidecar.browser_gate import BrowserGate  # noqa: E402
from egressd_sidecar.governor import UnixGovernor  # noqa: E402
from egressd_sidecar.ledger import PairingLedger  # noqa: E402
from egressd_sidecar.proxy import SessionRegistry, AuthenticatedProxy  # noqa: E402

pytestmark = pytest.mark.browser

_CHROMIUM_EXE: str | None = None


def chromium_exe() -> str:
    global _CHROMIUM_EXE
    if _CHROMIUM_EXE is None:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            _CHROMIUM_EXE = p.chromium.executable_path
    return _CHROMIUM_EXE


try:
    chromium_exe()
except Exception:                      # 無瀏覽器快取 → 整檔 skip
    pytest.skip("chromium 不可用", allow_module_level=True)


# --------------------------------------------------------------------------
# 本地 fixture 站（線程跑，主迴圈用 HITS 斷言）
HITS: list[str] = []
_LOCK = threading.Lock()


class Site(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send(self, code, body=b"", extra=b""):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", "text/html; charset=utf-8")
        for line in extra.splitlines():
            self.send_header(*line.decode().split(": ", 1))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        with _LOCK:
            HITS.append(path)
        if path == "/r1":
            return self._send(302, extra=b"Location: /r2")
        if path == "/r2":
            return self._send(302, extra=b"Location: /final")
        if path == "/429":
            return self._send(429, b"rate limited")
        if path == "/slow":
            d = float(dict(kv.split("=") for kv in
                           self.path.split("?")[1].split("&"))
                      .get("d", "3")) if "?" in self.path else 3.0
            time.sleep(d)
            return self._send(200, b"slow done")
        if path == "/page":
            return self._send(200, b"<html><body>page</body></html>")
        if path == "/diag":
            return self._send(200, b'<html><body><div class="card"></div>'
                              b'<script>console.error("fixture-secret");'
                              b'throw new Error("fixture-secret")</script></body></html>')
        if path == "/hangpage":
            # E9：載入事件會等圖片 → navigate 逾時時圖片請求仍在途（in-flight）
            return self._send(
                200, b'<html><body><img src="/slow?d=8"></body></html>')
        return self._send(200, b"ok")


async def build_stack(tmp_path, *, policy=None, lease_s=None, on_event=None,
                      launch_kwargs=None):
    site = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    stack = {"site": site, "site_port": site.server_address[1]}
    daemon = DaemonCtl(Path(tmp_path), policy=policy or base_policy(),
                       lease_s=lease_s, name="br")
    stack["daemon"] = daemon
    gov = UnixGovernor(daemon.sock)
    registry = SessionRegistry()
    pxlog: list[tuple] = []
    proxy = AuthenticatedProxy(gov, registry,
                               log=lambda ev, **f: pxlog.append((ev, f)))
    port = await proxy.start(port=0)
    ledger = PairingLedger(gov)
    gate = BrowserGate(ledger)
    sidelog: list[tuple] = []
    mb = await ManagedBrowser.launch(
        gate, registry, port, executable=chromium_exe(),
        log=lambda ev, **f: sidelog.append((ev, f)),
        **({"on_event": on_event} if on_event is not None else {}),
        **(launch_kwargs or {}))
    stack.update(gov=gov, registry=registry, proxy=proxy, pxlog=pxlog,
                 ledger=ledger, gate=gate, mb=mb, sidelog=sidelog)

    async def cleanup():
        await mb.close()
        await proxy.close()
        daemon.proc.terminate()
        with contextlib.suppress(Exception):
            daemon.proc.wait(timeout=8)
        site.shutdown()
        site.server_close()
    stack["cleanup"] = cleanup
    return stack


async def open_page(stack, context_id="ctxA"):
    mb: ManagedBrowser = stack["mb"]
    if context_id not in mb.contexts:
        await mb.new_context(context_id)
    tid = (await mb.new_page(context_id))["targetId"]
    return tid


def state(stack, bucket="fixture"):
    return stack["gov"]._rpc("state", {"bucket": bucket}, 15)



async def settle_state(stack, bucket="fixture", timeout=15.0):
    """取狀態前等租約全部結算。

    慢速 runner 上，最後一個響應回完、連線收斂需要多幾秒；
    等待有上限，逾時仍未平衡＝真洩漏，照紅。"""
    deadline = time.monotonic() + timeout
    while True:
        st = await state(stack, bucket)
        if st["counters"]["acquired"] == st["counters"]["completed"]:
            return st
        if time.monotonic() >= deadline:
            return st
        await asyncio.sleep(0.25)


def url(stack, path):
    return f"http://127.0.0.1:{stack['site_port']}{path}"


# ------------------------------ E1 ----------------------------------------

def test_e1_pairing_and_settlement(tmp_path):
    """每個請求恰一次准入、恰一次結算（真實 200 計 success）。"""
    async def main():
        s = await build_stack(tmp_path)
        try:
            tid = await open_page(s)
            for i in range(3):
                r = await s["mb"].navigate(tid, url(s, f"/x{i}"))
                assert r.get("errorText") is None, r
            await asyncio.sleep(0.5)
            st = await settle_state(s)
            # 每個經過代理的連線恰一次領證、全部結算、ledger 歸零（I3/I6）。
            # CI 瀏覽器的背景流量（favicon、407 認證探測後重試…）同樣被治理，
            # 故全域計數以「逐連領證等式＋≥目標數」驗；目標路徑的恰好一次由 HITS 釘死。
            n_http = sum(1 for ev, _ in s["pxlog"] if ev == "proxy_http")
            assert st["counters"]["acquired"] == n_http == st["counters"]["completed"] >= 2, (st["counters"], s["pxlog"])
            assert await s["ledger"].snapshot() == {}, await s["ledger"].snapshot()
            # errors 口徑＝非 2xx 結算（SPEC 設計如此）。runner 的 Chromium 會
            # 抓 favicon，fixture 站上沒有 → 404 進 errors，屬正常背景流量；
            # 故不釘零，改釘「三個目標請求皆成功結算」。
            assert st["counters"]["completed"] - st["counters"]["errors"] >= 3, st["counters"]
            assert st["concurrency"]["in_use"] == 0
            assert await s["ledger"].snapshot() == {}
            assert [h for h in HITS if h.startswith("/x")] == \
                ["/x0", "/x1", "/x2"]
        finally:
            await s["cleanup"]()
    with _LOCK:
        HITS.clear()
    asyncio.run(main())


# ------------------------------ E2 ----------------------------------------

def test_e2_redirect_each_hop_granted(tmp_path):
    """redirect 鏈每一跳各一次准入（requestId 含 hop）。"""
    async def main():
        s = await build_stack(tmp_path)
        try:
            tid = await open_page(s)
            r = await s["mb"].navigate(tid, url(s, "/r1"))
            assert r.get("errorText") is None, r
            await asyncio.sleep(0.5)
            st = await settle_state(s)
            # 每個經過代理的連線恰一次領證、全部結算、ledger 歸零（I3/I6）。
            # CI 瀏覽器的背景流量（favicon、407 認證探測後重試…）同樣被治理，
            # 故全域計數以「逐連領證等式＋≥目標數」驗；目標路徑的恰好一次由 HITS 釘死。
            n_http = sum(1 for ev, _ in s["pxlog"] if ev == "proxy_http")
            assert st["counters"]["acquired"] == n_http == st["counters"]["completed"] >= 3, (st["counters"], s["pxlog"])
            assert await s["ledger"].snapshot() == {}, await s["ledger"].snapshot()
            # 每跳恰一次由 HITS 鏈序釘死；全域 completed 含背景流量不釘精確值
            assert [h for h in HITS if h in ("/r1", "/r2", "/final")] == \
                ["/r1", "/r2", "/final"]
        finally:
            await s["cleanup"]()
    with _LOCK:
        HITS.clear()
    asyncio.run(main())


# ------------------------------ E3 ----------------------------------------

def test_e3_popup_first_navigation_captured(tmp_path):
    """window.open 新 target 的第一發必須被受管（autoAttach 補住的洞）。"""
    async def main():
        s = await build_stack(tmp_path)
        try:
            tid = await open_page(s)
            await s["mb"].navigate(tid, url(s, "/page"))
            await asyncio.sleep(0.3)
            sid = s["mb"]._session_of_target(tid)
            await s["mb"].conn.send("Runtime.evaluate",
                                    {"expression": "window.open('/pop')"},
                                    session_id=sid)
            await asyncio.sleep(1.5)
            st = await settle_state(s)
            assert "/pop" in HITS, HITS
            # /page 1 次＋/pop 1 次：popup 第一發有准入（若繞過則 acquired 少 1
            # 且 proxy 端 context 憑證也進不來——未受管第一發根本不會成行）
            # 每個經過代理的連線恰一次領證、全部結算、ledger 歸零（I3/I6）。
            # CI 瀏覽器的背景流量（favicon、407 認證探測後重試…）同樣被治理，
            # 故全域計數以「逐連領證等式＋≥目標數」驗；目標路徑的恰好一次由 HITS 釘死。
            n_http = sum(1 for ev, _ in s["pxlog"] if ev == "proxy_http")
            assert st["counters"]["acquired"] == n_http == st["counters"]["completed"] >= 2, (st["counters"], s["pxlog"])
            assert await s["ledger"].snapshot() == {}, await s["ledger"].snapshot()
        finally:
            await s["cleanup"]()
    with _LOCK:
        HITS.clear()
    asyncio.run(main())


# ------------------------------ E4 ----------------------------------------

def test_e4_untagged_connection_rejected(tmp_path):
    """無憑證連線（绕過瀏覽器的直連）→ 407＋ANOMALY 記錄，零放行。"""
    async def main():
        s = await build_stack(tmp_path)
        try:
            await asyncio.sleep(0.1)
            def raw_probe():
                with socket.create_connection(
                        ("127.0.0.1", s["proxy"].server.sockets[0]
                         .getsockname()[1]), timeout=5) as c:
                    c.sendall(f"GET http://127.0.0.1:{s['site_port']}/evil "
                              "HTTP/1.1\r\nHost: x\r\n\r\n".encode())
                    return c.recv(64)
            head = await asyncio.to_thread(raw_probe)
            assert head.startswith(b"HTTP/1.1 407"), head
            assert "/evil" not in HITS, HITS
            assert any(ev == "proxy_reject" and f.get("status") == 407
                       for ev, f in s["pxlog"]), s["pxlog"]
        finally:
            await s["cleanup"]()
    with _LOCK:
        HITS.clear()
    asyncio.run(main())


# ------------------------------ E5 ----------------------------------------

def test_e5_denied_never_reaches_origin(tmp_path):
    """無桶可推（domains 空）→ 瀏覽器得真實錯誤，目的站零命中、零偽造 429。"""
    pol = base_policy()
    pol["domains"] = {}
    async def main():
        s = await build_stack(tmp_path, policy=pol)
        try:
            tid = await open_page(s)
            r = await s["mb"].navigate(tid, url(s, "/nope"))
            await asyncio.sleep(0.3)
            assert r.get("errorText"), f"deny 未擋下導航: {r}"
            assert "/nope" not in HITS, HITS
            assert await s["ledger"].snapshot() == {}
        finally:
            await s["cleanup"]()
    with _LOCK:
        HITS.clear()
    asyncio.run(main())


# ------------------------------ E6 ----------------------------------------

def test_e6_lease_expiry_aborts_and_settles_error(tmp_path):
    """慢站超過 lease → 中止＋以 error 結算（不退預算、不遺留 in_flight）。"""
    async def main():
        s = await build_stack(tmp_path, lease_s=2.0)
        try:
            tid = await open_page(s)
            r = await s["mb"].navigate(tid, url(s, "/slow?d=6"), timeout=8)
            await asyncio.sleep(0.5)
            st = await state(s)
            assert st["counters"]["acquired"] == 1, (st["counters"], s["pxlog"])
            assert st["counters"]["errors"] >= 1, st["counters"]
            assert st["concurrency"]["in_use"] == 0
            assert await s["ledger"].snapshot() == {}
            assert any(ev == "lease_expired" for ev, _ in s["sidelog"]), \
                s["sidelog"]
        finally:
            await s["cleanup"]()
    with _LOCK:
        HITS.clear()
    asyncio.run(main())


# ------------------------------ E7 ----------------------------------------

def test_e7_real_429_trips_breaker_no_fake_429(tmp_path):
    """真實 429 餵進結算 → 熔斷真的開；第三次在准入面被擋（非偽造 429）。"""
    pol = base_policy(breaker={"trip_count": 2, "base_s": 60,
                               "window_s": 60, "max_s": 120, "jitter": 0})
    async def main():
        s = await build_stack(tmp_path, policy=pol)
        try:
            tid = await open_page(s)
            for _ in range(2):
                await s["mb"].navigate(tid, url(s, "/429"))
                await asyncio.sleep(0.3)
            st = await state(s)
            assert st["breaker"]["open"] is True, st["breaker"]
            assert [h for h in HITS if h == "/429"] == ["/429", "/429"]
            # 第三次：准入拒絕 → 瀏覽器真實錯誤；目的站不會再多一發
            r = await s["mb"].navigate(tid, url(s, "/429"), timeout=6)
            assert "/429" not in HITS[HITS.index("/429", 1) + 1:], \
                "熔斷後仍有請求抵達目的站"
            assert await s["ledger"].snapshot() == {}
        finally:
            await s["cleanup"]()
    with _LOCK:
        HITS.clear()
    asyncio.run(main())


# ------------------------------ E8 ----------------------------------------

def test_e8_per_context_credentials_and_identity(tmp_path):
    """兩 context 各自短效憑證：連線層身份可區分、帳務各自入帳。"""
    async def main():
        s = await build_stack(tmp_path)
        try:
            t1 = await open_page(s, "ctxA")
            t2 = await open_page(s, "ctxB")
            await s["mb"].navigate(t1, url(s, "/a"))
            await s["mb"].navigate(t2, url(s, "/b"))
            await asyncio.sleep(0.5)
            st = await settle_state(s)
            # 每個經過代理的連線恰一次領證、全部結算、ledger 歸零（I3/I6）。
            # CI 瀏覽器的背景流量（favicon、407 認證探測後重試…）同樣被治理，
            # 故全域計數以「逐連領證等式＋≥目標數」驗；目標路徑的恰好一次由 HITS 釘死。
            n_http = sum(1 for ev, _ in s["pxlog"] if ev == "proxy_http")
            assert st["counters"]["acquired"] == n_http == st["counters"]["completed"] >= 2, (st["counters"], s["pxlog"])
            assert await s["ledger"].snapshot() == {}, await s["ledger"].snapshot()
            assert sorted(h for h in HITS if h in ("/a", "/b")) == ["/a", "/b"], HITS
            contexts = {f.get("context") for ev, f in s["pxlog"]
                        if ev == "proxy_http"}
            assert contexts == {"ctxA", "ctxB"}, s["pxlog"]
        finally:
            await s["cleanup"]()
    with _LOCK:
        HITS.clear()
    asyncio.run(main())


# ------------------------------ E9（12-20 實測回歸）------------------------

def test_e9_close_settles_inflight_no_violation(tmp_path):
    """程式結束時仍有 in-flight 請求：close 必須就地結算，不得留給
    lease 回收把正常關閉記成 violations（實測漏洞：favicon → +2）。"""
    async def main():
        s = await build_stack(tmp_path)
        try:
            tid = await open_page(s)
            r = await s["mb"].navigate(tid, url(s, "/hangpage"), timeout=1.0)
            assert r.get("errorText") == "wait_timeout", r
            await asyncio.sleep(0.5)               # 讓圖片請求確定領到證
            st0 = await state(s)
            assert st0["counters"]["acquired"] > st0["counters"]["completed"], st0
            await s["mb"].close()
            st = await settle_state(s, timeout=8.0)
            assert st["violations"] == 0, st
            assert st["concurrency"]["in_use"] == 0, st
            assert await s["ledger"].snapshot() in ({}, []), await s["ledger"].snapshot()
        finally:
            await s["cleanup"]()                   # close 冪等，可重複
    asyncio.run(main())


# ------------------------------ E10 ---------------------------------------

def test_e10_evaluate_value_and_js_error(tmp_path):
    """evaluate：回傳可序列化值；JS 拋錯必須raise，不得吞成 None。"""
    async def main():
        s = await build_stack(tmp_path)
        try:
            tid = await open_page(s)
            await s["mb"].navigate(tid, url(s, "/page"))
            assert await s["mb"].evaluate(tid, "document.body.textContent") == "page"
            try:
                await s["mb"].evaluate(tid, "throw new Error('boom')")
                raise AssertionError("JS 例外必須raise")
            except RuntimeError as e:
                assert "js_exception" in str(e), e
        finally:
            await s["cleanup"]()
    asyncio.run(main())


def test_launch_passes_page_unit(tmp_path):
    # F1：launch() 必須透傳 page_unit——生產路徑（L4）只經 launch 建瀏覽器，
    # 缺這個引數頁次制在生產上根本打不開。預設仍須為 False（零行為變更）。
    async def main():
        s = await build_stack(Path(d1), launch_kwargs={"page_unit": True})
        try:
            assert s["mb"].page_unit is True
        finally:
            await s["cleanup"]()
        s2 = await build_stack(Path(d2))
        try:
            assert s2["mb"].page_unit is False
        finally:
            await s2["cleanup"]()
    # AF_UNIX 路徑上限 108 字元：daemon socket 必須放短目錄，不能用 pytest tmp_path 再巢狀
    import tempfile
    with tempfile.TemporaryDirectory(prefix="pu1", dir="/tmp") as d1, \
            tempfile.TemporaryDirectory(prefix="pu2", dir="/tmp") as d2:
        asyncio.run(main())
