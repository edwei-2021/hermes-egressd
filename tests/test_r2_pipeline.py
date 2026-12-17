"""R2（12-17 專家包）真 daemon 驗收：JSONL 管線 × 單幀上限 × 串行化。

契約＝提案 §7：max_request_bytes 套「單一幀（含換行）」；每連線至多
一枚在途 RPC，回應寫完才派下一幀；有界緩衝各有指定結果。
只打 127.0.0.1 daemon socket。
"""
import json
import socket
import time

import conftest  # noqa: F401  daemon 肅清 fixture
from conftest import base_policy


def _frame(i, method="health", params=None):
    return (json.dumps({"id": i, "method": method,
                        "params": params or {}}) + "\n").encode()


def _recv_lines(sock, n, timeout=30.0):
    sock.settimeout(timeout)
    buf = b""
    lines = []
    t0 = time.monotonic()
    while len(lines) < n and time.monotonic() - t0 < timeout:
        chunk = sock.recv(65536)
        if not chunk:
            break
        buf += chunk
        while b"\n" in buf:
            line, _, buf = buf.partition(b"\n")
            lines.append(json.loads(line.decode()))
    return lines


def _conn(d):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(d.sock)
    return s


def test_pipelined_small_frames_all_ordered(daemon):
    """聚合 > max_request_bytes 的合法小幀：每幀都要收到正確回應。"""
    n = 250                    # 250×~40B ≈ 10KB < 65536? 加長 params 超聚合上限
    pad = "x" * 400            # 單幀仍 < max_req，聚合 ~110K > 65536
    s = _conn(daemon)
    try:
        s.sendall(b"".join(
            _frame(i, "state", {"bucket": "fixture", "pad": pad})
            for i in range(1, n + 1)))
        lines = _recv_lines(s, n, timeout=60)
    finally:
        s.close()
    assert len(lines) == n
    assert [l["id"] for l in lines] == list(range(1, n + 1))   # 有序
    assert all("result" in l for l in lines)                   # 全部成功


def test_oversized_single_frame_rejected_and_closed(daemon):
    pad = "y" * (65536 + 10)
    s = _conn(daemon)
    try:
        s.sendall(_frame(7, "state", {"bucket": "fixture", "pad": pad}))
        lines = _recv_lines(s, 1, timeout=10)
        assert len(lines) == 1
        assert lines[0]["error"]["code"] == "bad_request"
        # close_after：伺服器收線 → 後續讀取應得 EOF
        assert s.recv(4096) == b""
    finally:
        s.close()


def test_inflight_serialization_during_slow_acquire(daemon_factory):
    """慢 acquire 在途時，管線的下一幀必須等回應寫完才被派工（有序可證）。"""
    p = base_policy()
    p["egress_gate"] = {"rate_per_min": 1, "burst": 1}
    d = daemon_factory(policy=p)
    d.permit()                 # 吃掉全域唯一 burst 證：後續 acquire 必然排隊
    s = _conn(d)
    try:
        s.sendall(_frame(1, "acquire", {"bucket": "fixture", "op": "slow",
                                        "timeout_s": 3.0}))
        s.sendall(_frame(2, "health"))
        t0 = time.monotonic()
        lines = _recv_lines(s, 2, timeout=30)
    finally:
        s.close()
    assert [l["id"] for l in lines] == [1, 2]        # 串行：acquire 先回
    assert lines[1]["result"]["status"] == "ok"
    # acquire 等了近满 timeout_s（無令牌可等），health 只可能在其主要之後
    assert time.monotonic() - t0 < 25
    assert lines[0]["result"].get("deny", {}).get("reason") == "wait_timeout"


def test_configured_1024_limit_per_frame(daemon_factory):
    """max_request_bytes=1024：單幀超 1024 拒、兩張 200B 小幀管線過。"""
    p = base_policy()
    p["server"] = {"max_workers": 280, "max_connections": 640,
                   "max_request_bytes": 1024}
    d = daemon_factory(policy=p)
    s = _conn(d)
    try:
        f_small = _frame(1, "state", {"bucket": "fixture",
                                      "pad": "z" * 200})
        assert len(f_small) < 1024
        s.sendall(f_small + _frame(2, "health"))
        lines = _recv_lines(s, 2, timeout=10)
        assert [l["id"] for l in lines] == [1, 2]
    finally:
        s.close()
    s = _conn(d)
    try:
        big = _frame(3, "state", {"bucket": "fixture", "pad": "w" * 1200})
        assert len(big) > 1024
        s.sendall(big)
        lines = _recv_lines(s, 1, timeout=10)
        assert lines[0]["error"]["code"] == "bad_request"
        assert s.recv(4096) == b""
    finally:
        s.close()
