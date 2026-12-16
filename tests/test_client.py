"""被認可客戶端（EgressClient）端到端測試：全部打本地 fixture server。

覆蓋：socket_path / default_trace_id / infer_bucket(開關) / bucket / op /
timeout_s / trace_id / **kwargs 透傳 / get/post / 例外路徑必歸證 /
deny → 型別化例外（站方看不到被擋的請求）。
"""
import sys
import os
import time

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from egressd_client import (EgressClient, EgressBlocked, EgressBudget,
                            EgressPolicy, EgressRetryAfter)
from conftest import base_policy


@pytest.fixture
def client(daemon, site):
    c = EgressClient(daemon.sock)
    yield c
    c.close()


# ---------- 基本流程 ----------

def test_client_get_explicit_params(client, site, daemon):
    r = client.get(site.url("/ok"), bucket="fixture", op="unit-get",
                   trace_id="cli-tr-1")
    assert r.status_code == 200 and r.json()["ok"] is True
    ok = [x for x in daemon.audit() if x["event"] == "acquire_ok"][-1]
    assert ok["trace_id"] == "cli-tr-1" and ok["op"] == "unit-get"
    done = [x for x in daemon.audit() if x["event"] == "complete"][-1]
    assert done["http_status"] == 200
    assert done["bytes"] > 0 and done["latency_ms"] >= 0


def test_client_infers_bucket_from_domains(client, site):
    r = client.post(site.url("/ok"), data=b"x")
    assert r.status_code == 200
    st = client.state("fixture")
    assert st["counters"]["acquired"] == 1        # 未給 bucket → 由域名冊推斷進 fixture 桶


def test_client_default_trace_id(daemon_factory, site):
    d = daemon_factory()
    c = EgressClient(d.sock, default_trace_id="dt-9")
    c.get(site.url("/ok"))
    ok = [x for x in d.audit() if x["event"] == "acquire_ok"][-1]
    assert ok["trace_id"] == "dt-9"
    c.get(site.url("/ok"), trace_id="override")  # trace_id 參數覆寫預設
    ok = [x for x in d.audit() if x["event"] == "acquire_ok"][-1]
    assert ok["trace_id"] == "override"
    c.close()


def test_client_kwargs_passthrough_headers(client, site):
    r = client.get(site.url("/ok"), headers={"X-Egress-Test": "77"})
    assert r.json()["headers"].get("x-egress-test") == "77"


def test_client_timeout_s_waits_for_slot(daemon_factory, site):
    """rate 1/s：第二次請求用 timeout_s 等到額度，而非直接抛錯。"""
    d = daemon_factory(policy=base_policy(
        buckets={"slow": {"rate_per_min": 60, "burst": 1, "concurrency": 2}},
        domains={"127.0.0.1": "slow"}))
    c = EgressClient(d.sock)
    c.get(site.url("/ok"), bucket="slow")
    t0 = time.monotonic()                          # WSL 時鐘可能被 NTP 回調，量測用 monotonic
    r = c.get(site.url("/ok"), bucket="slow", timeout_s=3.0)
    assert r.status_code == 200
    assert time.monotonic() - t0 >= 0.5            # 確實等待
    c.close()


# ---------- 政策層拒絕 ----------

def test_client_infer_bucket_disabled(daemon, site):
    c = EgressClient(daemon.sock, infer_bucket=False)
    with pytest.raises(EgressPolicy) as ei:
        c.get(site.url("/ok"))                    # 未給 bucket 且禁止推斷
    assert ei.value.code == "no_bucket"
    assert site.hits("/ok") == 0                  # 一個位元組都沒發出去
    c.close()


def test_client_unknown_host_denied(daemon):
    c = EgressClient(daemon.sock)
    with pytest.raises(EgressPolicy) as ei:
        c.get("http://example.com/x")
    assert ei.value.code == "no_bucket_map"       # 不在域名冊 → 拒發
    c.close()


# ---------- deny → 型別化例外 ----------

def test_client_blocked_when_breaker_open(daemon_factory, site):
    """連續 429 → 熔斷；第三次請求在客戶端就被擋，站方看不到它。"""
    d = daemon_factory(policy=base_policy(buckets={
        "fixture": {"rate_per_min": 60000, "burst": 50,
                    "breaker": {"window_s": 60, "trip_count": 2,
                                "base_s": 60, "max_s": 600, "jitter": 0}}}))
    c = EgressClient(d.sock)
    r1 = c.get(site.url("/429"))                  # 客戶端如實回 429（不抛錯）
    assert r1.status_code == 429
    c.get(site.url("/429"))                       # 第 2 次 429 → 熔斷
    t0 = time.time()
    with pytest.raises(EgressBlocked) as ei:
        c.get(site.url("/429"))
    assert ei.value.retry_after_s and ei.value.retry_after_s > 50
    assert time.time() - t0 < 1.0                 # 立刻擋，沒發請求
    assert site.hits("/429") == 2                 # 站方只看到 2 次
    c.close()


def test_client_retry_after_when_rate_exhausted(daemon_factory, site):
    d = daemon_factory(policy=base_policy(buckets={
        "r": {"rate_per_min": 6, "burst": 1, "concurrency": 3}},
        domains={"127.0.0.1": "r"}))
    c = EgressClient(d.sock)
    c.get(site.url("/ok"), bucket="r")
    with pytest.raises(EgressRetryAfter) as ei:   # timeout_s=0 預設立即拒
        c.get(site.url("/ok"), bucket="r")
    assert ei.value.code == "rate_exhausted"
    assert ei.value.class_ == "RETRY_AFTER"
    c.close()


def test_client_budget_exhausted(daemon_factory, site):
    d = daemon_factory(policy=base_policy(buckets={
        "b": {"rate_per_min": 60000, "burst": 5, "daily": 1}},
        domains={"127.0.0.1": "b"}))
    c = EgressClient(d.sock)
    c.get(site.url("/ok"), bucket="b")
    with pytest.raises(EgressBudget):
        c.get(site.url("/ok"), bucket="b")
    c.close()


# ---------- 例外路徑必歸證 ----------

def test_client_connection_error_still_completes(daemon, site):
    """/boom 不回應直接斷線：例外照抛，但 permit 必須歸證（error 欄留痕）。"""
    c = EgressClient(daemon.sock)
    with pytest.raises(requests.exceptions.ConnectionError):
        c.get(site.url("/boom"))
    done = [x for x in daemon.audit() if x["event"] == "complete"][-1]
    assert done["error"]                          # 例如此处為 RemoteDisconnected
    st = daemon.result("state", {"bucket": "fixture"})
    assert st["concurrency"]["in_use"] == 0       # 槽位已釋放，不漏
    c.close()


def test_client_helpers_state_health(daemon, site):
    c = EgressClient(daemon.sock)
    h = c.health()
    assert h["status"] == "ok"
    assert h["interface_version"] == "l0.2"   # 介面版號（對帳#1；H1-05 昇版）
    assert c.state()["fixture"]["counters"]["acquired"] == 0
    c.get(site.url("/ok"))
    assert c.state("fixture")["counters"]["acquired"] == 1
    c.close()
