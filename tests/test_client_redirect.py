"""H0-03 / H1-04 回歸：重定向逐跳領證、明示桶綁定、歸證失敗必拋。

兩個本地假站（嚴禁打外部網站）：
  A = http://127.0.0.1:P1   域名冊 → bucketA
  B = http://localhost:P2   域名冊 → bucketB
"""
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from egressd_client import EgressClient, EgressComplete, EgressPolicy
from conftest import base_policy

HITS = {"A": 0, "B": 0}


class AppA(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        HITS["A"] += 1
        u = urlparse(self.path)
        if u.path == "/redir":
            loc = parse_qs(u.query)["to"][0]
            self.send_response(302)
            self.send_header("Location", loc)
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif u.path == "/shortlie":   # 說 Content-Length: 50，只給 10 bytes 就關線
            self.send_response(200)
            self.send_header("Content-Length", "50")
            self.end_headers()
            self.wfile.write(b"0123456789")
        else:
            body = b"a-ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


class AppB(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        HITS["B"] += 1
        body = b"b-ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def apps():
    a = ThreadingHTTPServer(("127.0.0.1", 0), AppA)
    b = ThreadingHTTPServer(("127.0.0.1", 0), AppB)
    ts = [threading.Thread(target=s.serve_forever, daemon=True) for s in (a, b)]
    for t in ts:
        t.start()
    yield a.server_address[1], b.server_address[1]
    for s in (a, b):
        s.shutdown()
        s.server_close()


@pytest.fixture
def two_bucket_daemon(daemon_factory, apps):
    p1, p2 = apps
    d = daemon_factory(policy=base_policy(
        buckets={"bA": {"rate_per_min": 60000, "burst": 50},
                 "bB": {"rate_per_min": 60000, "burst": 50}},
        domains={"127.0.0.1": "bA", "localhost": "bB"}))
    return d


def _reset_hits():
    HITS["A"] = HITS["B"] = 0


def test_redirect_between_buckets_needs_permit_each_hop(two_bucket_daemon, apps):
    """A→B 重定向：A 消費一張證（302 歸證）、B 再領一張證（200 歸證）。"""
    _reset_hits()
    p1, p2 = apps
    d = two_bucket_daemon
    c = EgressClient(d.sock)
    r = c.get(f"http://127.0.0.1:{p1}/redir?to=http%3A%2F%2Flocalhost%3A{p2}%2Fok")
    assert r.status_code == 200 and r.content == b"b-ok"
    sa = d.result("state", {"bucket": "bA"})["counters"]
    sb = d.result("state", {"bucket": "bB"})["counters"]
    assert sa["acquired"] == 1 and sa["completed"] == 1
    assert sb["acquired"] == 1 and sb["completed"] == 1
    c.close()


def test_redirect_to_unregistered_host_sends_no_request(two_bucket_daemon, apps):
    """重導到未註冊主機：第二跳之前就擋下，B 站一併不許被碰到。"""
    _reset_hits()
    p1, p2 = apps
    d = two_bucket_daemon
    c = EgressClient(d.sock)
    with pytest.raises(EgressPolicy):
        c.get(f"http://127.0.0.1:{p1}/redir?to=http%3A%2F%2F127.0.0.9%3A{p2}%2Fok")
    assert HITS["A"] == 1 and HITS["B"] == 0
    # 第一跳的 302 仍須歸證（不留幽靈槽位）
    assert d.result("state", {"bucket": "bA"})["counters"]["completed"] == 1
    c.close()


def test_explicit_wrong_bucket_rejected_without_request(two_bucket_daemon, apps):
    """明示 bucket 與域名冊不符：直接拒，不發請求、不領證。"""
    _reset_hits()
    p1, _ = apps
    d = two_bucket_daemon
    c = EgressClient(d.sock)
    with pytest.raises(EgressPolicy) as ei:
        c.get(f"http://127.0.0.1:{p1}/ok", bucket="bB")
    assert ei.value.code == "bucket_mismatch"
    assert HITS["A"] == 0
    assert d.result("state", {"bucket": "bA"})["counters"]["acquired"] == 0
    c.close()


def test_body_read_error_completes_permit(two_bucket_daemon, apps):
    """body 讀取中途失敗（伺服器撒謊截斷）：例外照拋，證必須歸還並記 error。"""
    _reset_hits()
    p1, _ = apps
    d = two_bucket_daemon
    c = EgressClient(d.sock)
    with pytest.raises(requests.RequestException):
        c.get(f"http://127.0.0.1:{p1}/shortlie")
    st = d.result("state", {"bucket": "bA"})
    assert st["counters"]["acquired"] == 1
    assert st["counters"]["errors"] == 1
    assert st["concurrency"]["in_use"] == 0      # 槽位已歸還
    c.close()


def test_complete_rpc_failure_raises_egress_complete(monkeypatch):
    """歸證 RPC 失敗＝治理事件：拋 EgressComplete，不靜默吞掉（H1-04）。"""
    c = EgressClient("/nonexistent/socket", infer_bucket=False)

    def fake_rpc(method, params, timeout=None):
        if method == "domains":
            return {"domains": {"127.0.0.1": "b"}}
        if method == "acquire":
            return {"permit": {"permit_id": "p-fake"}}
        if method == "complete":
            raise EgressPolicy("conn_closed", "daemon 失聯")
        raise AssertionError(method)

    monkeypatch.setattr(c, "_rpc", fake_rpc)
    resp = requests.Response()
    resp.status_code = 200
    resp._content = b"x"
    resp.url = "http://x/"
    monkeypatch.setattr(c.session, "request",
                        lambda *a, **k: resp)
    with pytest.raises(EgressComplete):
        c.request("GET", "http://127.0.0.1/x", bucket="b")
