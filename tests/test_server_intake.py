"""第 4 步：l0.2 有界服務面端到端測試（真實 UDS、端到端）。

紅基線（本刀前必紅，proposal §7／§3）：
- 舊 server 為連線起緒、無連線數上限、無首行期限、無位元組上限、
  無池准入（server_overloaded 不存在）→ 測試 3/4/5/6/8 必紅；
- 舊 server 無 gate_state 方法、health 無 api_version → 測試 1/2 必紅；
- 舊 shutdown 不遣散等待者（daemon_shutdown 不存在的拒因）→ 測試 9 必紅。
"""
import json
import socket
import threading
import time

from conftest import base_policy


def _conn(path):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10)
    s.connect(path)
    return s


def _send(s, obj):
    s.sendall((json.dumps(obj) + "\n").encode())


def _readline(s):
    buf = b""
    while not buf.endswith(b"\n"):
        c = s.recv(65536)
        if not c:
            break
        buf += c
    return json.loads(buf.decode()) if buf.strip() else None


def _read_until_eof(s):
    buf = b""
    while True:
        try:
            c = s.recv(65536)
        except socket.timeout:
            break
        if not c:
            break
        buf += c
    return buf


def test_1_gate_state_on_data_socket(daemon_factory):
    pol = base_policy(**{"egress_gate": {
        "rate_per_min": 600, "burst": 60,
        "max_waiters_total": 32, "max_waiters_per_bucket": 8}})
    d = daemon_factory(policy=pol)
    g = d.rpc("gate_state")["result"]
    assert g["enabled"] is True and g["rate_per_min"] == 600
    for k in ("epoch", "tokens", "denied", "waiters_total", "waiters",
              "cursor_bucket", "active_visit", "journal_ok"):
        assert k in g
    r = d.rpc("gate_state", admin=True)   # 管理面不開放唯讀資料法
    assert r["error"]["code"] == "method_not_allowed"


def test_2_health_advertises_api_version(daemon_factory):
    d = daemon_factory()
    h = d.rpc("health")["result"]
    assert h["api_version"] == "l0.2"
    assert h["interface_version"] == "l0.2"


def test_3_max_connections_rejects_overflow(daemon_factory):
    pol = base_policy(**{"server": {"max_workers": 24,
                                    "max_connections": 30}})
    d = daemon_factory(policy=pol)
    keep = [_conn(d.sock) for _ in range(30)]
    try:
        s = _conn(d.sock)                 # 第 31 條：超線
        buf = _read_until_eof(s)
        obj = json.loads(buf.decode())
        assert obj["error"]["code"] == "server_overloaded"
        assert obj["error"]["class"] == "RETRY_AFTER"
    finally:
        for c in keep:
            c.close()


def test_4_idle_connection_line_timeout(daemon_factory):
    pol = base_policy(**{"server": {"line_read_timeout_s": 0.1}})
    d = daemon_factory(policy=pol)
    s = _conn(d.sock)
    buf = _read_until_eof(s)              # 不發任何位元組
    obj = json.loads(buf.decode())
    assert obj["id"] is None
    assert obj["error"]["code"] == "bad_request"


def test_5_oversized_request_rejected(daemon_factory):
    pol = base_policy(**{"server": {"max_request_bytes": 1024}})
    d = daemon_factory(policy=pol)
    s = _conn(d.sock)
    s.sendall(b"x" * 3000)                # 無換行、超上限
    obj = _readline(s)
    assert obj["error"]["code"] == "bad_request"


def test_6_bad_json_gets_null_id_error_line(daemon_factory):
    d = daemon_factory()
    s = _conn(d.sock)
    _send(s, "this is not a request object")
    obj = _readline(s)
    assert obj["id"] is None
    assert obj["error"]["code"] == "bad_json"


def test_7_pipeline_two_frames_one_connection(daemon_factory):
    d = daemon_factory()
    s = _conn(d.sock)
    s.sendall((json.dumps({"id": 1, "method": "acquire",
                           "params": {"bucket": "fixture", "timeout": 0}})
               + "\n"
               + json.dumps({"id": 2, "method": "health", "params": {}})
               + "\n").encode())
    a = _readline(s)
    b = _readline(s)
    assert a["id"] == 1 and "permit" in a["result"]
    assert b["id"] == 2 and b["result"]["status"] == "ok"


def test_8_pool_full_rejects_server_overloaded(daemon_factory):
    pol = base_policy(buckets={"slow": {"rate_per_min": 0.01, "burst": 1,
                                        "concurrency": 8, "daily": 1000000}},
                      domains={"127.0.0.1": "slow"},
                      **{"server": {"max_workers": 24}})
    d = daemon_factory(policy=pol)
    # 先領光 burst，讓後續 acquire 全部滯留佔住池
    d.rpc("acquire", {"bucket": "slow", "timeout": 0})
    results, gate = [], threading.Barrier(10)

    def worker():
        gate.wait()
        s = _conn(d.sock)
        try:
            _send(s, {"id": 1, "method": "acquire",
                      "params": {"bucket": "slow", "timeout": 3}})
            results.append(_readline(s))
        finally:
            s.close()

    ts = [threading.Thread(target=worker) for _ in range(10)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(15)
    over = [r for r in results
            if r and (r.get("error") or {}).get("code") == "server_overloaded"]
    held = [r for r in results
            if r and (r.get("result") or {}).get("deny", {})
            .get("reason") in ("wait_timeout", "rate_exhausted")]
    # ↑ 停用閘走 l0.1 守舊語意：到期以最後理由（rate_exhausted）拒；
    #   啟用閘才是 wait_timeout（SPEC §3 表）。本測試要的是「滯留佔池」事實。
    # 池（acq）＝24−8−8＝8：8 個排隊＋至少 2 個即刻 server_overloaded
    assert len(held) == 8, (
        f"應 8 個排隊，實得 {len(held)}；"
        f"全部回覆：{[( (r or {}).get('error') or {}).get('code') or ((r or {}).get('result') or {}).get('deny', {}).get('reason') or ('permit' if (r or {}).get('result', {}).get('permit') else '?') for r in results]}")
    assert len(over) >= 2, f"池滿應即刻拒，實得 {len(over)}"
    for r in over:
        assert r["error"]["retry_after_s"] == 0.5


def test_9_shutdown_disperses_waiters(daemon_factory):
    pol = base_policy(buckets={"slow2": {"rate_per_min": 0.01, "burst": 1,
                                         "concurrency": 8, "daily": 1000000}},
                      domains={"127.0.0.1": "slow2"})
    d = daemon_factory(policy=pol)
    d.rpc("acquire", {"bucket": "slow2", "timeout": 0})
    box = {}

    def waiter():
        s = _conn(d.sock)
        try:
            _send(s, {"id": 7, "method": "acquire",
                      "params": {"bucket": "slow2", "timeout": 30}})
            box["r"] = _readline(s)
        finally:
            s.close()

    t = threading.Thread(target=waiter)
    t.start()
    time.sleep(0.6)                       # 確認已滯留
    d.rpc("shutdown")
    t.join(10)
    assert box["r"]["id"] == 7
    assert box["r"]["result"]["deny"]["reason"] == "daemon_shutdown"
    assert box["r"]["result"]["deny"]["retry_after_s"] == 0.5
    rc = d.proc.wait(timeout=5)
    assert rc == 0                        # 排空成功 → exit 0


def test_10_newcomer_refused_after_shutdown_begins(daemon_factory):
    pol = base_policy(buckets={"slow3": {"rate_per_min": 0.01, "burst": 1,
                                         "concurrency": 8, "daily": 1000000}},
                      domains={"127.0.0.1": "slow3"})
    d = daemon_factory(policy=pol)
    d.rpc("acquire", {"bucket": "slow3", "timeout": 0})
    s = _conn(d.sock)                     # 先建線不發（避開收聽後被拒）
    d.rpc("shutdown")
    time.sleep(0.2)
    try:                                  # 收聽後新連線：被拒或關線皆合意
        _send(s, {"id": 1, "method": "acquire",
                  "params": {"bucket": "slow3", "timeout": 0}})
        buf = _read_until_eof(s)
        if buf.strip():
            obj = json.loads(buf.decode())
            reason = (obj.get("error", {}).get("code")
                      or obj.get("result", {}).get("deny", {}).get("reason"))
            assert reason in ("daemon_shutdown", "server_overloaded")
    except OSError:
        pass
    assert d.proc.wait(timeout=5) == 0
