"""測試基礎設施：假政策、daemon 子程序控制器、本地假 HTTP 站。

原則（呼應合規紅線）：全部流量只打 127.0.0.1 上的本地 fixture server，
測試全程不觸碰任何外部網站。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 本輪測試拉起的所有 daemon proc（跨實例、跨代）：session 結束單點肅清
_LAUNCHED: list = []


@pytest.fixture(scope="session", autouse=True)
def _reap_all_daemons():
    yield
    for pr in _LAUNCHED:
        if pr.poll() is None:
            pr.kill()
            try:
                pr.wait(timeout=5)
            except Exception:
                pass


def base_policy(buckets=None, breaker=None, domains=None, **top):
    p = {
        "version": 1,
        "lease_s": 3.0,
        "breaker": {"window_s": 60, "trip_count": 2,
                    "base_s": 1.0, "max_s": 4.0, "jitter": 0},
        "buckets": {"fixture": {"rate_per_min": 60000, "burst": 100,
                                "concurrency": 8, "daily": 100000}},
        "domains": {"127.0.0.1": "fixture", "localhost": "fixture"},
        # R1（12-17 專家包）：顯式預留 server 容量＝提案 §2 的正確運轉姿態。
        # 否則「未啟用 64/128 起手＋熱啟用 256-waiter 閘」依 SPEC §6.7.2
        # 必須 restart_required（進程撐不住），staged 轉換測試的前置就少了。
        "server": {"max_workers": 280, "max_connections": 640},
    }
    for name, cfg in (buckets or {}).items():
        p["buckets"].setdefault(name, {}).update(cfg)
    p["breaker"].update(breaker or {})
    p["domains"].update(domains or {})
    p.update(top)
    return p


class DaemonCtl:
    """啟動/操作 egressd 子程序；測試一律經此走真實 UDS 協定（端到端）。"""

    def __init__(self, tmp_path, policy=None, policy_text=None,
                 seed=0, lease_s=None, name="d", state_dir=None):
        self.sock = str(tmp_path / f"{name}.sock")
        self.admin_sock = self.sock + ".admin"
        self.policy_file = str(tmp_path / f"{name}.yaml")
        self.audit_file = str(tmp_path / f"{name}.audit.jsonl")
        self.state_dir = state_dir if state_dir is not None else self.sock + ".state.d"
        self._tmp, self._name, self._seed, self._lease = tmp_path, name, seed, lease_s
        text = policy_text if policy_text is not None else yaml.safe_dump(
            policy if policy is not None else base_policy())
        with open(self.policy_file, "w", encoding="utf-8") as f:
            f.write(text)
        args = [sys.executable, "-m", "egressd", "--socket", self.sock,
                "--policy", self.policy_file, "--audit", self.audit_file,
                "--seed", str(seed), "--state-dir", self.state_dir]
        if lease_s is not None:
            args += ["--lease-s", str(lease_s)]
        env = dict(os.environ, PYTHONPATH=REPO)
        self.proc = subprocess.Popen(args, cwd=REPO, env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        # 全域登記：session 結束一律肅清（12-17 教訓：reopen/崩潰系測試跑完
        # 殘留近百個 daemon，各佔 ~30MB RSS；單點收尾涵蓋所有測試檔案）
        _LAUNCHED.append(self.proc)
        if not self._wait():
            err = self.proc.stderr.read().decode(errors="replace")
            raise DaemonDied(self.proc.returncode, err)

    def reopen(self, seed=None):
        """以同一 socket/policy/audit/state 路徑再起一個 daemon（重啟語意）。"""
        # 再起前肅清「同一 state-dir」仍活的舊代（崩潰/優雅路徑沒關乾淨的
        # 在這裡收口；不碰其他測試的併存 daemon）
        for pr in _LAUNCHED:
            if pr.poll() is None and any(
                    str(self.state_dir) in str(a) for a in pr.args):
                pr.kill()
                try:
                    pr.wait(timeout=5)
                except Exception:
                    pass
        with open(self.policy_file, encoding="utf-8") as f:
            text = f.read()
        return DaemonCtl(self._tmp, policy_text=text,
                         seed=self._seed if seed is None else seed,
                         lease_s=self._lease, name=self._name,
                         state_dir=self.state_dir)

    def kill9(self):
        """模擬崩潰：SIGKILL，不走任何清理路徑（H0-02 測試用）。"""
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5)

    def _wait(self, timeout=8):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self.proc.poll() is not None:
                return False
            if os.path.exists(self.sock):
                try:
                    self.rpc("health")
                    return True
                except Exception:
                    pass
            time.sleep(0.05)
        return False

    # --- RPC ---
    def rpc(self, method, params=None, timeout=15, admin=None):
        # 管理面方法自動走 admin socket（除非明確指定 admin=False）
        admin_only = method in {"breaker_reset", "shutdown", "policy_get",
                                "daily_override"}
        path = self.admin_sock if (admin if admin is not None
                                   else admin_only) else self.sock
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(path)
            s.sendall((json.dumps({"id": 1, "method": method,
                                   "params": params or {}}) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n"):
                c = s.recv(65536)
                if not c:
                    break
                buf += c
        finally:
            s.close()
        return json.loads(buf.decode("utf-8"))

    def raw(self, line: bytes) -> dict:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(10)
        try:
            s.connect(self.sock)
            s.sendall(line)
            buf = b""
            while not buf.endswith(b"\n"):
                c = s.recv(65536)
                if not c:
                    break
                buf += c
        finally:
            s.close()
        return json.loads(buf.decode("utf-8"))

    def result(self, method, params=None):
        r = self.rpc(method, params)
        assert "result" in r, f"{method} 預期 result，得到 {r}"
        return r["result"]

    def error(self, method, params=None):
        r = self.rpc(method, params)
        assert "error" in r, f"{method} 預期 error，得到 {r}"
        return r["error"]

    # --- 常用操作 ---
    def acquire(self, bucket="fixture", op="test", **kw):
        return self.result("acquire", {"bucket": bucket, "op": op, **kw})

    def permit(self, bucket="fixture", **kw):
        """取得許可證 id（acquire 成功時）。"""
        r = self.acquire(bucket=bucket, **kw)
        assert "permit" in r, r
        return r["permit"]["permit_id"]

    def complete(self, permit_id, http_status=200, **outcome_kw):
        return self.result("complete", {
            "permit_id": permit_id,
            "outcome": dict({"http_status": http_status}, **outcome_kw)})

    # --- 稽核 ---
    def audit(self):
        out = []
        if os.path.exists(self.audit_file):
            with open(self.audit_file, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        out.append(json.loads(line))
        return out

    def events(self):
        return [r["event"] for r in self.audit()]

    def wait_for_event(self, event, timeout=5):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if event in self.events():
                return True
            time.sleep(0.05)
        raise AssertionError(f"稽核未出現事件 {event}，現有：{self.events()}")

    def rewrite_policy(self, policy_dict):
        with open(self.policy_file, "w", encoding="utf-8") as f:
            yaml.safe_dump(policy_dict, f)

    def stop(self):
        if self.proc.poll() is None:
            try:
                self.rpc("shutdown")
            except Exception:
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


class DaemonDied(Exception):
    def __init__(self, code, stderr):
        super().__init__(f"daemon 啟動即退出 rc={code}\n{stderr}")
        self.code, self.stderr = code, stderr


@pytest.fixture
def daemon_factory(tmp_path):
    made = []
    def make(**kw):
        kw.setdefault("name", f"d{len(made)}")
        d = DaemonCtl(tmp_path, **kw)
        made.append(d)
        return d
    yield make
    for d in made:
        d.stop()


@pytest.fixture
def daemon(daemon_factory):
    return daemon_factory()


# ---------------- 本地假 HTTP 站 ----------------

class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _count(self):
        key = self.path.split("?")[0]
        with self.server.hits_lock:
            self.server.hits[key] = self.server.hits.get(key, 0) + 1

    def _send(self, code, body=b""):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        self._count()
        p = self.path
        if p.startswith("/ok") or p.startswith("/slow"):
            if p.startswith("/slow"):
                time.sleep(0.4)
            body = json.dumps({"ok": True, "headers": {
                k.lower(): v for k, v in self.headers.items()}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif p.startswith("/429"):
            self.send_response(429)
            self.send_header("Retry-After", "7")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif p.startswith("/503"):
            self._send(503)
        elif p.startswith("/404"):
            self._send(404)
        elif p.startswith("/boom"):
            self.close_connection = True
            self.connection.close()   # 不回應直接斷線 → 客戶端連線例外
        else:
            self._send(418)

    do_POST = do_GET


@pytest.fixture(scope="session")
def fixture_http():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
    srv.hits = {}
    srv.hits_lock = threading.Lock()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()   # T1（12-17 覆核）：雙關，留 listening socket 會佔端口


@pytest.fixture
def site(fixture_http):
    """每個測試獨立的計數器＋URL 產生器。"""
    fixture_http.hits.clear()
    port = fixture_http.server_address[1]
    class Site:
        def url(self, path):
            return f"http://127.0.0.1:{port}{path}"
        def hits(self, path):
            with fixture_http.hits_lock:
                return fixture_http.hits.get(path, 0)
    return Site()
