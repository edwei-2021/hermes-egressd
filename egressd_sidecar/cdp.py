"""CDP 適配器：Chromium `Fetch.requestPaused` → BrowserGate（P5-A2，12-17）。

直接以 raw WebSocket 驅動 CDP（不经 Playwright 包裝）：Playwright 的
CDPSession 不暴露 flattened 子工作階段，無法做瀏覽器層 autoAttach；PoC
（12-17，Chromium 160／Playwright 1.66 快取版）實測確證的事實：

* redirect 每一跳都觸發 `Fetch.requestPaused`，`requestId` 形如
  `interception-job-<job>.<hop>`——天然含跳號，逐跳准入可直接成鍵；
* `Fetch.failEarlyRequest` 在本版不存在，拒絕一律 `Fetch.failRequest
  (BlockedByClient)` → 頁面得 `net::ERR_BLOCKED_BY_CLIENT`（真實瀏覽器錯誤，
  非偽造 429）；
* 407 挑戰以 `Fetch.authRequired` 送達（每 context 首見一次，之後走瀏覽器
  認證快取）→ `Fetch.continueWithAuth` 應答 per-context 短效憑證；
* page 層 `Fetch.enable` **不覆蓋** popup 新 target 的第一發：必須瀏覽器層
  `Target.setAutoAttach(autoAttach, waitForDebuggerOnStart, flatten)`，
  attach 後先 `Fetch.enable` 再 `Runtime.runIfWaitingForDebugger`；
* `--proxy-bypass-list=<-loopback>` 抵銷 Chromium 對 loopback 的預設直連。

本模組只負責「捕獲∕放行∕中止∕結算」的機制；帳務與准入語義全在
`browser_gate.BrowserGate`＋`ledger.PairingLedger`（SPEC §13 v2）。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from .ledger import PairingError
from .governor import GovernorDenied
from .pageunit_classifier import Classifier
from .proxy import ProxyCredential, SessionRegistry
from .trace import TraceSink, redact_url

# 頁相請求（page_open/reload/subresource）的排隊預算下限（12-29 修）。
# 舊值 5.0 是 12-21 灰度期的魔術數字，與 a378da5 節拍換檔（rate 10→5 頁/分、
# min_gap 6→8~16s 抖動）脫鉤：補牌最壞等待＝令牌補充 60/5=12s＋min_gap
# 8~16s＝28s，5s 預算必然等不到 → 第 2 頁導航 rate_exhausted 即死
# （tnnsinyi 回填實測連兩輪卡死，daemon 端有排隊預算、sidecar 沒給）。
# 30 = 28（可推導最壞值）＋2 餘裕；更大預算的呼叫方可用 acquire_timeout_s
# 覆寫（max 語義）。per_request 相不受此下限管——那是逐筆閘、非頁節拍。
_PAGE_PHASE_BUDGET_S = 30.0

try:  # CI 分層依賴界：L0 unit job 不裝 browser extra；只有真連 CDP 才需要
    import websockets
except ModuleNotFoundError:  # pragma: no cover
    websockets = None


# These CDP events are transient. The caller owns interpretation and storage.
_DIAGNOSTIC_METHODS = (
    "Runtime.exceptionThrown", "Runtime.consoleAPICalled", "Log.entryAdded",
    "Page.frameNavigated", "Page.domContentEventFired", "Page.loadEventFired",
)
_MAX_DIAGNOSTIC_EVENT_BYTES = 8 * 1024


class CDPError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


class CDPConnection:
    """raw CDP over WebSocket：id 多工、sessionId 路由、事件分發。"""

    def __init__(self, ws):
        self._ws = ws
        self._next_id = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._handlers: dict[str, list[Callable]] = {}
        self._reader: asyncio.Task | None = None
        self.closed = asyncio.Event()

    @classmethod
    async def connect(cls, url: str) -> "CDPConnection":
        if websockets is None:  # browser extra 未裝（L0 unit 環境）
            raise CDPError("websockets_missing",
                           "install browser extra to connect CDP")
        ws = await websockets.connect(url, max_size=32 * 1024 * 1024,
                                      ping_interval=None,
                                      open_timeout=15,
                                      close_timeout=5)
        conn = cls(ws)
        conn._reader = asyncio.create_task(conn._read_loop())
        return conn

    def on(self, method: str,
           handler: Callable[[dict, str | None], Awaitable[None] | None]):
        self._handlers.setdefault(method, []).append(handler)

    async def send(self, method: str, params: dict | None = None,
                   session_id: str | None = None, timeout: float = 20.0):
        mid = self._next_id
        self._next_id += 1
        msg: dict = {"id": mid, "method": method}
        if params:
            msg["params"] = params
        if session_id:
            msg["sessionId"] = session_id
        fut = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        await self._ws.send(json.dumps(msg))
        return await asyncio.wait_for(fut, timeout)

    async def _read_loop(self):
        try:
            async for raw in self._ws:
                msg = json.loads(raw)
                if "id" in msg and msg["id"] in self._pending:
                    fut = self._pending.pop(msg["id"])
                    if msg.get("error"):
                        e = msg["error"]
                        fut.set_exception(
                            CDPError(e.get("code"), e.get("message")))
                    else:
                        fut.set_result(msg.get("result"))
                elif "method" in msg:
                    for h in self._handlers.get(msg["method"], []):
                        r = h(msg.get("params", {}), msg.get("sessionId"))
                        if asyncio.iscoroutine(r):
                            asyncio.ensure_future(r)
        except Exception:  # 含 websockets.ConnectionClosed（原 tuple 本就含 Exception）
            self.closed.set()
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("CDP 連線中斷"))
            self._pending.clear()
        finally:
            self.closed.set()

    async def close(self):
        with contextlib.suppress(Exception):
            await self._ws.close()
        if self._reader:
            # A synchronous diagnostic handler must finish consuming the last
            # received frame before the owner flushes its evidence file.
            try:
                await asyncio.wait_for(asyncio.shield(self._reader), 5)
                return True
            except (asyncio.TimeoutError, Exception):
                self._reader.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._reader
                return False
        return True


def _browser_ws_url(port: int) -> str:
    with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json/version", timeout=10) as r:
        return json.load(r)["webSocketDebuggerUrl"]


@dataclass
class _Target:
    session_id: str
    browser_context_id: str | None
    target_id: str
    target_type: str


class ManagedBrowser:
    """受管 Chromium：autoAttach 全覆蓋＋Fetch/Network 每 target 啟用。

    - `new_context(context_id)`：CDP 層獨立 browser context＋註冊短效代理憑證。
    - 准入：`Fetch.requestPaused` → `gate.on_paused`（key 含 target∕requestId，
      requestId 自帶 hop）。
    - 結算：`Network.loadingFinished`（帶 responseReceived 的真實狀態碼）∕
      `loadingFailed` → `gate.on_finished∕on_failed`。
    - 拒絕＝`Fetch.failRequest(BlockedByClient)`；已放行者中止用
      `Network.abort(networkId)`；中止不了→收掉整個 context（fail-closed）。
    """

    def __init__(self, conn: CDPConnection, browser_proc, gate, registry,
                 *, log=None, acquire_timeout_s: float = 0.0,
                 on_event: Callable[[dict], None] | None = None,
                 page_unit: bool = False,
                 block_resource_types=None):
        # page_unit：只有上層明確要頁次制時才掛 Page.enable＋getFrameTree。
        # 預設 False ＝ attach 流量與 baseline 逐呼叫相同（B6 邊界政策守則：
        # 無必要不對真站加 CDP 呼叫）。
        self.page_unit = page_unit
        # block_resource_types：資料抓取型客戶端宣告「這些資源類型根本不必
        # 出門」（如 Image/Font/Media）。在攔截最前段就地 failRequest——不
        # 進佇列、不領證、不計費（請求從未發生，計它＝帳不誠實）。預設
        # None＝不過濾，既有呼叫逐位元組相同。Document 永不擋（擋掉頁面
        # 本體不是省資源，是自傷）。
        self._block_types = frozenset(block_resource_types or ())
        self.blocked_count = 0
        self.conn = conn
        self.proc = browser_proc
        self.gate = gate
        self.registry = registry
        self.log = log or (lambda ev, **f: None)
        self.acquire_timeout_s = acquire_timeout_s
        self._on_event = on_event
        self._diagnostic_counts = {"enable_failures": 0,
                                   "callback_failures": 0,
                                   "dispatch_dropped": 0}
        self._diagnostic_incomplete = False
        self.contexts: dict[str, str] = {}          # context_id -> bctx id
        self.bctx_to_context: dict[str, str] = {}
        self.credentials: dict[str, object] = {}    # context_id -> ProxyCredential
        self._targets: dict[str, _Target] = {}      # session_id -> _Target
        self._trace = None                          # Q1 診斷 TraceSink（env 開）
        self._trace_req: dict = {}                  # (sid, requestId) -> redacted url
        self._load_waiters: dict[str, list] = {}
        # 同一邏輯請求跨 redirect 各跳共用 request id，故中間跳要在下一跳
        # paused 時結帳——PoC 12-17 實測：中間跳沒有自己的 loadingFinished。
        self._hop_base: dict[tuple, tuple] = {}     # (session, request id) -> key
        # (session_id, fetch_request_id) -> key；networkId -> 同 key
        self._by_request: dict[tuple, tuple] = {}
        self._by_network: dict[tuple, tuple] = {}
        self._status: dict[tuple, int] = {}         # key -> 真實 HTTP 狀態
        self._pages = Classifier()
        self._page_open_events: dict[str, asyncio.Event] = {}
        self._page_meta: dict[str, tuple[str, str, str, str]] = {}
        self._pending_closes: set[str] = set()
        self._page_degraded = False
        self._heartbeat_tick = 0
        self._page_locks: dict[str, asyncio.Lock] = {}
        self._expire_task: asyncio.Task | None = None

    # ---- 生命週期 ----------------------------------------------------------

    @classmethod
    async def launch(cls, gate, registry, proxy_port: int,
                     *, executable: str, headless: bool = True,
                     extra_args=(), log=None,
                     acquire_timeout_s: float = 0.0,
                     page_unit: bool = False,
                     block_resource_types=None,
                     on_event: Callable[[dict], None] | None = None
                     ) -> "ManagedBrowser":
        udd = os.path.mkdtemp(prefix="managed_chrome_") \
            if hasattr(os, "mkdtemp") else _mkdtemp()
        args = [executable,
                f"--user-data-dir={udd}",
                f"--remote-debugging-port=0",
                f"--proxy-server=http://127.0.0.1:{proxy_port}",
                "--proxy-bypass-list=<-loopback>",
                "--disable-background-networking",
                "--disable-features=OptimizationHints,NetworkTimeServiceQuerying",
                "--no-first-run", "--no-default-browser-check", "--no-sandbox",
                "--disable-dev-shm-usage", "--disable-popup-blocking"]
        if headless:
            args.insert(1, "--headless=new")
        args.extend(extra_args)
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        conn = None
        try:
            # port：輪詢 user-data-dir/DevToolsActivePort（第 1 行=port）
            tap = os.path.join(udd, "DevToolsActivePort")
            deadline = time.monotonic() + 30
            port = None
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"chromium 啟動即退出 rc={proc.returncode}")
                if os.path.exists(tap):
                    try:
                        with open(tap) as f:
                            first = f.readline().strip()
                        if first:
                            port = int(first)
                            break
                    except (ValueError, OSError):
                        pass
                await asyncio.sleep(0.05)
            if port is None:
                raise RuntimeError("讀不到 DevToolsActivePort")
            conn = await CDPConnection.connect(_browser_ws_url(port))
            mb = cls(conn, proc, gate, registry, log=log,
                     acquire_timeout_s=acquire_timeout_s,
                     page_unit=page_unit, on_event=on_event,
                     block_resource_types=block_resource_types)
            conn.on("Target.attachedToTarget", mb._on_attached)
            conn.on("Target.detachedFromTarget", mb._on_detached)
            conn.on("Page.loadEventFired", mb._on_load)
            conn.on("Page.navigateFailed", mb._on_load)
            conn.on("Fetch.requestPaused", mb._on_paused)
            conn.on("Page.navigatedWithinDocument", mb._on_within_document)
            conn.on("Page.frameNavigated", mb._on_frame_navigated)
            conn.on("Fetch.authRequired", mb._on_auth)
            conn.on("Network.responseReceived", mb._on_response)
            conn.on("Network.loadingFinished", mb._on_finished)
            conn.on("Network.loadingFailed", mb._on_failed)
            if on_event is not None:
                # Register before auto-attach, including the first target.
                for method in _DIAGNOSTIC_METHODS:
                    conn.on(method, lambda params, sid, method=method:
                            mb._on_diagnostic(method, params, sid))
            # Q1 有界診斷（專家覆核 12-20 可選擴充 #2；Ed 12-20 分層定案）：
            # env 存在才掛，且**只掛 Network 域**＝准入決定的本層親筆帳
            # （URL 去 query、狀態碼、攔截原因；無 body/headers/cookies）。
            # Runtime／Log 不是本 trace 的落盤資料；上層若要接收頁面事件，
            # 需另由通用可選鉤子暫時轉送並在自己的 instance 解讀∕保存。
            trace_path = os.environ.get("EGRESSD_CDP_TRACE")
            if trace_path:
                mb._trace = TraceSink(trace_path)
                mb._trace_req = {}
                conn.on("Network.requestWillBeSent", mb._on_trace_request)
                conn.on("Network.responseReceived", mb._on_trace_response)
                conn.on("Network.loadingFailed", mb._on_trace_failed)
            # Auto-attach may emit Target.attachedToTarget before the command
            # reply arrives. Register every listener first, or the first
            # target can be missed (including its first-script diagnostics).
            await conn.send("Target.setAutoAttach", {
                "autoAttach": True, "waitForDebuggerOnStart": True,
                "flatten": True})
            mb._expire_task = asyncio.create_task(mb._expire_loop())
            return mb
        except BaseException:
            if conn is not None:
                await conn.close()
            if proc.poll() is None:
                proc.terminate()
                try:
                    await asyncio.to_thread(proc.wait, timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    await asyncio.to_thread(proc.wait, timeout=8)
            raise

    async def close(self):
        if getattr(self, "_closed", False):
            return
        if self._on_event is not None and self.conn.closed.is_set():
            # The reader stopped before the planned browser shutdown.
            self._diagnostic_incomplete = True
        self._closed = True
        if self._expire_task:
            self._expire_task.cancel()
        # §13 收尾紀律（12-20 實測修正）：程序結束前必須把仍握有許可證的
        # 請求全部就地結算。放著不管＝daemon 只能等 lease 逾時回收，
        # 把正常關閉記成 violations（實測：favicon 讓 violations+2，
        # 誤傷熔斷∕保護決策的輸入）。單張結算失敗不阻擋關閉——
        # daemon 的 lease 回收是最後一道，不是常規路徑。
        ledger = getattr(self.gate, "ledger", None)
        try:
            if ledger is not None:
                # No new grants after this boundary. Pending acquire RPCs may
                # still succeed; quiesce waits for their canceled settlement.
                await ledger.quiesce()
        finally:
            # Terminate origin I/O before settling in-flight permits. Keep the
            # event loop live while waiting for the process to exit.
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    await asyncio.to_thread(self.proc.wait, timeout=8)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    await asyncio.to_thread(self.proc.wait, timeout=8)
            drained = await self.conn.close()
            if self._on_event is not None and not drained:
                self._diagnostic_incomplete = True
            _tr = getattr(self, "_trace", None)
            if _tr is not None:                    # 診斷緩衝收尾落盤
                _tr.flush()
            if ledger is not None:
                for key in await ledger.open_granted_keys():
                    try:
                        await ledger.settle(key, error="closed_before_completion")
                    except Exception as exc:       # keep unresolved ID visible
                        self.log("ANOMALY", reason="close_settle",
                                 key=str(key)[:80], err=str(exc)[:120])
            for page_id in list(self._page_meta):
                await self._close_page(page_id)

    # ---- context∕page ------------------------------------------------------

    async def new_context(self, context_id: str) -> str:
        if context_id in self.contexts:
            raise ValueError(f"context 重複 {context_id}")
        res = await self.conn.send("Target.createBrowserContext",
                                   {"disposeOnDetach": False})
        bctx = res["browserContextId"]
        self.contexts[context_id] = bctx
        self.bctx_to_context[bctx] = context_id
        self.credentials[context_id] = self.registry.create(context_id)
        return bctx

    async def new_page(self, context_id: str, url: str = "about:blank"):
        return await self.conn.send("Target.createTarget", {
            "url": url, "browserContextId": self.contexts[context_id],
            "newWindow": True})

    async def navigate(self, target_id: str, url: str, *,
                       timeout: float = 15.0):
        """Page.navigate 並等 load∕錯誤；傳回導航結果（含 errorText）。"""
        sid = self._session_of_target(target_id)
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._load_waiters.setdefault(target_id, []).append(fut)
        await self.conn.send("Page.enable", {}, session_id=sid)
        res = await self.conn.send("Page.navigate", {"url": url},
                                   session_id=sid)
        if res.get("errorText"):
            self._pop_waiter(target_id, fut)
            return res
        try:
            await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self._pop_waiter(target_id, fut)
            if res.get("errorText") is None:
                res = dict(res, errorText="wait_timeout")
        return res

    async def evaluate(self, target_id: str, expression: str, *,
                       timeout: float = 20.0):
        """在 page 執行 JS 並取回可序列化結果（供 adapter 抽取 DOM）。

        Runtime.evaluate＋returnByValue：只回傳可 JSON 化的值；JS 拋錯＝
        RuntimeError（呼叫端依源隔離處置，不得當空結果吞掉）。
        """
        sid = self._session_of_target(target_id)
        r = await self.conn.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True,
             "awaitPromise": True},
            session_id=sid, timeout=timeout)
        if r.get("exceptionDetails"):
            raise RuntimeError(
                f"js_exception: {(r['exceptionDetails'].get('exception') or {}).get('description', 'unknown')!s:.200}")
        return (r.get("result") or {}).get("value")

    def _pop_waiter(self, target_id, fut):
        ws = self._load_waiters.get(target_id, [])
        if fut in ws:
            ws.remove(fut)

    async def _on_load(self, params, sid):
        t = self._targets.get(sid)
        if t is None:
            return
        for fut in list(self._load_waiters.get(t.target_id, [])):
            if not fut.done():
                fut.set_result(True)
            self._pop_waiter(t.target_id, fut)

    async def navigate_expect_error(self, target_id: str, url: str,
                                    timeout: float = 15.0):
        return await self.navigate(target_id, url, timeout=timeout)

    def _session_of_target(self, target_id: str) -> str:
        for sid, t in self._targets.items():
            if t.target_id == target_id:
                return sid
        raise KeyError(f"target 未 attach: {target_id}")

    # ---- CDP 事件 ----------------------------------------------------------

    async def _on_attached(self, params, _sid):
        ti = params["targetInfo"]
        sid = params["sessionId"]
        self._targets[sid] = _Target(
            session_id=sid,
            browser_context_id=ti.get("browserContextId"),
            target_id=ti["targetId"],
            target_type=ti.get("type", "other"))
        # 所有受管類型一律先開 Fetch＋Network，再放行——包含 service_worker∕
        # shared_worker：任何能發網路的 target 都不得繞過受管面。
        try:
            await self.conn.send("Fetch.enable", {
                "patterns": [{"urlPattern": "*"}],
                "handleAuthRequests": True}, session_id=sid)
            await self.conn.send("Network.enable", {}, session_id=sid)
            frame_id = None
            if self.page_unit and self._targets[sid].target_type == "page":
                try:
                    await self.conn.send("Page.enable", {}, session_id=sid)
                    tree = await self.conn.send("Page.getFrameTree", {},
                                                session_id=sid)
                    frame_id = ((tree.get("frameTree") or {}).get("frame") or {}).get("id")
                except Exception:
                    self.log("ANOMALY", reason="main_frame_unknown", session=sid)
            self._pages.attach(sid, ti["targetId"], ti.get("type", "other"),
                               self._context_of_session(sid),
                               parent_id=ti.get("parentId"),
                               main_frame_id=frame_id)
            if self._on_event is not None:
                domains = ["Runtime.enable", "Log.enable"]
                if self._targets[sid].target_type in {"page", "iframe"}:
                    # baseline（v0.4.2 U1）：page 也要 Page.enable 才有
                    # console 事件的 frameId。page_unit 下重複 enable 為
                    # CDP 冪等操作，不得在此縮窄。
                    domains.append("Page.enable")
                for domain in domains:
                    try:
                        await self.conn.send(domain, {}, session_id=sid)
                    except Exception:
                        # Diagnostics cannot change Fetch admission or resume.
                        self._diagnostic_counts["enable_failures"] += 1
                        self._diagnostic_incomplete = True
        finally:
            # 無論 enable 成敗都要 resume，否則 target 永遠卡在等 debugger；
            # 若 Fetch 啟用失敗，網路請求將因 407 無人應答而自然餓死（fail-closed）。
            with contextlib.suppress(Exception):
                await self.conn.send("Runtime.runIfWaitingForDebugger",
                                     {}, session_id=sid)

    async def _on_detached(self, params, _sid):
        sid = params.get("sessionId")
        t = self._targets.pop(sid, None)
        closing = self._pages.detach(sid) if sid else None
        if closing:
            await self._close_page(closing[0])
        if t is not None:
            for k in [k for k, v in self._by_request.items() if v[0] == sid]:
                key = self._by_request.pop(k)
                # target 中途消失：已領證的視為失敗結算，退預算由 gate 處理。
                with contextlib.suppress(Exception):
                    await self.gate.on_failed(key, "target_detached")
            for k in [k for k in list(self._status) if k[0] == sid]:
                self._status.pop(k, None)

    def _context_of_session(self, sid: str) -> str:
        t = self._targets.get(sid)
        if t and t.browser_context_id in self.bctx_to_context:
            return self.bctx_to_context[t.browser_context_id]
        return "UNMANAGED"

    def diagnostic_status(self) -> dict:
        """Generic transport status; never contains page data or secrets."""
        return {**self._diagnostic_counts,
                "incomplete": self._diagnostic_incomplete,
                "page_degraded": self._page_degraded}

    async def _close_page(self, page_id: str):
        meta = self._page_meta.get(page_id)
        if meta is None:
            return
        bucket, context_id, top_id, capability = meta
        try:
            await self.gate.ledger.gov.page_control(
                "close", bucket=bucket, page_id=page_id,
                context_id=context_id, top_target_id=top_id,
                page_capability=capability)
            self._page_meta.pop(page_id, None)
            self._pending_closes.discard(page_id)
        except GovernorDenied as exc:
            if exc.code in ("bad_page_binding", "unknown_page",
                            "page_not_live", "page_expired",
                            "invalid_page_capability"):
                # daemon 已收牌（同 tab 汰換等）：close 目的已達，就地收尾。
                self._page_meta.pop(page_id, None)
                self._pending_closes.discard(page_id)
                self.log("page_superseded", page_id=page_id[:12], via="close")
            else:
                self._pending_closes.add(page_id)
                self._page_degraded = True
                self.log("ANOMALY", reason="page_close_failed", err=str(exc)[:120])
        except Exception as exc:
            self._pending_closes.add(page_id)
            self._page_degraded = True
            self.log("ANOMALY", reason="page_close_failed", err=str(exc)[:120])

    async def _classify_paused(self, req, params, sid):
        """Resolve the policy bucket before assigning a browser page epoch.

        A child arriving while the main document waits for a permit remains
        paused at Fetch. It must never be released without the open capability.
        """
        if not self.page_unit:
            # R3（外部覆核 12-21）：sidecar 自身是第二道閘。上層未明確啟用
            # 頁次制時，即使有人把 YAML 桶切成 unit: page，也一律走原
            # per-request 路徑——page phase 只可能出自 page_unit=True。
            return
        bucket = await self.gate.ledger.gov.bucket_for(req.url)
        page_enabled = await self.gate.ledger.gov.page_enabled(bucket)
        if not page_enabled:
            return
        if self._page_degraded:
            raise RuntimeError("page_control_unresolved")
        target = self._targets.get(sid)
        if target is None:
            raise RuntimeError("target_detached")
        registered = self._pages.targets.get(sid)
        if registered is None or registered.context_id != req.context_id:
            raise RuntimeError("page_context_mismatch")
        lock = self._page_locks.setdefault(target.target_id, asyncio.Lock())
        async with lock:
            decision = self._pages.classify(sid, params, bucket=bucket,
                                            page_enabled=True)
            if decision.close_previous:
                await self._close_page(decision.close_previous[0])
                if self._page_degraded:
                    raise RuntimeError("old_page_close_unresolved")
            if decision.phase == "abort":
                raise RuntimeError(decision.reason or "page_aborted")
            if (decision.phase != "per_request"
                    and req.context_id != decision.context_id):
                raise RuntimeError("page_context_mismatch")
            if decision.phase == "defer":
                event = self._page_open_events.setdefault(
                    decision.page_id, asyncio.Event())
            else:
                event = None
                if decision.phase == "page_open":
                    self._page_open_events[decision.page_id] = asyncio.Event()
        if event is not None:
            await asyncio.wait_for(event.wait(), timeout=15)
            # The main request may have failed or a later navigation may have
            # replaced this epoch. Reclassify under the same target lock.
            async with lock:
                decision = self._pages.classify(sid, params, bucket=bucket,
                                                page_enabled=True)
            if decision.phase == "defer":
                raise RuntimeError("page_open_still_pending")
            if decision.phase == "abort":
                raise RuntimeError("page_open_failed")
            if (decision.phase != "per_request"
                    and req.context_id != decision.context_id):
                raise RuntimeError("page_context_mismatch")
        if decision.phase != "per_request":
            req.phase = decision.phase
            req.page_id = decision.page_id
            req.top_target_id = decision.top_target_id
            req.page_capability = decision.capability
        return decision

    async def _finalize_page_open(self, decision, req, accepted):
        if decision is None or decision.phase != "page_open":
            return
        try:
            grant = await self.gate.ledger.grant_for(req.key)
            if accepted and grant and grant.page_capability:
                if self._pages.commit_open(decision.top_target_id,
                                           decision.page_id,
                                           grant.page_capability):
                    self._page_meta[decision.page_id] = (
                        grant.bucket, decision.context_id,
                        decision.top_target_id, grant.page_capability)
                    return
                # The target was detached or navigated while acquiring. Close
                # the orphaned slot by its daemon-issued capability.
                self._page_meta[decision.page_id] = (
                    grant.bucket, decision.context_id,
                    decision.top_target_id, grant.page_capability)
                await self._close_page(decision.page_id)
                self._page_degraded = True
            self._pages.fail_open(decision.top_target_id, decision.page_id)
        finally:
            event = self._page_open_events.pop(decision.page_id, None)
            if event is not None:
                event.set()

    async def _on_within_document(self, params, sid):
        closed = self._pages.within_document(sid, params.get("frameId"),
                                             params.get("url", ""))
        if closed:
            await self._close_page(closed[0])

    async def _on_frame_navigated(self, params, sid):
        frame = params.get("frame") or {}
        if not frame.get("parentId") and frame.get("id"):
            self._pages.main_frame(sid, frame["id"])
            self._pages.committed_main_url(sid, frame["id"],
                                            frame.get("url", ""))

    def _on_diagnostic(self, method: str, params: dict, sid: str | None):
        """Synchronous, bounded dispatch; the trusted sink must offer_nowait."""
        target = self._targets.get(sid)
        if target is None:
            self._diagnostic_counts["dispatch_dropped"] += 1
            self._diagnostic_incomplete = True
            return
        envelope = {"version": 1, "method": method,
                    "session_id": sid, "target_id": target.target_id,
                    "context_id": self.bctx_to_context.get(
                        target.browser_context_id),
                    "timestamp_s": time.time(), "params": params}
        try:
            # Drop the entire event, never deliver a misleading truncated dict.
            size = len(json.dumps(envelope, ensure_ascii=False,
                                  separators=(",", ":")).encode("utf-8"))
            if size > _MAX_DIAGNOSTIC_EVENT_BYTES:
                self._diagnostic_counts["dispatch_dropped"] += 1
                self._diagnostic_incomplete = True
                return
            self._on_event(envelope)
        except Exception:
            self._diagnostic_counts["callback_failures"] += 1
            self._diagnostic_incomplete = True

    async def _on_paused(self, params, sid):
        rtype = params.get("resourceType")
        if (self._block_types and rtype in self._block_types
                and rtype != "Document"):
            # 客戶端宣告不必出門的資源：在領證與帳務之前就地拒絕。請求從未
            # 發生→不進 daily、不佔 child 槽、不產生 deny（帳務只記真發生的
            # 事）。用正字 failRequest（Chromium 160 實測無 failEarlyRequest）。
            await self.conn.send("Fetch.failRequest", {
                "requestId": params["requestId"],
                "errorReason": "BlockedByClient"}, session_id=sid)
            self.blocked_count += 1
            self.log("subresource_blocked", rtype=rtype)
            return
        key = (sid, params["requestId"])
        self._by_request[(sid, params["requestId"])] = key
        netid = params.get("networkId")
        if netid:
            self._by_network[(sid, netid)] = key
        base = params.get("request", {}).get("requestId") or netid or \
            params["requestId"]
        # redirect 中間跳：同一邏輯請求（同 request id）再見上一跳的 paused →
        # 上一跳其實已被 302 取代、永遠等不到自己的 loadingFinished。以其
        # responseReceived 狀態（多為 302）結帳，帳務才不會掛 in_flight。
        prev = self._hop_base.get((sid, base))
        if prev is not None and prev != key:
            st = self._status.pop(prev, None)
            self._by_network.pop((sid, base), None)
            if st is not None:
                await self.gate.on_finished(prev, st)
            else:
                await self.gate.on_failed(prev, "redirected_no_status")
        self._hop_base[(sid, base)] = key
        req = _CdpPaused(self, sid, params)
        decision = None
        try:
            try:
                decision = await self._classify_paused(req, params, sid)
            except Exception as exc:
                await req.abort_request()
                self.log("ANOMALY", reason="page_classification_failed",
                         key=str(key)[:80], err=str(exc)[:120])
                self._hop_base.pop((sid, base), None)
                return
            accepted = await self.gate.on_paused(
                req, timeout_s=(max(_PAGE_PHASE_BUDGET_S, self.acquire_timeout_s)
                                if getattr(req, "phase", "per_request") != "per_request"
                                else self.acquire_timeout_s))
            await self._finalize_page_open(decision, req, accepted)
        except Exception as exc:
            await self._finalize_page_open(decision, req, False)
            # gate 已把帳收口（abort＋settle error）後再拋的 PairingError
            # （如 lease_expired_before_continue）不得讓事件任務裸掛。
            self.log("ANOMALY", reason="on_paused", key=str(key)[:80],
                     err=str(exc)[:120])
            self._hop_base.pop((sid, base), None)

    def _resolve_key(self, sid, rid):
        key = self._by_network.get((sid, rid))
        if key:
            return key
        base = rid.rsplit(".", 1)[0] if "." in rid else rid
        return self._hop_base.get((sid, base))

    async def _on_auth(self, params, sid):
        context_id = self._context_of_session(sid)
        cred = self.credentials.get(context_id)
        if cred is None:
            self.log("ANOMALY", reason="auth_for_unmanaged_context",
                     session=sid)
            await self.conn.send("Fetch.continueWithAuth", {
                "requestId": params["requestId"],
                "authChallengeResponse": {"response": "CancelAuth"}},
                session_id=sid)
            return
        await self.conn.send("Fetch.continueWithAuth", {
            "requestId": params["requestId"],
            "authChallengeResponse": {
                "response": "ProvideCredentials",
                "username": cred.username, "password": cred.password}},
            session_id=sid)

    async def _on_response(self, params, sid):
        info = params.get("response", {})
        status = info.get("status")
        key = self._resolve_key(sid, params["requestId"])
        if status is not None and key is not None:
            self._status[key] = status
        # 407 由 _on_auth 處理；這裡只記真實目的站狀態。

    async def _settle_safe(self, coro, key, what):
        """結算競態（expire 已收口→settlement_in_progress）抑制＋記錄。"""
        try:
            await coro
        except PairingError as exc:
            self.log("ANOMALY", reason=f"settle_{what}", key=str(key)[:80],
                     err=str(exc)[:80])

    async def _on_finished(self, params, sid):
        key = self._resolve_key(sid, params["requestId"])
        if key is None:
            return
        status = self._status.pop(key, None)
        self._by_network.pop((sid, params["requestId"]), None)
        self._by_request.pop(key, None)
        base = params["requestId"].rsplit(".", 1)[0]
        if self._hop_base.get((sid, base)) == key:
            self._hop_base.pop((sid, base), None)
        if status is None:
            await self._settle_safe(
                self.gate.on_failed(key, "no_response_status"), key, "failed")
        else:
            await self._settle_safe(
                self.gate.on_finished(key, status), key, "finished")

    async def _on_failed(self, params, sid):
        key = self._resolve_key(sid, params["requestId"])
        if key is None:
            return
        self._by_network.pop((sid, params["requestId"]), None)
        self._by_request.pop(key, None)
        base = params["requestId"].rsplit(".", 1)[0]
        if self._hop_base.get((sid, base)) == key:
            self._hop_base.pop((sid, base), None)
        await self._settle_safe(
            self.gate.on_failed(
                key, params.get("errorText") or "network_failed"),
            key, "failed")

    # ---- Q1 有界診斷 trace（僅 EGRESSD_CDP_TRACE 存在時掛） ----------------

    async def _on_trace_request(self, params, sid):
        tr = getattr(self, "_trace", None)
        if tr is None:
            return
        rq = params.get("request", {})
        url = redact_url(rq.get("url"))
        self._trace_req[(sid, params.get("requestId"))] = url
        tr.record({"ev": "req", "method": rq.get("method"), "url": url,
                   "type": params.get("type"),
                   "loader": params.get("loaderId"), "target": sid})

    async def _on_trace_response(self, params, sid):
        tr = getattr(self, "_trace", None)
        if tr is None:
            return
        info = params.get("response", {})
        tr.record({"ev": "resp", "status": info.get("status"),
                   "type": params.get("type"),
                   "mimeType": info.get("mimeType"),
                   "url": redact_url(info.get("url"))})

    async def _on_trace_failed(self, params, sid):
        tr = getattr(self, "_trace", None)
        if tr is None:
            return
        url = self._trace_req.pop((sid, params.get("requestId")), None)
        tr.record({"ev": "fail", "url": url,
                   "error": params.get("errorText"),
                   "blocked": params.get("blockedReason"),
                   "canceled": bool(params.get("canceled")),
                   "type": params.get("type")})

    # ---- lease 逾期 ∕ 中止 --------------------------------------------------

    async def _expire_loop(self):
        while True:
            await asyncio.sleep(0.25)
            try:
                await self._expire_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:                      # 巡邏不死
                self.log("ANOMALY", reason="expire_loop", err=str(exc)[:120])

    async def _expire_once(self):
        for page_id in tuple(self._pending_closes):
            await self._close_page(page_id)
        self._heartbeat_tick += 1
        if self._heartbeat_tick % 4 == 0:
            for page_id, (bucket, context, top, capability) in list(
                    self._page_meta.items()):
                if page_id in self._pending_closes:
                    continue
                try:
                    await self.gate.ledger.gov.page_control(
                        "heartbeat", bucket=bucket, page_id=page_id,
                        context_id=context, top_target_id=top,
                        page_capability=capability)
                except GovernorDenied as exc:
                    # daemon 已收牌（同 tab 新 epoch 汰換／租約過期）：幽靈頁
                    # 心跳就地清理，不降級（12-29 一 tab 一活頁）。
                    # bad_page_binding＝daemon page_control 對非活頁收斂碼。
                    if exc.code in ("bad_page_binding", "page_not_live",
                                    "unknown_page", "page_expired",
                                    "invalid_page_capability"):
                        self._page_meta.pop(page_id, None)
                        self.log("page_superseded", page_id=page_id[:12])
                        continue
                    self._page_degraded = True
                    self.log("ANOMALY", reason="page_heartbeat_failed",
                             err=str(exc)[:120])
        async def abort(key):
            sid = key[0]
            # 契約（ledger.expire docstring）：abort 只處理瀏覽器 I/O，
            # 結帳由 expire 自己完成——abort 內不得 settle/pop entry。
            net = None
            for (s, nid), k in list(self._by_network.items()):
                if k == key:
                    net = (s, nid)
                    break
            if net is None:
                return  # 已不在受管進行中集合：由 ledger 判定
            with contextlib.suppress(Exception):
                await self.conn.send("Network.abort",
                                     {"requestId": net[1]}, session_id=net[0])
            await asyncio.sleep(0.3)
            if net in self._by_network:
                # 中止無效 → 收掉該 context（SPEC：中止不了就關 context）
                t = self._targets.get(sid)
                if t and t.browser_context_id:
                    await self.close_context(
                        self.bctx_to_context.get(t.browser_context_id, ""),
                        reason="abort_failed")
        try:
            n = await self.gate.ledger.expire(abort)
        except PairingError as exc:
            # 並發競態：中止觸發的 loadingFailed 搶在 expire 之前走事件
            # 路徑結帳（complete(error) 已做、帳已收口）。逾期仍算結算。
            if str(exc) == "unknown_request":
                self.log("lease_expired", count=1, note="settled_by_event")
                return
            raise
        if n:
            self.log("lease_expired", count=n)

    async def close_context(self, context_id: str, *, reason: str = ""):
        bctx = self.contexts.pop(context_id, None)
        if bctx is None:
            return
        sids = {s for s, t in self._targets.items()
                if t.browser_context_id == bctx}
        for page_id, (_, owner, _, _) in list(self._page_meta.items()):
            if owner == context_id:
                await self._close_page(page_id)
        self.bctx_to_context.pop(bctx, None)
        cred = self.credentials.pop(context_id, None)
        if cred is not None:
            self.registry.revoke(cred)
        # 清掉該 context 所有 session 的追蹤表（ledger entry 留給
        # expire/事件路徑結帳，這裡不碰帳）。
        for s in sids:
            self._targets.pop(s, None)
            self._pages.detach(s)
        for table in (self._by_network, self._by_request, self._hop_base):
            for (s, rid) in [k for k in table if k[0] in sids]:
                table.pop((s, rid), None)
        self.log("context_closed", context=context_id, reason=reason)
        with contextlib.suppress(Exception):
            await self.conn.send("Target.disposeBrowserContext",
                                 {"browserContextId": bctx})


class _CdpPaused:
    """browser_gate.PausedRequest 協定的 CDP 實作。"""

    def __init__(self, mb: ManagedBrowser, sid: str, ev: dict):
        self._mb, self._sid, self._ev = mb, sid, ev
        self.key = (sid, ev["requestId"])
        self.context_id = mb._context_of_session(sid)
        self.url = ev["request"]["url"]
        self.method = ev["request"]["method"]
        self.phase = "per_request"
        self.page_id = None
        self.top_target_id = None
        self.page_capability = None
        self._settled_pending = False

    async def continue_request(self):
        await self._mb.conn.send("Fetch.continueRequest",
                                 {"requestId": self._ev["requestId"]},
                                 session_id=self._sid)

    async def abort_request(self):
        # Chromium 160 實測無 failEarlyRequest；failRequest 為正字。
        await self._mb.conn.send("Fetch.failRequest",
                                 {"requestId": self._ev["requestId"],
                                  "errorReason": "BlockedByClient"},
                                 session_id=self._sid)


def _mkdtemp():
    import tempfile
    return tempfile.mkdtemp(prefix="managed_chrome_")
