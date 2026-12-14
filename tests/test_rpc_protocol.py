"""協定層與參數校驗測試：每個介面的每個參數至少被測一次（合法＋非法路徑）。

對應規格 §4（介面定義）與 §9（覆蓋矩陣）。
"""
import json
import time


# ---------- health ----------

def test_health_fields(daemon):
    h = daemon.result("health")
    assert h["status"] == "ok"
    assert h["version"]
    assert h["uptime_s"] >= 0
    assert "fixture" in h["buckets"]
    assert len(h["policy_hash"]) == 8


# ---------- 協定 ----------

def test_unknown_method(daemon):
    e = daemon.error("no_such_method")
    assert e["class"] == "DENY_POLICY" and e["code"] == "unknown_method"


def test_bad_json_line(daemon):
    e = daemon.raw(b"this is not json\n")["error"]
    assert e["code"] == "bad_json"


def test_params_not_mapping(daemon):
    e = daemon.rpc("acquire", {"bucket": "fixture", "op": ["x"]})
    assert e["error"]["code"] == "bad_params"


# ---------- acquire 參數 ----------

def test_acquire_ok_full_permit_fields(daemon):
    r = daemon.acquire(op="unit-op", trace_id="tr-1")
    p = r["permit"]
    assert p["bucket"] == "fixture" and p["op"] == "unit-op"
    assert p["trace_id"] == "tr-1" and p["probe"] is False
    assert p["lease_s"] and p["expires_at"] > p["issued_at"]
    daemon.complete(p["permit_id"])


def test_acquire_unknown_bucket(daemon):
    e = daemon.error("acquire", {"bucket": "ghost", "op": "x"})
    assert e["class"] == "DENY_POLICY" and e["code"] == "unknown_bucket"


def test_acquire_op_optional(daemon):
    """op 為選填：省略時照常發證（permit.op 記 None）。"""
    r = daemon.raw((json.dumps({"id": 9, "method": "acquire",
                                "params": {"bucket": "fixture"}}) + "\n").encode())
    assert "result" in r and r["result"]["permit"]["op"] is None
    daemon.complete(r["result"]["permit"]["permit_id"])


def test_acquire_bucket_not_string(daemon):
    assert daemon.error("acquire", {"bucket": 123, "op": "x"})["code"] == "bad_params"


def test_acquire_timeout_s_out_of_range(daemon):
    assert daemon.error("acquire", {"bucket": "fixture", "op": "x",
                                    "timeout_s": -1})["code"] == "bad_params"
    assert daemon.error("acquire", {"bucket": "fixture", "op": "x",
                                    "timeout_s": 99999})["code"] == "bad_params"


def test_acquire_trace_id_type(daemon):
    assert daemon.error("acquire", {"bucket": "fixture", "op": "x",
                                    "trace_id": 99})["code"] == "bad_params"


def test_acquire_defaults_trace_id_none(daemon):
    p = daemon.acquire()
    assert p["permit"]["trace_id"] is None
    daemon.complete(p["permit"]["permit_id"])


# ---------- complete 參數 ----------

def test_complete_full_outcome(daemon):
    pid = daemon.permit()
    r = daemon.result("complete", {"permit_id": pid, "outcome": {
        "http_status": 200, "latency_ms": 12.3, "bytes": 456}})
    assert r == {"ok": True, "late": False}
    done = [x for x in daemon.audit() if x["event"] == "complete"][-1]
    assert done["latency_ms"] == 12.3 and done["bytes"] == 456
    assert done["http_status"] == 200 and done.get("error") is None


def test_complete_error_param(daemon):
    pid = daemon.permit()
    r = daemon.result("complete", {"permit_id": pid, "error": "Timeout"})
    assert r["ok"] is True
    done = [x for x in daemon.audit() if x["event"] == "complete"][-1]
    assert done["error"] == "Timeout"


def test_complete_unknown_permit(daemon):
    e = daemon.error("complete", {"permit_id": "deadbeef",
                                  "outcome": {"http_status": 200}})
    assert e["class"] == "DATA_MISMATCH" and e["code"] == "unknown_permit"


def test_complete_missing_permit_id(daemon):
    assert daemon.error("complete", {"outcome": {"http_status": 200}})["code"] == "bad_params"


def test_complete_outcome_missing_status(daemon):
    pid = daemon.permit()
    e = daemon.error("complete", {"permit_id": pid, "outcome": {"bytes": 1}})
    assert e["class"] == "DATA_MISMATCH" and e["code"] == "bad_params"


def test_complete_outcome_status_type(daemon):
    pid = daemon.permit()
    assert daemon.error("complete", {"permit_id": pid,
                                     "outcome": {"http_status": "200"}})["code"] == "bad_params"
    assert daemon.error("complete", {"permit_id": pid,
                                     "outcome": {"http_status": True}})["code"] == "bad_params"


def test_complete_outcome_not_mapping(daemon):
    pid = daemon.permit()
    assert daemon.error("complete", {"permit_id": pid,
                                     "outcome": [200]})["code"] == "bad_params"


def test_complete_outcome_and_error_both_missing(daemon):
    pid = daemon.permit()
    assert daemon.error("complete", {"permit_id": pid})["code"] == "bad_params"


def test_complete_error_wrong_type(daemon):
    pid = daemon.permit()
    assert daemon.error("complete", {"permit_id": pid,
                                     "error": 7})["code"] == "bad_params"


def test_complete_duplicate_not_double_counted(daemon):
    pid = daemon.permit(bucket="fixture")
    before = daemon.result("state", {"bucket": "fixture"})["concurrency"]["in_use"]
    daemon.complete(pid)
    after = daemon.result("state", {"bucket": "fixture"})["concurrency"]["in_use"]
    assert after == before - 1
    r = daemon.complete(pid)              # 重複歸證
    assert r["late"] is True and r["duplicate"] is True
    still = daemon.result("state", {"bucket": "fixture"})["concurrency"]["in_use"]
    assert still == after                 # 槽位不再被扣


# ---------- state ----------

def test_state_all_buckets(daemon):
    s = daemon.result("state")
    assert set(s) == {"fixture"}
    f = s["fixture"]
    for key in ("policy", "breaker", "daily", "concurrency",
                "tokens", "violations", "counters", "outstanding"):
        assert key in f


def test_state_single_bucket(daemon):
    f = daemon.result("state", {"bucket": "fixture"})
    assert f["policy"]["rate_per_min"] > 0


def test_state_unknown_bucket(daemon):
    e = daemon.error("state", {"bucket": "ghost"})
    assert e["code"] == "unknown_bucket"


# ---------- breaker_reset ----------

def test_breaker_reset_requires_reason(daemon):
    e = daemon.error("breaker_reset", {"bucket": "fixture"})
    assert e["code"] == "bad_params"
    assert daemon.error("breaker_reset", {"bucket": "fixture",
                                          "reason": "   "})["code"] == "bad_params"


def test_breaker_reset_unknown_bucket(daemon):
    assert daemon.error("breaker_reset", {"bucket": "ghost",
                                          "reason": "x"})["code"] == "unknown_bucket"


def test_breaker_reset_ok_when_closed(daemon):
    r = daemon.result("breaker_reset", {"bucket": "fixture", "reason": "no-op 演練"})
    assert r["ok"] is True
    assert "breaker_reset" in daemon.events()


# ---------- policy_get ----------

def test_policy_get_fields(daemon):
    p = daemon.result("policy_get")
    assert p["version"] == 1
    assert p["path"].endswith(".yaml")
    assert len(p["hash"]) == 8
    assert "fixture" in p["policy"]["buckets"]
    assert p["policy"]["domains"]["127.0.0.1"] == "fixture"


# ---------- 併發連線容量 ----------

def test_concurrent_connect_backlog(daemon):
    """24 個同時 connect 全要成功：backlog 若用預設 5 會 EAGAIN（合規包實測）。"""
    import socket
    import threading

    results = []
    barrier = threading.Barrier(24)

    def one():
        barrier.wait(timeout=5)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
                c.settimeout(5)
                c.connect(daemon.sock)
                c.sendall(b'{"id": 1, "method": "health", "params": {}}\n')
                buf = b""
                while not buf.endswith(b"\n"):
                    chunk = c.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
            results.append(b'"status"' in buf)
        except OSError:
            results.append(False)

    threads = [threading.Thread(target=one) for _ in range(24)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert sum(results) == 24, "併發連線被 listen backlog 擋掉"
