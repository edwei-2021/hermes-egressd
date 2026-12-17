"""G12（提案 §12）真客戶端端到端：success/error/429 三態歸證＋熔斷回歸。

僅打 127.0.0.1 本地假站（合規紅線：零外部站點）。逐跳領證／重定向／未註冊
主機零 HTTP／body 錯誤歸證已由 test_client_redirect 覆蓋，此處補三態與熔斷。
"""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from egressd_client import EgressAdminClient, EgressBlocked, EgressClient
from conftest import base_policy

HITS = {"ok": 0, "err": 0, "rate": 0}


class App(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        code, tag = {"ok": (200, "ok"), "err": (500, "err"),
                     "rate": (429, "rate")}[self.path[1:]]
        HITS[tag] += 1
        body = b"x"
        self.send_response(code)
        if code == 429:
            self.send_header("Retry-After", "7")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def app():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), App)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def g12d(daemon_factory, app):
    return daemon_factory(policy=base_policy(
        buckets={"bA": {"rate_per_min": 60000, "burst": 50}},
        domains={"127.0.0.1": "bA"}))


def _reset():
    for k in HITS:
        HITS[k] = 0


def test_success_error_429_each_completes(g12d, app):
    """三態都要 complete：計數 acquired==completed，槽位全還。"""
    _reset()
    d = g12d
    c = EgressClient(d.sock)
    r = c.get(f"http://127.0.0.1:{app}/ok")
    assert r.status_code == 200
    r = c.get(f"http://127.0.0.1:{app}/err")
    assert r.status_code == 500          # 5xx 照回呼端自行判斷，證已歸還
    st = d.result("state", {"bucket": "bA"})
    assert st["counters"]["acquired"] == 2
    assert st["counters"]["completed"] == 2
    assert st["concurrency"]["in_use"] == 0
    c.close()


def test_429_completes_and_counts_http429(g12d, app):
    """429：不重試、證歸還、HTTP 429 計數、Retry-After 供熔斷。"""
    _reset()
    d = g12d
    c = EgressClient(d.sock)
    r = c.get(f"http://127.0.0.1:{app}/rate")
    assert r.status_code == 429
    assert HITS["rate"] == 1                     # 客戶端絕不自動重試
    st = d.result("state", {"bucket": "bA"})
    assert st["counters"]["completed"] == 1
    assert st["concurrency"]["in_use"] == 0
    c.close()


def test_429_streak_trips_breaker_then_zero_http(g12d, app):
    """連續 429（trip_count=2）熔斷：後續請求零 HTTP、零領證、EgressBlocked。"""
    _reset()
    d = g12d
    c = EgressClient(d.sock)
    c.get(f"http://127.0.0.1:{app}/rate")
    c.get(f"http://127.0.0.1:{app}/rate")        # 第 2 次 429 → 熔斷
    d.wait_for_event("breaker_open")
    with pytest.raises(EgressBlocked):
        c.get(f"http://127.0.0.1:{app}/ok")
    assert HITS["ok"] == 0                       # 熔斷中不許碰網站
    st = d.result("state", {"bucket": "bA"})
    assert st["breaker"]["level"] >= 1
    c.close()


def test_breaker_manual_reset_restores_traffic(g12d, app):
    """人工 reset（管理面）後流量恢復：熔斷回归綠。"""
    _reset()
    d = g12d
    c = EgressClient(d.sock)
    c.get(f"http://127.0.0.1:{app}/rate")
    c.get(f"http://127.0.0.1:{app}/rate")
    d.wait_for_event("breaker_open")
    adm = EgressAdminClient(d.admin_sock)   # 管理面走 admin socket
    adm.breaker_reset("bA", reason="g12-regression")
    r = c.get(f"http://127.0.0.1:{app}/ok")      # 恢復
    assert r.status_code == 200
    assert HITS["ok"] == 1
    st = d.result("state", {"bucket": "bA"})
    assert st["breaker"]["level"] == 0
    c.close()
