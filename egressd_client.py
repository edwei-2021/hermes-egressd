"""被認可客戶端（sanctioned client）：唯一准用的抓取入口。

鐵律：先領證（acquire）→ 才准發真實請求 → 必歸證（complete，含例外路徑）。
 deny 一律抛型別化例外，絕不靜默繞過：
    EgressRetryAfter  rate_exhausted / no_slot
    EgressBlocked     breaker_open（熔斷中）
    EgressBudget      daily_budget（當日預算用盡）
    EgressPolicy      政策層拒絕（未知桶/無域名映射/協議錯誤）
 l0.2（SPEC §6.7.8）：acquire 傳輸層失敗∕回包遺失→EgressAcquireUncertain
 ——本客戶端**絕不自動重試 acquire**、無證絕不發 HTTP；應用層如需顯式
 重試，必須自行文件化「可能多扣一張∕一條租約」（acquire 無冪等鍵）；
 complete 屬冪等結帳，同 permit_id 可安全重試（本客戶端極力重試 3 次）。

注意：本客戶端會讀取完整 response body（bytes 需回報給歸證），
呼叫端拿到的 requests.Response.content 已就緒。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
from urllib.parse import urlparse, urljoin

import requests

from egressd.policy import (host_to_ascii,   # 域名正規化單一來源（SPEC §5）
                            AUDIT_URL_CAP)    # 稽核 URL 截斷同一顆常數


class EgressError(Exception):
    class_ = "RETRY_AFTER"
    def __init__(self, code, message, retry_after_s=None):
        super().__init__(message)
        self.code = code
        self.retry_after_s = retry_after_s


class EgressRetryAfter(EgressError): class_ = "RETRY_AFTER"
class EgressBlocked(EgressError):     class_ = "BLOCKED"
class EgressBudget(EgressError):      class_ = "BLOCKED"
class EgressPolicy(EgressError):      class_ = "DENY_POLICY"


class EgressComplete(EgressError):
    """成功請求後的歸證（complete）失敗＝治理事件，不得靜默（H1-04）。"""
    class_ = "DENY_POLICY"


# l0.2 拒證映射（SPEC §6.7.3＋§6.7.8 增補）：第一命中即回
_DENY_MAP = {
    "rate_exhausted": EgressRetryAfter, "no_slot": EgressRetryAfter,
    "global_rate_exhausted": EgressRetryAfter, "queued_ahead": EgressRetryAfter,
    "queue_full": EgressRetryAfter, "wait_timeout": EgressRetryAfter,
    "gate_disabled": EgressRetryAfter, "daemon_shutdown": EgressRetryAfter,
    "server_overloaded": EgressRetryAfter,
    "breaker_open": EgressBlocked, "bucket_removed": EgressBlocked,
    "state_unavailable": EgressBlocked,
    "daily_budget": EgressBudget,
    "unknown_bucket": EgressPolicy,
}
# 協定錯誤（JSON-RPC error 幀）映射：未列者維持 EgressPolicy
_ERR_MAP = {"server_overloaded": EgressRetryAfter,
            "state_unavailable": EgressBlocked}


class EgressAcquireUncertain(EgressError):
    """acquire 傳輸層失敗∕回包遺失＝結果未確定（SPEC §6.7.8 第五類）。

    領證請求可能已在 daemon 成交。鐵律：絕不自動重試 acquire、無證絕不
    發 HTTP；應用層如需顯式重試，必須文件化「可能多扣一張∕一條租約」
    （H1 範圍 acquire 無冪等鍵）。"""
    class_ = "UNCERTAIN"


class EgressClient:
    def __init__(self, socket_path: str, default_trace_id: str | None = None,
                 infer_bucket: bool = True, session: requests.Session | None = None,
                 rpc_timeout_s: float = 30.0,
                 egress: str | None = None):
        # `egress`（出口維度 B 案）：本進程實際出口（local/float）；缺席讀環境
        # 變數 HERMES_EGRESS（出口綁定器部署層注入——它知道本進程走哪條路）。
        # 只對政策宣告了 egresses 的桶有意義：未宣告→落清單首位；非法→拒絕。
        self.socket_path = socket_path
        self.default_trace_id = default_trace_id
        self.auto_bucket = infer_bucket
        self.session = session or requests.Session()
        self.rpc_timeout_s = rpc_timeout_s
        self.egress = egress or (os.environ.get("HERMES_EGRESS") or None)
        self._domains = None

    # ---------- RPC ----------
    def _rpc(self, method: str, params: dict, timeout: float | None = None):
        payload = (json.dumps({"id": 1, "method": method, "params": params}) + "\n").encode()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout if timeout is not None else self.rpc_timeout_s)
        try:
            s.connect(self.socket_path)
            s.sendall(payload)
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    raise EgressPolicy("conn_closed", "daemon 提前關閉連線")
                buf += chunk
        except (OSError, EgressPolicy) as e:
            # acquire 的傳輸層失敗∕回包遺失＝結果未確定：不重試、不發 HTTP
            if method == "acquire":
                raise EgressAcquireUncertain(
                    "acquire_uncertain",
                    f"領證結果未確定（daemon 可能已成交）：{e}") from e
            raise
        finally:
            s.close()
        try:
            msg = json.loads(buf.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            if method == "acquire":
                raise EgressAcquireUncertain(
                    "acquire_uncertain", f"領證回包無法解讀：{e}") from e
            raise
        if "error" in msg:
            e = msg["error"]
            cls = _ERR_MAP.get(e.get("code"), EgressPolicy)
            raise cls(e.get("code", "?"), e.get("message", "?"),
                      e.get("retry_after_s"))
        return msg["result"]

    def _load_domains(self):
        # 每次都向 daemon 取最新域名冊（政策熱重載即時生效，H0-03；走資料面 domains 方法）
        return self._rpc("domains", {})["domains"]

    @staticmethod
    def _match(domains: dict, host: str):
        if host in domains:
            return domains[host]
        best = None
        for pattern, bucket in domains.items():
            if pattern.startswith("*."):
                suf = pattern[2:]
                if host.endswith("." + suf) or host == suf:
                    if best is None or len(suf) > len(best[0]):
                        best = (suf, bucket)
        return best[1] if best else None

    def infer_bucket(self, url: str) -> str:
        raw = urlparse(url).hostname or ""
        host = host_to_ascii(raw)      # 與 daemon 登記端同一正規化（SPEC §5）
        domains = self._load_domains()
        mapped = self._match(domains, host) if host is not None else None
        if mapped is None:
            raise EgressPolicy("no_bucket_map", f"{raw!r} 不在域名冊，拒絕發出請求")
        return mapped

    def _gate(self, url: str, bucket: str | None) -> tuple[str, str]:
        """L0-1 嚴格域閘（12-18 外部覆核）：只要域名冊非空，host 必須在冊
        且與桶相符——`infer_bucket=False` 不再能繞過域名冊，它只表示
        「不代为推桶」。空域名冊＝政策無域限制（H1 一致性 fixtures 語意），
        明示 bucket 通行。域名冊讀不成＝無法確認域：零位元組發出，
        fail-closed 掛 UNCERTAIN（§6.7.8 同族，寧可不做，不可越界）。
        回 (桶, host)；host 一律隨 acquire 送 daemon 做第二道閘。"""
        raw = urlparse(url).hostname or ""
        host = host_to_ascii(raw)     # 與 daemon 登記端同一正規化（SPEC §5）
        if bucket is None and not self.auto_bucket:
            raise EgressPolicy("no_bucket", "infer_bucket=False 時必須明示 bucket")
        try:
            domains = self._load_domains()
        except (OSError, EgressPolicy) as e:
            raise EgressAcquireUncertain(
                "acquire_uncertain",
                f"域名冊查驗未完成，不得發出請求：{e}") from e
        mapped = self._match(domains, host) if host is not None else None
        if host is None:
            raise EgressPolicy("no_bucket_map", f"{raw!r} 無法正規化，拒絕發出請求")
        if bucket is None:
            if mapped is None:
                raise EgressPolicy("no_bucket_map", f"{host!r} 不在域名冊，拒絕發出請求")
            return mapped, host
        if domains:
            if mapped is None:
                raise EgressPolicy("no_bucket_map",
                                   f"{host!r} 不在域名冊，拒絕發出請求")
            if mapped != bucket:
                raise EgressPolicy("bucket_mismatch",
                                   f"域名冊把 {host!r} 映射到桶 {mapped!r}，"
                                   f"與明示 bucket={bucket!r} 不符")
        return bucket, host

    # ---------- 主流程 ----------
    MAX_REDIRECTS = 5

    def request(self, method: str, url: str, bucket: str | None = None,
                op: str | None = None, timeout_s: float = 0.0,
                trace_id: str | None = None, **kwargs) -> requests.Response:
        # 域名綁定驗證（L0-1 起為嚴格域閘）：明示 bucket 也不能繞過域名冊；
        # 每一跳都重新過閘（見迴圈），未註冊主機零位元組發出
        bucket, _ = self._gate(url, bucket)
        op = op or method.lower()
        tid = trace_id or self.default_trace_id
        kwargs.pop("allow_redirects", None)     # 重定向一律由本客戶端逐跳掌控
        # 12-20 實測漏洞：真站 TCP 連上但不回包 → requests 無限等 → 呼叫端
        # 死鎖＋permit 掛到 lease 逾期（受保護桶被誤記 violations）。預設
        # (connect 10s, read 60s)；呼叫端可明示覆蓋 read，但不得為無限。
        t = kwargs.get("timeout")
        if t is None:
            kwargs["timeout"] = (10.0, 60.0)
        elif isinstance(t, (int, float)):
            kwargs["timeout"] = (10.0, float(t))
        rpc_to = max(self.rpc_timeout_s, timeout_s + 10.0)   # RPC 不得比請求先逾時（H1-04）
        hops = 0
        while True:
            # 每一跳用「當下 URL」重新過閘→領證（明示桶時仍驗域，不自動推桶）
            hop_bucket, hop_host = self._gate(
                url, None if self.auto_bucket else bucket)
            res = self._rpc("acquire", {"bucket": hop_bucket, "op": op,
                                        "timeout_s": timeout_s, "trace_id": tid,
                                        "host": hop_host,
                                        "egress": self.egress},
                            timeout=rpc_to)
            if "deny" in res:
                d = res["deny"]
                cls = _DENY_MAP.get(d["reason"], EgressBlocked)
                raise cls(d["reason"], f"egressd deny: {d['reason']}", d.get("retry_after_s"))
            permit_id = res["permit"]["permit_id"]
            t0 = time.perf_counter()
            try:
                resp = self.session.request(method, url, allow_redirects=False, **kwargs)
                body = resp.content   # 讀盡 body；讀取中途例外也要歸證（H0-03）
            except Exception as e:
                try:
                    self._rpc("complete", {"permit_id": permit_id, "outcome": None,
                                           "error": type(e).__name__,
                                           "url": url[:AUDIT_URL_CAP]},
                              timeout=rpc_to)
                except Exception as ce:   # 歸證也失敗：留痕，但原網路例外仍是主例外
                    print(f"[egressd_client] complete 失敗 permit={permit_id}: "
                          f"{ce}（原例外 {e!r}）", file=sys.stderr)
                raise
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            outcome = {"http_status": resp.status_code,
                       "latency_ms": round(elapsed_ms, 1),
                       "bytes": len(body)}
            # complete 同 permit_id 可安全重試（SPEC §6.7.8）：先極力歸證
            ce = None
            for attempt in range(3):
                try:
                    self._rpc("complete", {"permit_id": permit_id,
                                           "outcome": outcome, "error": None,
                                           "url": url[:AUDIT_URL_CAP],
                                           "location": (resp.headers.get("location")
                                                        or "")[:AUDIT_URL_CAP]
                                           or None},
                              timeout=rpc_to)
                    ce = None
                    break
                except Exception as err:
                    ce = err
                    time.sleep(0.2 * (attempt + 1))
            if ce is not None:
                raise EgressComplete("complete_failed",
                                     f"permit {permit_id} 歸證失敗：{ce}") from ce
            if resp.is_redirect and "location" in resp.headers:
                hops += 1
                if hops > self.MAX_REDIRECTS:
                    raise EgressPolicy("too_many_redirects",
                                       f"重定向超過 {self.MAX_REDIRECTS} 跳")
                url = urljoin(url, resp.headers["location"])
                continue              # 下一跳重新定桶、重新領證，才准發出
            return resp

    def _complete_quietly(self, permit_id, outcome, error=None, url=None):
        try:
            self._rpc("complete", {"permit_id": permit_id,
                                   "outcome": outcome, "error": error,
                                   "url": (url or "")[:AUDIT_URL_CAP] or None})
        except Exception as e:  # daemon 失聯：記錄後繼續，不掩蓋原始例外
            print(f"[egressd_client] complete 失敗 permit={permit_id}: {e}", file=sys.stderr)

    def get(self, url, **kw):  return self.request("GET", url, **kw)
    def post(self, url, **kw): return self.request("POST", url, **kw)

    def state(self, bucket=None):   return self._rpc("state", {"bucket": bucket})
    def gate_state(self):           return self._rpc("gate_state", {})
    def health(self):               return self._rpc("health", {})
    def close(self):                self.session.close()


class EgressAdminClient:
    """管理面客戶端（socket 0600）：breaker_reset / policy_get / shutdown。"""

    def __init__(self, socket_path: str, timeout: float = 15.0):
        self.socket_path = socket_path
        self.timeout = timeout

    def _rpc(self, method: str, params: dict):
        payload = (json.dumps({"id": 1, "method": method, "params": params}) + "\n").encode()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            s.connect(self.socket_path)
            s.sendall(payload)
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    raise EgressPolicy("conn_closed", "daemon 提前關閉連線")
                buf += chunk
        finally:
            s.close()
        msg = json.loads(buf.decode("utf-8"))
        if "error" in msg:
            e = msg["error"]
            raise EgressPolicy(e.get("code", "?"), e.get("message", "?"))
        return msg["result"]

    def breaker_reset(self, bucket: str, reason: str,
                      egress: str | None = None):
        params = {"bucket": bucket, "reason": reason}
        if egress is not None:
            params["egress"] = egress
        return self._rpc("breaker_reset", params)

    def daily_override(self, bucket: str | None = None,
                       extra_daily: int | None = None,
                       until: str | None = None,
                       reason: str | None = None, disable: bool = False):
        """人工放額（SPEC §4.8）：只抬日額閘、到期自動失效；
        disable=True 收回。非法參數回 POLICY_ERROR/override_invalid。"""
        params: dict = {"disable": disable}
        if bucket is not None:
            params["bucket"] = bucket
        if extra_daily is not None:
            params["extra_daily"] = extra_daily
        if until is not None:
            params["until"] = until
        if reason is not None:
            params["reason"] = reason
        return self._rpc("daily_override", params)

    def policy_get(self):
        return self._rpc("policy_get", {})

    def health(self):
        return self._rpc("health", {})

    def shutdown(self):
        return self._rpc("shutdown", {})
