"""速率、併發槽、租約（lease）、每日預算。"""
import time

from conftest import base_policy


def test_rate_exhausted_and_wait_success(daemon_factory):
    """rate_per_min=120(2/s) burst=1：第一張立即、第二張 deny rate_exhausted、
    第三張 timeout_s 等待後成功。"""
    d = daemon_factory(policy=base_policy(buckets={
        "tight": {"rate_per_min": 120, "burst": 1}}))
    p1 = d.permit(bucket="tight")
    d.complete(p1)
    deny = d.acquire(bucket="tight")["deny"]
    assert deny["reason"] == "rate_exhausted"
    assert deny["retry_after_s"] and deny["retry_after_s"] > 0
    assert deny["waited_s"] == 0.0          # timeout_s=0 立即拒
    t0 = time.monotonic()
    p3 = d.acquire(bucket="tight", timeout_s=2.0)
    assert "permit" in p3
    assert time.monotonic() - t0 >= 0.3           # 確實等過額度回填
    d.complete(p3["permit"]["permit_id"])
    reasons = [x["reason"] for x in d.audit() if x["event"] == "acquire_deny"]
    assert "rate_exhausted" in reasons


def test_burst_allows_burst_param(daemon_factory):
    d = daemon_factory(policy=base_policy(buckets={
        "b3": {"rate_per_min": 60, "burst": 3, "concurrency": 5}}))
    pids = [d.permit(bucket="b3") for _ in range(3)]   # burst=3 全放行
    deny = d.acquire(bucket="b3")["deny"]
    assert deny["reason"] == "rate_exhausted"
    for pid in pids:
        d.complete(pid)


def test_concurrency_no_slot_and_lease_expiry(daemon_factory):
    """concurrency=1：槽被佔→no_slot；lease_s 逾時自動釋放＋violations 計數。"""
    d = daemon_factory(policy=base_policy(lease_s=1.0, buckets={
        "one": {"rate_per_min": 60000, "burst": 10, "concurrency": 1}}))
    p1 = d.permit(bucket="one")
    st = d.result("state", {"bucket": "one"})
    assert st["concurrency"]["in_use"] == 1
    deny = d.acquire(bucket="one", timeout_s=0.3)["deny"]
    assert deny["reason"] == "no_slot"
    assert deny["retry_after_s"] is not None
    time.sleep(1.6)                          # 等租約過期（reaper 1s 一輪）
    d.wait_for_event("lease_expired")
    p2 = d.permit(bucket="one")              # 槽已自動釋放
    st = d.result("state", {"bucket": "one"})
    assert st["violations"] >= 1
    d.complete(p2)


def test_lease_override_flag(daemon_factory):
    """--lease-s 覆寫旗標生效（CLI 參數）。"""
    d = daemon_factory(policy=base_policy(lease_s=30.0, buckets={
        "l": {"rate_per_min": 60000, "burst": 5}}), lease_s=1.0)
    d.permit(bucket="l")                     # 不歸證
    d.wait_for_event("lease_expired", timeout=4)


def test_daily_budget_exhausted(daemon_factory):
    d = daemon_factory(policy=base_policy(buckets={
        "dl": {"rate_per_min": 60000, "burst": 5, "daily": 3}}))
    for _ in range(3):
        pid = d.permit(bucket="dl")
        d.complete(pid)
    deny = d.acquire(bucket="dl")["deny"]
    assert deny["reason"] == "daily_budget"
    assert deny["retry_after_s"] > 0         # 提示距當地midnight
    st = d.result("state", {"bucket": "dl"})
    assert st["daily"] == {"used": 3, "limit": 3, "date": st["daily"]["date"]}


def test_daily_none_means_unlimited(daemon_factory):
    d = daemon_factory(policy=base_policy(buckets={
        "nul": {"rate_per_min": 60000, "burst": 6, "concurrency": 10}}))
    pids = [d.permit(bucket="nul") for _ in range(5)]
    assert d.result("state", {"bucket": "nul"})["daily"]["limit"] is None
    for pid in pids:
        d.complete(pid)


def test_state_counters_track_activity(daemon_factory):
    d = daemon_factory(policy=base_policy(buckets={
        "cnt": {"rate_per_min": 60000, "burst": 10, "daily": 99}}))
    pid = d.permit(bucket="cnt")
    d.result("complete", {"permit_id": pid, "outcome": {"http_status": 429}})
    pid2 = d.permit(bucket="cnt")
    d.result("complete", {"permit_id": pid2, "error": "Timeout"})
    c = d.result("state", {"bucket": "cnt"})["counters"]
    assert c["acquired"] == 2 and c["completed"] == 2
    assert c["throttle"] == 1 and c["errors"] == 1
