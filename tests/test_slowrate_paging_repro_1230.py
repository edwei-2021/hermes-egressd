"""生產重現：rate 16/min 下第 2 頁導航排隊 28s 會不會餓死（12-30 事故）。

audit 實測：p1 complete 後 78 筆 acquire_deny rate_exhausted，主文件
page_open 無 acquire_ok → ERR_BLOCKED。此測以同參數走 fake daemon，
隔離「核心排程餓死」與「sidecar 層問題」。
"""
import time

from conftest import base_policy


def test_second_page_survives_slow_rate_queue(daemon_factory):
    cfg = {"rate_per_min": 16, "burst": 16, "concurrency": 2,
           "lease_s": 30, "daily": 100000, "unit": "page",
           "page_hard_cap": 200, "child_inflight_cap": 64,
           "page_lease_s": 30, "max_page_waiters": 32, "protected": False}
    d = daemon_factory(policy=base_policy(buckets={"pg": cfg}))

    p1 = d.acquire("pg", "nav-p1", timeout_s=0.0, phase="page_open",
                   page_id="p1", context_id="ctx", top_target_id="tab1")
    assert "permit" in p1
    d.complete(p1["permit"]["permit_id"], 200)
    # 重現 audit 實測：p1 頁載入的子資源把 16 token 燒光
    for i in range(20):
        r = d.acquire("pg", f"sub-{i}", timeout_s=0.0)
        if "permit" in r:
            d.complete(r["permit"]["permit_id"], 200)

    t0 = time.monotonic()
    r2 = d.acquire("pg", "nav-p2", timeout_s=28.0, phase="page_open",
                   page_id="p2", context_id="ctx", top_target_id="tab1")
    waited = time.monotonic() - t0
    if "permit" not in r2:
        raise AssertionError(
            f"第 2 頁排隊 {waited:.1f}s 後仍被拒：{r2['deny']}")
    d.complete(r2["permit"]["permit_id"], 200)
