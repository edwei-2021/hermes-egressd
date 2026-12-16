"""G01（提案 §11）：政策∕API 面契約。

紅基線：5A 之前 server.max_request_bytes∕max_response_bytes 容忍 float
（以 git stash 反證跑過紅）。其餘條目為既有契约的回歸防線。
"""
import os

import pytest

from conftest import DaemonDied, base_policy


def _gate(**over):
    g = {"rate_per_min": 600, "burst": 50}
    g.update(over)
    return g


def _srv(p):
    p.setdefault("server", {})
    return p["server"]


@pytest.mark.parametrize("mutate,frag", [
    (lambda p: _srv(p).update(max_request_bytes=65536.0), "max_request_bytes"),
    (lambda p: _srv(p).update(max_response_bytes=True), "max_response_bytes"),
    (lambda p: p.update(egress_gate=_gate(burst=256.0)), "burst"),
    (lambda p: p.update(egress_gate=_gate(rate_per_min="600")), "rate_per_min"),
    (lambda p: p.update(egress_gate=_gate(rate_per_min=float("inf"))), "rate_per_min"),
    (lambda p: p.update(egress_gate=_gate(rate_per_min=float("nan"))), "rate_per_min"),
    (lambda p: p.update(egress_gate=_gate(max_waiters_total=True)), "max_waiters_total"),
], ids=["req_bytes為float", "resp_bytes為bool", "burst為float",
        "rate為字串", "rate為inf", "rate為NaN", "waiters為bool"])
def test_g01_startup_rejects_illegal_types(daemon_factory, mutate, frag):
    """嚴格型別：bool∕float∕字串∕NaN∕inf 一律拒啟（exit 2，提案 §2）。"""
    pol = base_policy()
    mutate(pol)
    with pytest.raises(DaemonDied) as ei:
        daemon_factory(policy=pol)
    assert ei.value.code == 2
    assert frag in ei.value.stderr


@pytest.mark.parametrize("mutate,frag", [
    (lambda p: p.update(surprise=1), "surprise"),
    (lambda p: p.update(egress_gate=_gate(extra=1)), "extra"),
    (lambda p: _srv(p).update(extra=1), "extra"),
    (lambda p: p["buckets"]["fixture"].update(colour="red"), "colour"),
], ids=["top未知鍵", "gate未知鍵", "server未知鍵", "bucket未知鍵"])
def test_g01_unknown_keys_rejected(daemon_factory, mutate, frag):
    pol = base_policy()
    mutate(pol)
    with pytest.raises(DaemonDied) as ei:
        daemon_factory(policy=pol)
    assert ei.value.code == 2
    assert frag in ei.value.stderr


def test_g01_numeric_yaml_bucket_key_rejected(daemon_factory):
    """YAML 裸數字鍵（8080:）解析成 int：桶名需為字串（提案 §2）。"""
    text = ("version: 1\n"
            "buckets:\n"
            "  8080:\n"
            "    rate_per_min: 60\n"
            "    burst: 1\n")
    with pytest.raises(DaemonDied) as ei:
        daemon_factory(policy_text=text)
    assert ei.value.code == 2
    assert "桶名" in ei.value.stderr


def test_g01_numeric_yaml_domain_key_rejected(daemon_factory):
    text = ("version: 1\n"
            "buckets:\n"
            "  a:\n"
            "    rate_per_min: 60\n"
            "    burst: 1\n"
            "domains:\n"
            "  8080: a\n")
    with pytest.raises(DaemonDied) as ei:
        daemon_factory(policy_text=text)
    assert ei.value.code == 2
    assert "域名鍵" in ei.value.stderr


def test_g01_cross_field_workers_vs_waiters(daemon_factory):
    """啟用閘：max_workers 需 ≥ max_waiters_total+24（提案 §2 跨欄）。"""
    pol = base_policy(egress_gate=_gate(max_waiters_total=256))
    _srv(pol)["max_workers"] = 100
    with pytest.raises(DaemonDied) as ei:
        daemon_factory(policy=pol)
    assert ei.value.code == 2
    assert "max_workers" in ei.value.stderr


def test_g01_cross_field_connections_vs_workers(daemon_factory):
    pol = base_policy()
    _srv(pol).update(max_workers=64, max_connections=64)
    with pytest.raises(DaemonDied) as ei:
        daemon_factory(policy=pol)
    assert ei.value.code == 2
    assert "max_connections" in ei.value.stderr


def test_g01_enabled_gate_empty_state_dir_exits_2_no_socket(daemon_factory,
                                                            tmp_path):
    """啟用閘＋空 state-dir：exit 2 且不得留下 socket（提案 §11 G01）。"""
    with pytest.raises(DaemonDied) as ei:
        daemon_factory(policy=base_policy(egress_gate=_gate()),
                       state_dir="", name="g01x")
    assert ei.value.code == 2
    assert not os.path.exists(tmp_path / "g01x.sock")
    assert not os.path.exists(tmp_path / "g01x.sock.admin")


def _expect_gate_state_keys(gs, enabled):
    """§6.7.4（SPEC v0.4）：兩模式欄位集相同；停用態 rate∕burst∕tokens 為 null。"""
    assert set(gs) == {"enabled", "epoch", "rate_per_min", "burst", "tokens",
                       "denied", "waiters_total", "waiters", "cursor_bucket",
                       "active_visit", "journal_ok", "observed_at_wall_s"}
    assert isinstance(gs["observed_at_wall_s"], (int, float))
    assert gs["enabled"] is enabled
    if not enabled:
        assert gs["rate_per_min"] is None and gs["burst"] is None
        assert gs["tokens"] is None
        assert gs["waiters_total"] == 0 and gs["waiters"] == {}
        assert gs["cursor_bucket"] is None and gs["active_visit"] is None


def test_g01_gate_state_and_health_disabled_mode(daemon_factory):
    d = daemon_factory()
    h = d.result("health")
    assert h["api_version"] == "l0.2"
    _expect_gate_state_keys(d.result("gate_state"), enabled=False)


def test_g01_gate_state_and_health_enabled_mode(daemon_factory):
    d = daemon_factory(policy=base_policy(egress_gate=_gate()))
    h = d.result("health")
    assert h["api_version"] == "l0.2"
    gs = d.result("gate_state")
    _expect_gate_state_keys(gs, enabled=True)
    assert gs["epoch"] >= 1
    assert gs["rate_per_min"] == 600 and gs["burst"] == 50
