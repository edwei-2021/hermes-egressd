"""l0.2 客戶端收斂（SPEC §6.7.8＋§6.7.4）：映射全表、acquire 不確定性、
gate_state 助手、complete 同 permit_id 重試。紅基準：本刀前
`EgressAcquireUncertain`∕`gate_state()`∕新拒由映射不存在（import 即敗）。
"""
import pytest

from egressd_client import (EgressAcquireUncertain, EgressBlocked, EgressBudget,
                            EgressClient, EgressPolicy, EgressRetryAfter,
                            _DENY_MAP, _ERR_MAP)
from conftest import base_policy


@pytest.fixture
def client(daemon, site):
    c = EgressClient(daemon.sock)
    yield c
    c.close()


def test_denymap_l02_full():
    for r in ("rate_exhausted", "no_slot", "global_rate_exhausted",
              "queued_ahead", "queue_full", "wait_timeout", "gate_disabled",
              "daemon_shutdown", "server_overloaded"):
        assert _DENY_MAP[r] is EgressRetryAfter, r
    for r in ("breaker_open", "bucket_removed", "state_unavailable"):
        assert _DENY_MAP[r] is EgressBlocked, r
    assert _DENY_MAP["daily_budget"] is EgressBudget
    assert _DENY_MAP["unknown_bucket"] is EgressPolicy
    assert _ERR_MAP["server_overloaded"] is EgressRetryAfter
    assert _ERR_MAP["state_unavailable"] is EgressBlocked


def test_acquire_uncertain_no_http(daemon, site):
    """daemon 失聯→acquire 丟 EgressAcquireUncertain、站方零流量、不自動重試。"""
    daemon.kill9()
    # L0-1 起 infer_bucket=False 不再跳過域名冊：域名冊查驗失敗即 fail-closed
    # 掛 UNCERTAIN、零位元組發出（與領證未確定同族語意，§6.7.8）
    c = EgressClient(daemon.sock, infer_bucket=False)
    with pytest.raises(EgressAcquireUncertain) as ei:
        c.get(site.url("/ok"), bucket="fixture")
    assert ei.value.class_ == "UNCERTAIN"
    assert site.hits("/ok") == 0
    c.close()


def test_non_acquire_transport_stays_policy(client):
    """非 acquire 的傳輸失敗維持原例外型別（不誤掛 UNCERTAIN）。"""
    client._rpc("health", {})          # 先確認通道在
    client.socket_path = "/nonexistent-sock-xyz"
    with pytest.raises(OSError):
        client._rpc("health", {})


def test_gate_state_helper_disabled_shape(client):
    st = client.gate_state()
    assert st["enabled"] is False
    # 啟用∕停用同形（SPEC §6.7.4）：欄位集固定
    assert {"enabled", "rate_per_min", "burst", "tokens", "epoch",
            "waiters_total", "waiters", "journal_ok",
            "observed_at_wall_s"} <= set(st)
    assert st["rate_per_min"] is None and st["waiters"] == {}


def test_gate_state_helper_enabled(daemon_factory, site):
    pol = base_policy(**{"egress_gate": {"rate_per_min": 60000, "burst": 10}})
    d = daemon_factory(policy=pol)
    c = EgressClient(d.sock)
    st = c.gate_state()
    assert st["enabled"] is True and st["rate_per_min"] == 60000.0
    assert st["burst"] == 10 and st["tokens"] is not None
    c.close()
    d.stop()


def test_complete_retry_same_permit_id(client, site, monkeypatch):
    """complete 失敗以同 permit_id 重試（可安全重試語意）。"""
    calls = []
    real = client._rpc
    state = {"n": 0}

    def spy(method, params, timeout=None):
        if method == "complete":
            state["n"] += 1
            if state["n"] == 1:
                raise OSError("模擬歸證傳輸失敗")
            calls.append(params["permit_id"])
        return real(method, params, timeout)

    monkeypatch.setattr(client, "_rpc", spy)
    r = client.get(site.url("/ok"), bucket="fixture")
    assert r.status_code == 200
    assert state["n"] == 2                 # 第一發失敗、重試成功
    assert len(calls) == 1 and calls[0]    # 同 permit_id 送達
