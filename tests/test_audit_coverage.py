"""稽核覆蓋：每個事件型別都必須真的出現過一輪（日誌是事後復盤的唯一證據）。"""
import time

from conftest import base_policy


def test_every_audit_event_emitted(daemon_factory):
    pol = base_policy(lease_s=1.0, buckets={
        "brk": {"rate_per_min": 60000, "burst": 50,
                "breaker": {"window_s": 60, "trip_count": 2,
                            "base_s": 1.0, "max_s": 4.0, "jitter": 0}},
        "tight": {"rate_per_min": 0.01, "burst": 0.0 + 1}})   # 幾乎必定 rate deny
    d = daemon_factory(policy=pol)

    # acquire_ok ＋ complete
    pid = d.permit()
    d.complete(pid, http_status=200, latency_ms=1, bytes=2)
    # acquire_deny（rate_exhausted）：tight 桶 rate≈0，用完第一張就永久沒額度
    pid_t = d.permit(bucket="tight")
    d.complete(pid_t, http_status=200)
    deny = d.acquire(bucket="tight")
    assert "deny" in deny
    # lease_expired
    d.permit(bucket="brk")                        # 不歸證
    d.wait_for_event("lease_expired")
    # breaker_open → half_open → close
    pid = d.permit(bucket="brk")
    d.result("complete", {"permit_id": pid, "outcome": {"http_status": 429}})
    pid = d.permit(bucket="brk")
    d.result("complete", {"permit_id": pid, "outcome": {"http_status": 429}})
    d.wait_for_event("breaker_open")
    time.sleep(1.15)
    probe = d.permit(bucket="brk")
    d.complete(probe, http_status=200)
    d.wait_for_event("breaker_half_open")
    d.wait_for_event("breaker_close")
    # breaker_reset
    d.result("breaker_reset", {"bucket": "brk", "reason": "覆蓋測試"})
    # policy_reload
    d.rewrite_policy(base_policy(lease_s=2.0, buckets=pol["buckets"]))
    d.result("policy_get")
    d.wait_for_event("policy_reload")
    # policy_reload_failed
    with open(d.policy_file, "w", encoding="utf-8") as f:
        f.write("version: 9\n")
    d.result("policy_get")
    d.wait_for_event("policy_reload_failed")

    # daemon_start 與 shutdown
    d.rpc("shutdown")
    d.proc.wait(timeout=5)
    events = d.events()
    need = {"daemon_start", "acquire_ok", "acquire_deny", "complete",
            "lease_expired", "breaker_open", "breaker_half_open",
            "breaker_close", "breaker_reset", "policy_reload",
            "policy_reload_failed", "shutdown"}
    missing = need - set(events)
    assert not missing, f"缺少稽核事件：{missing}"


def test_audit_lines_are_valid_json_with_ts(daemon):
    pid = daemon.permit(op="audited", trace_id="audit-tr")
    daemon.complete(pid)
    for line in daemon.audit():
        assert "ts" in line and "event" in line
    ok = [x for x in daemon.audit() if x["event"] == "acquire_ok"][-1]
    assert ok["trace_id"] == "audit-tr" and ok["op"] == "audited"
