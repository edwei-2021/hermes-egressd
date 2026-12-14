"""被認可客戶端（sanctioned client）：唯一准用的抓取入口。

鐵律：先領證（acquire）→ 才准發真實請求 → 必歸證（complete，含例外路徑）。
 deny 一律抛型別化例外，絕不靜默繞過：
    EgressRetryAfter  rate_exhausted / no_slot
    EgressBlocked     breaker_open（熔斷中）
    EgressBudget      daily_budget（當日預算用盡）
    EgressPolicy      政策層拒絕（未知桶/無域名映射/協議錯誤）

注意：本客戶端會讀取完整 response body（bytes 需回報給歸證），
呼叫端拿到的 requests.Response.content 已就緒。
"""
from __future__ import annotations

import json
import socket
import sys
import time
from urllib.parse import urlparse, urljoin

import requests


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


_DENY_MAP = {"rate_exhausted": EgressRetryAfter, "no_slot": EgressRetryAfter,
             "breaker_open": EgressBlocked, "daily_budget": EgressBudget}


class EgressClient:
    def __init__(self, socket_path: str, default_trace_id: str | None = None,
                 infer_bucket: bool = True, session: requests.Session | None = None,
                 rpc_timeout_s: float = 30.0):
        self.socket_path = socket_path
        self.default_trace_id = default_trace_id
        self.auto_bucket = infer_bucket
        self.session = session or requests.Session()
        self.rpc_timeout_s = rpc_timeout_s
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
        finally:
            s.close()
        msg = json.loads(buf.decode("utf-8"))
        if "error" in msg:
            e = msg["error"]
            raise EgressPolicy(e.get("code", "?"), e.get("message", "?"))
        return msg["result"]

    def _load_domains(self):
        # 每次都向 daemon 取最新域名冊（政策熱重載即時生效，H0-03；走資料面 domains 方法）
        return self._rpc("domains", {})["domains"]

    def infer_bucket(self, url: str) -> str:
        host = (urlparse(url).hostname or "").lower()
        domains = self._load_domains()
        if host in domains:
            return domains[host]
        best = None
        for pattern, bucket in domains.items():
            if pattern.startswith("*."):
                suf = pattern[2:]
                if host.endswith("." + suf) or host == suf:
                    if best is None or len(suf) > len(best[0]):
                        best = (suf, bucket)
        if best:
            return best[1]
        raise EgressPolicy("no_bucket_map", f"{host!r} 不在域名冊，拒絕發出請求")

    # ---------- 主流程 ----------
    MAX_REDIRECTS = 5

    def request(self, method: str, url: str, bucket: str | None = None,
                op: str | None = None, timeout_s: float = 0.0,
                trace_id: str | None = None, **kwargs) -> requests.Response:
        # 域名綁定驗證：明示 bucket 也不能繞過域名冊（H0-03）
        if bucket is not None and self.auto_bucket:
            mapped = self.infer_bucket(url)
            if mapped != bucket:
                raise EgressPolicy("bucket_mismatch",
                                   f"域名冊把 {url!r} 映射到桶 {mapped!r}，"
                                   f"與明示 bucket={bucket!r} 不符")
        elif bucket is None:
            if not self.auto_bucket:
                raise EgressPolicy("no_bucket", "infer_bucket=False 時必須明示 bucket")
            bucket = self.infer_bucket(url)
        op = op or method.lower()
        tid = trace_id or self.default_trace_id
        kwargs.pop("allow_redirects", None)     # 重定向一律由本客戶端逐跳掌控
        rpc_to = max(self.rpc_timeout_s, timeout_s + 10.0)   # RPC 不得比請求先逾時（H1-04）
        hops = 0
        while True:
            # 每一跳都用「當下 URL」重新定桶→領證；未註冊的主機發不出請求
            hop_bucket = self.infer_bucket(url) if self.auto_bucket else bucket
            res = self._rpc("acquire", {"bucket": hop_bucket, "op": op,
                                        "timeout_s": timeout_s, "trace_id": tid},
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
                                           "error": type(e).__name__}, timeout=rpc_to)
                except Exception as ce:   # 歸證也失敗：留痕，但原網路例外仍是主例外
                    print(f"[egressd_client] complete 失敗 permit={permit_id}: "
                          f"{ce}（原例外 {e!r}）", file=sys.stderr)
                raise
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            try:
                self._rpc("complete", {
                    "permit_id": permit_id,
                    "outcome": {"http_status": resp.status_code,
                                "latency_ms": round(elapsed_ms, 1),
                                "bytes": len(body)},
                    "error": None}, timeout=rpc_to)
            except Exception as ce:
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

    def _complete_quietly(self, permit_id, outcome, error=None):
        try:
            self._rpc("complete", {"permit_id": permit_id,
                                   "outcome": outcome, "error": error})
        except Exception as e:  # daemon 失聯：記錄後繼續，不掩蓋原始例外
            print(f"[egressd_client] complete 失敗 permit={permit_id}: {e}", file=sys.stderr)

    def get(self, url, **kw):  return self.request("GET", url, **kw)
    def post(self, url, **kw): return self.request("POST", url, **kw)

    def state(self, bucket=None):   return self._rpc("state", {"bucket": bucket})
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

    def breaker_reset(self, bucket: str, reason: str):
        return self._rpc("breaker_reset", {"bucket": bucket, "reason": reason})

    def policy_get(self):
        return self._rpc("policy_get", {})

    def health(self):
        return self._rpc("health", {})

    def shutdown(self):
        return self._rpc("shutdown", {})
