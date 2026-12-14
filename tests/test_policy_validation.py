"""H1-01 回歸：政策驗證規則與 SPEC §5 對齊（啟動與熱重載共用 validate）。"""
import pytest

from conftest import DaemonDied, base_policy


def test_daily_null_accepted_as_unlimited(daemon_factory):
    """SPEC：daily 省略或 null＝不限。null 不得再被當成非法。"""
    d = daemon_factory(policy=base_policy(buckets={
        "nul2": {"rate_per_min": 60000, "burst": 5, "daily": None}}))
    assert d.result("state", {"bucket": "nul2"})["daily"]["limit"] is None
    assert d.permit(bucket="nul2")


@pytest.mark.parametrize("mutate,frag", [
    (lambda b: b.update(breaker={"window_s": 60, "trip_count": 2,
                                "base_s": 1.0, "max_s": 4.0, "jitter": 1.0}),
     "jitter"),                       # 上界exclusive：1.0 非法
    (lambda b: b.update(breaker={"window_s": 60, "trip_count": 2,
                                "base_s": 9.0, "max_s": 4.0, "jitter": 0}),
     "base_s"),                       # 生效值 base_s > max_s
    (lambda b: b.update(concurrency=2.5), "concurrency"),   # 小數拒絕
    (lambda b: b.update(burst=1.5), "burst"),
    (lambda b: b.update(daily=3.5), "daily"),
], ids=["jitter>=1", "base>max", "concurrency小数", "burst小数", "daily小数"])
def test_startup_rejects_illegal_values(daemon_factory, mutate, frag):
    bucket = {"rate_per_min": 60, "burst": 1, "concurrency": 1}
    mutate(bucket)
    with pytest.raises(DaemonDied) as ei:
        daemon_factory(policy=base_policy(buckets={"bad": bucket}), name="bad")
    assert ei.value.code == 2
    assert frag in ei.value.stderr


def test_bucket_base_vs_global_max_validated(daemon_factory):
    """桶級只覆寫 base_s 時，要對「全域 max_s」的生效組合格式錯誤也擋下。"""
    pol = base_policy(breaker={"window_s": 60, "trip_count": 2,
                               "base_s": 1.0, "max_s": 4.0, "jitter": 0},
                      buckets={"x": {"rate_per_min": 60,
                                     "breaker": {"base_s": 9.0}}})
    with pytest.raises(DaemonDied) as ei:
        daemon_factory(policy=pol, name="bad3")
    assert "base_s" in ei.value.stderr
