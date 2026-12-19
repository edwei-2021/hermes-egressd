#!/usr/bin/env python3
"""瀏覽器抓取的正典接法（L4 起點）——sidecar 雙層：CDP 逐請求准入＋代理連接層兜底。

架構（SPEC §13 v2，真瀏覽器驗收 E1–E8 背書）：
- `ManagedBrowser`（raw CDP）在**每個請求外出前**同步 acquire；deny→`failRequest`
  （瀏覽器真實錯誤，請求不外出、無假 429）。
- `AuthenticatedProxy` 只做連接層：untagged 連線擋＋記 ANOMALY；per-context 憑證。
- 結算走 `requestfinished/failed` 事件（真狀態碼）；逾期由 `ledger.expire` 收尾。
- 政策未在册主機 → `no_bucket_map` 擋＋記（§13.3 擋記矩陣）。

紀律：煙測只打 127.0.0.1（合規紅線）；本腳本自起本地假站。
依賴：playwright＋chromium＋websockets（缺則明確報錯，不裸連）。

用法：
    python examples/browser_scrape.py [--sock PATH] [--n N] [--json]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from egressd_sidecar.browser_gate import BrowserGate
from egressd_sidecar.cdp import ManagedBrowser
from egressd_sidecar.governor import UnixGovernor
from egressd_sidecar.ledger import PairingLedger
from egressd_sidecar.proxy import AuthenticatedProxy, SessionRegistry

DEFAULT_SOCK = os.environ.get(
    "EGRESSD_SOCK", "/run/user/1000/hermes-egressd/egressd.sock")

HITS: list[str] = []


class _Fixture(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        HITS.append(path)
        body = b"<html><body>fixture</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *a):  # noqa: A002  啞言
        pass


def chromium_exe() -> str:
    """playwright 的 sync API 不能在運行的事件迴圈內呼叫（實測報
    「Please use the Async API instead」）→ 必须在 asyncio.run 之前解析。"""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        return p.chromium.executable_path


async def run(sock: str, n: int, exe: str) -> dict:
    site = ThreadingHTTPServer(("127.0.0.1", 0), _Fixture)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    port = site.server_address[1]

    gov = UnixGovernor(sock)                  # 連「正式機 daemon」（常駐）
    registry = SessionRegistry()
    pxlog: list[tuple] = []
    proxy = AuthenticatedProxy(gov, registry,
                               log=lambda ev, **f: pxlog.append((ev, f)))
    px_port = await proxy.start(port=0)       # loopback only（SPEC §13）
    ledger = PairingLedger(gov)
    sidelog: list[tuple] = []
    mb = await ManagedBrowser.launch(
        BrowserGate(ledger), registry, px_port, executable=exe,
        log=lambda ev, **f: sidelog.append((ev, f)))
    try:
        await mb.new_context("ctx-scrape")    # 先建受管 context（會發憑證），再開頁
        tid = (await mb.new_page("ctx-scrape"))["targetId"]
        v0 = (await gov._rpc("state", {"bucket": "smoke_loopback"},
                             15))["violations"]   # 基線：本輪不得新增違規
        errs = []
        for i in range(n):
            r = await mb.navigate(tid, f"http://127.0.0.1:{port}/x{i}")
            if r.get("errorText"):
                errs.append(r["errorText"])
        title = await mb.evaluate(tid, "document.title")
        await asyncio.sleep(0.5)              # 讓結算事件收口
        # 12-20 紀律（政策§瀏覽器出口 3）：先收尾再驗收——close 就地結算
        # 在途請求；驗 state 讀在 close 之後，否則把合法 in-flight 誤判洩漏。
        await mb.close()
        await asyncio.sleep(0.5)
        st = await gov._rpc("state", {"bucket": "smoke_loopback"}, 15)
        return {"path": "browser", "navigated": n, "nav_errors": errs,
                "title": title,
                "fixture_hits": len([h for h in HITS if h.startswith("/x")]),
                "acquired": st["counters"]["acquired"],
                "completed": st["counters"]["completed"],
                "in_use": st["concurrency"]["in_use"],
                "violations_new": st["violations"] - v0,
                "ledger_open": len(await ledger.snapshot()),
                "proxy_events": [ev for ev, _ in pxlog][:8],
                "sidecar_events": [ev for ev, _ in sidelog][:8]}
    finally:
        await mb.close()                      # 冪等
        await proxy.close()
        site.shutdown()
        site.server_close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sock", default=DEFAULT_SOCK)
    ap.add_argument("--n", type=int, default=3)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    try:
        out = asyncio.run(run(a.sock, a.n, chromium_exe()))
    except ImportError as e:
        print(f"依賴缺失（playwright/websockets）：{e}", file=sys.stderr)
        return 30
    ok = (out["nav_errors"] == [] and out["fixture_hits"] == out["navigated"]
          and out["ledger_open"] == 0 and out["in_use"] == 0
          and out["violations_new"] == 0)
    out["ok"] = ok
    print(json.dumps(out, ensure_ascii=False) if a.json else out)
    return 0 if ok else 31


if __name__ == "__main__":
    sys.exit(main())
