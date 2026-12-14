"""UDS JSON-RPC 伺服器：newline-delimited JSON。

請求： {"id":1,"method":"acquire","params":{...}}\n
應答： {"id":1,"result":{...}}\n        或
       {"id":1,"error":{"class":...,"code":...,"message":...}}\n

方法白名單分兩面（H1-03）：
  資料面 socket 0660：acquire / complete / state / domains / health
  管理面 socket 0600：breaker_reset / shutdown / policy_get / health
（协议外一律 DENY_POLICY；在另一面的方法回 method_not_allowed。）
"""
from __future__ import annotations

import json
import os
import socketserver
import threading

from .core import RpcError

DATA_METHODS = {"acquire", "complete", "state", "domains", "health"}
ADMIN_METHODS = {"breaker_reset", "shutdown", "policy_get", "health"}
KNOWN_METHODS = DATA_METHODS | ADMIN_METHODS


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        for line in self.rfile:
            resp = self.server.dispatch_line(line)
            self.wfile.write(resp)

    def handle_one_request(self):  # 斷線優雅收尾
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError):
            self.close_connection = True


class EgressdServer(socketserver.ThreadingUnixStreamServer):
    allow_reuse_address = True
    daemon_threads = True
    # 監聽佇列：socketserver 預設 5——實測 16 個同時 connect 即 EAGAIN（外部
    # 合規包 hermes-l0-conformance 打出來）。本 server 是 threading-accept，
    # 秒速清佇列，128 只涵蓋「瞬時一起敲門」的呼叫端突發（L4 平行 worker 上限
    # 數十倍的安全餘裕；Linux somaxconn 預設 ≥128，再多也只是丟 SYN 重傳）。
    request_queue_size = 128

    def __init__(self, path: str, governor, methods=DATA_METHODS, mode=0o660):
        if os.path.exists(path):
            os.unlink(path)
        super().__init__(path, Handler)
        os.chmod(path, mode)
        self.governor = governor
        self.methods = set(methods)
        self._lock = threading.Lock()

    def dispatch_line(self, line: bytes) -> bytes:
        try:
            req = json.loads(line.decode("utf-8"))
            rid = req.get("id")
            method = req.get("method")
            params = req.get("params", {}) or {}
            if not isinstance(params, dict):
                raise RpcError("DENY_POLICY", "bad_params", "params 需為映射")
            result = self._call(method, params)
            return (json.dumps({"id": rid, "result": result}, ensure_ascii=False) + "\n").encode()
        except RpcError as e:
            return (json.dumps({"id": locals().get("rid"), "error": e.to_dict()}) + "\n").encode()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return (json.dumps({"id": None, "error": {"class": "DENY_POLICY",
                    "code": "bad_json", "message": "非合法 JSON 行"}}) + "\n").encode()
        except Exception as e:  # 任何未預料錯誤：回錯＋留痕，絕不讓連線無聲死掉
            import sys, traceback
            print(f"dispatch internal error: {traceback.format_exc()}",
                  file=sys.stderr, flush=True)
            return (json.dumps({"id": locals().get("rid"), "error": {
                "class": "DENY_POLICY", "code": "internal",
                "message": f"内部控制錯誤 {type(e).__name__}"}}) + "\n").encode()

    def _call(self, method, params):
        g = self.governor
        if method not in self.methods:
            if method in KNOWN_METHODS:
                raise RpcError("DENY_POLICY", "method_not_allowed",
                               f"方法 {method!r} 不在本 socket 權限面")
            raise RpcError("DENY_POLICY", "unknown_method", f"無此方法 {method!r}")
        if method == "acquire":
            return g.acquire(params.get("bucket"), params.get("op"),
                             params.get("timeout_s", 0.0), params.get("trace_id"))
        if method == "complete":
            return g.complete(params.get("permit_id"), params.get("outcome"),
                              params.get("error"))
        if method == "state":
            return g.state_snapshot(params.get("bucket"))
        if method == "domains":
            return g.domains_map()
        if method == "breaker_reset":
            return g.breaker_reset(params.get("bucket"), params.get("reason"))
        if method == "policy_get":
            return g.policy_get()
        if method == "health":
            return g.health()
        if method == "shutdown":
            g.shutdown()
            threading.Thread(target=self._exit, daemon=True).start()
            return {"ok": True}
        raise RpcError("DENY_POLICY", "unknown_method", f"無此方法 {method!r}")

    def _exit(self):
        import time
        time.sleep(0.15)
        os._exit(0)
