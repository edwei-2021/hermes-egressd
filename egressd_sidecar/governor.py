"""Minimal L0.2 UDS client with strict grant and settlement handling.

This module deliberately does not use requests or the repo's egressd_client:
the latter performs HTTP itself. The sidecar needs only the existing JSONL
RPCs: domains, acquire, and complete. A lost acquire reply is uncertain; it is
never retried automatically. Complete may retry with the *same* permit ID.
"""
from __future__ import annotations

import asyncio
import json
import math
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit


class GovernorProtocolError(RuntimeError):
    pass


class AcquireUncertain(GovernorProtocolError):
    """The daemon might have persisted a grant; do not send origin traffic."""


class GovernorDenied(GovernorProtocolError):
    def __init__(self, code: str, retry_after_s=None):
        super().__init__(code)
        self.code, self.retry_after_s = code, retry_after_s


@dataclass(frozen=True)
class Grant:
    permit_id: str
    bucket: str
    lease_s: float
    page_capability: str | None = None


def permit_bucket_ok(granted: str, requested: str) -> bool:
    """permit 桶名配對：邏輯桶名 ∕ 該桶的 dynamic 實例名都算相符。

    #27（12-30）dynamic 出口制：daemon 依實際 IP 立帳，實例名＝`<邏輯桶>@<出口>`
    （例 `bsinyi@local`）。客戶端請求時用邏輯桶名，回包給實例名——逐字比對會把
    正常發證判成 invalid permit → AcquireUncertain → fail-closed（12-31 P0）。
    仍須配對防跨桶錯帳：只准「相等」或「邏輯桶名＋恰好一個非空 @ 段」。
    """
    if granted == requested:
        return True
    if not granted.startswith(requested + "@"):
        return False
    suffix = granted[len(requested) + 1:]
    return bool(suffix) and "@" not in suffix and suffix == suffix.strip()


class UnixGovernor:
    def __init__(self, socket_path: str, rpc_timeout_s: float = 15):
        self.socket_path = socket_path
        self.rpc_timeout_s = rpc_timeout_s

    def _rpc_sync(self, method: str, params: dict, timeout: float) -> dict:
        payload = (json.dumps({"id": 1, "method": method,
                               "params": params}, allow_nan=False) + "\n").encode()
        if len(payload) > 65536:
            raise GovernorProtocolError("request_too_large")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(self.socket_path)
            s.sendall(payload)
            data = bytearray()
            while b"\n" not in data:
                part = s.recv(65536)
                if not part:
                    raise GovernorProtocolError("reply_truncated")
                data.extend(part)
                if len(data) > 1048576:
                    raise GovernorProtocolError("reply_too_large")
        try:
            msg = json.loads(bytes(data).split(b"\n", 1)[0])
            if not isinstance(msg, dict) or msg.get("id") != 1:
                raise ValueError("unexpected RPC id")
            if msg.get("error"):
                err = msg["error"]
                raise GovernorDenied(str(err.get("code", "unknown")),
                                     err.get("retry_after_s"))
            result = msg["result"]
            if not isinstance(result, dict):
                raise ValueError("invalid result")
            return result
        except GovernorDenied:
            raise
        except (ValueError, KeyError, TypeError) as exc:
            raise GovernorProtocolError("malformed_reply") from exc

    async def _rpc(self, method: str, params: dict, timeout: float) -> dict:
        return await asyncio.to_thread(self._rpc_sync, method, params, timeout)

    async def bucket_for(self, url: str) -> str:
        parts = urlsplit(url)
        if (parts.scheme not in {"http", "https"} or not parts.hostname
                or parts.username is not None or parts.password is not None):
            raise GovernorDenied("invalid_url")
        host = parts.hostname.lower().rstrip(".")
        try:
            domains = (await self._rpc("domains", {}, self.rpc_timeout_s))["domains"]
        except (KeyError, TypeError) as exc:
            raise GovernorProtocolError("bad_domains") from exc
        if not isinstance(domains, dict):
            raise GovernorProtocolError("bad_domains")
        if host in domains:
            return str(domains[host])
        choices = [(len(pattern), bucket) for pattern, bucket in domains.items()
                   if isinstance(pattern, str) and pattern.startswith("*.")
                   and (host == pattern[2:] or host.endswith(pattern[1:]))]
        if choices:
            return str(max(choices)[1])
        raise GovernorDenied("no_bucket_map")

    async def page_enabled(self, bucket: str) -> bool:
        state = await self._rpc("state", {"bucket": bucket}, self.rpc_timeout_s)
        pol = state.get("policy")
        if pol is None:
            # #27 B 案：基名查 state 回「逐對視窗」{桶@出口: {...}}（刻意無
            # 匯總列）。unit 是桶的邏輯屬性——各實例同 cfg——取任一實例的
            # policy 判即可。12-31 事故：舊碼只認平鋪回包 → dynamic 桶一律
            # 判未開頁次 → page 模式無聲熄火、全鏈退回 per_request。
            views = [v for v in state.values()
                     if isinstance(v, dict) and isinstance(v.get("policy"), dict)]
            pol = views[0]["policy"] if views else None
        return (pol or {}).get("unit") == "page"

    async def acquire(self, bucket: str, op: str, trace_id: str,
                      timeout_s: float = 0.0,
                      host: str | None = None, *, phase="per_request",
                      page_id=None, context_id=None, top_target_id=None,
                      page_capability=None) -> Grant:
        timeout = max(self.rpc_timeout_s, timeout_s + 10)
        params = {"bucket": bucket, "op": op,
                  "trace_id": trace_id, "timeout_s": timeout_s}
        if host:
            params["host"] = host      # L0-1：daemon 第二道域閘（12-18）
        if phase != "per_request":
            params.update(phase=phase, page_id=page_id, context_id=context_id,
                          top_target_id=top_target_id)
            if page_capability is not None:
                params["page_capability"] = page_capability
        try:
            result = await self._rpc("acquire", params, timeout)
            if "deny" in result:
                deny = result["deny"]
                raise GovernorDenied(str(deny["reason"]), deny.get("retry_after_s"))
            permit = result["permit"]
            pid, bkt, lease = (permit["permit_id"], permit["bucket"],
                               permit["lease_s"])
            if (not isinstance(pid, str) or not pid
                    or not permit_bucket_ok(bkt, bucket) or
                    isinstance(lease, bool) or not isinstance(lease, (int, float)) or
                    not math.isfinite(lease) or lease <= 0):
                raise ValueError("invalid permit")
            capability = permit.get("page_capability")
            if phase == "page_open" and (not isinstance(capability, str)
                                           or not capability):
                raise ValueError("missing page capability")
            return Grant(pid, bkt, float(lease), capability)
        except GovernorDenied:
            raise
        except (OSError, TimeoutError, GovernorProtocolError, ValueError,
                KeyError, TypeError) as exc:
            raise AcquireUncertain("acquire_uncertain") from exc

    async def page_control(self, action: str, *, bucket: str, page_id: str,
                           context_id: str, top_target_id: str,
                           page_capability: str) -> None:
        if action not in ("close", "heartbeat"):
            raise ValueError("invalid page action")
        await self._rpc("page_" + action,
                        {"bucket": bucket, "page_id": page_id,
                         "context_id": context_id,
                         "top_target_id": top_target_id,
                         "page_capability": page_capability},
                        self.rpc_timeout_s)

    async def complete(self, grant: Grant, *, status: int | None = None,
                       error: str | None = None) -> None:
        if (status is None) == (error is None):
            raise ValueError("exactly one of status or error is required")
        if status is not None and (isinstance(status, bool) or
                                   not isinstance(status, int) or
                                   not 100 <= status <= 599):
            raise ValueError("status must be a real HTTP status")
        params = {"permit_id": grant.permit_id,
                  "outcome": {"http_status": status} if status is not None else None,
                  "error": error}
        last_error = None
        for attempt in range(3):
            try:
                await self._rpc("complete", params, self.rpc_timeout_s)
                return
            except (OSError, TimeoutError, GovernorProtocolError) as exc:
                last_error = exc
                if attempt < 2:
                    await asyncio.sleep(0.2 * (attempt + 1))
        raise GovernorProtocolError("complete_unresolved") from last_error
