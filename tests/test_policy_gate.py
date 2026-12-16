"""G01-policy（l0.2）：egress_gate/server 嚴格驗證器＋正規化 effective sha。

正典：SPEC §6.7.2／提案 §2。紅基線（實作前）：現行 validate() 對 egress_gate
回「頂層未知鍵」→ 本檔多數案紅。逐案失敗即印種子（本檔無隨機）。
"""
import hashlib

import pytest

from egressd.policy import PolicyError, canonical_sha256, load, validate


def base_policy(**over):
    p = {
        "version": 1,
        "buckets": {"fixture": {"rate_per_min": 60, "burst": 10,
                                 "concurrency": 2, "daily": 100}},
        "domains": {"127.0.0.1": "fixture"},
    }
    p.update(over)
    return p


GATE = {"rate_per_min": 480, "burst": 240}


def written(pol):
    """走 load() 取得 effective（補齊預設值）視圖。"""
    import tempfile
    import yaml
    import os
    d = tempfile.mkdtemp()
    pth = os.path.join(d, "b.yaml")
    with open(pth, "w", encoding="utf-8") as f:
        yaml.safe_dump(pol, f, allow_unicode=True)
    pol2, _ = load(pth)
    return pol2


def ok_gate(**over):
    g = dict(GATE)
    g.update(over)
    return g


class TestGateKeys:
    def test_absent_or_null_means_disabled(self):
        assert written(base_policy())["egress_gate"] is None
        assert written(base_policy(egress_gate=None))["egress_gate"] is None

    def test_rate_burst_required(self):
        for miss in ({"burst": 240}, {"rate_per_min": 480}, {}):
            with pytest.raises(PolicyError):
                validate(base_policy(egress_gate=miss))

    def test_rate_range_and_nan(self):
        for bad in (0, -1, 600000.001, float("nan"), float("inf")):
            with pytest.raises(PolicyError):
                validate(base_policy(egress_gate=ok_gate(rate_per_min=bad)))

    def test_burst_strict_integer(self):
        # 提案 §2：float 64.0 與 true 都非法（現行 _num 會放過 64.0）
        for bad in (64.0, True, "64", float("nan")):
            with pytest.raises(PolicyError):
                validate(base_policy(egress_gate=ok_gate(burst=bad)))

    def test_waiter_bounds_and_cross_field(self):
        # total=488 需 max_workers ≥ 512（跨欄界，提案 §2）
        validate(base_policy(egress_gate=ok_gate(
            max_waiters_total=488, max_waiters_per_bucket=488),
            server={"max_workers": 512, "max_connections": 1024}))
        with pytest.raises(PolicyError):
            validate(base_policy(egress_gate=ok_gate(max_waiters_total=489)))
        with pytest.raises(PolicyError):
            validate(base_policy(egress_gate=ok_gate(max_waiters_total=0)))
        with pytest.raises(PolicyError):
            validate(base_policy(egress_gate=ok_gate(
                max_waiters_total=32, max_waiters_per_bucket=33)))
        with pytest.raises(PolicyError):
            validate(base_policy(egress_gate=ok_gate(
                max_waiters_per_bucket=32.0)))

    def test_unknown_gate_key(self):
        with pytest.raises(PolicyError):
            validate(base_policy(egress_gate=ok_gate(sidecar=True)))


class TestServerKeys:
    def test_defaults_depend_on_gate(self):
        # 未宣告 server：依啟用狀態補預設（280/640 或 64/128）
        off = written(base_policy())
        assert off["server"]["max_workers"] == 64
        assert off["server"]["max_connections"] == 128
        on = written(base_policy(egress_gate=ok_gate()))
        assert on["server"]["max_workers"] == 280
        assert on["server"]["max_connections"] == 640
        assert on["egress_gate"]["max_waiters_total"] == 256
        assert on["egress_gate"]["max_waiters_per_bucket"] == 32

    def test_worker_lt_total_plus_24_when_enabled(self):
        with pytest.raises(PolicyError):
            validate(base_policy(egress_gate=ok_gate(max_waiters_total=256),
                                 server={"max_workers": 279}))

    def test_connections_lt_workers_plus_1(self):
        with pytest.raises(PolicyError):
            validate(base_policy(server={"max_workers": 64,
                                         "max_connections": 64}))

    def test_server_ranges(self):
        for bad in ({"max_workers": 0}, {"max_workers": 23},      # §2：≥24
                    {"max_workers": 513},
                    {"max_connections": 1}, {"max_connections": 8193},
                    {"line_read_timeout_s": 0.05}, {"line_read_timeout_s": 31},
                    {"max_request_bytes": 512}, {"max_response_bytes": 4095},
                    {"max_workers": 8.5}, {"unknown": 1}):
            with pytest.raises(PolicyError):
                validate(base_policy(server=bad))

    def test_server_valid_without_gate(self):
        validate(base_policy(server={"max_workers": 128,
                                     "max_connections": 256}))


class TestBucketAndNameTypes:
    def test_numeric_bucket_key_rejected(self):
        with pytest.raises(PolicyError):
            validate({"version": 1, "buckets": {591: {"rate_per_min": 60}}})

    def test_numeric_domain_key_rejected(self):
        with pytest.raises(PolicyError):
            validate(base_policy(domains={80: "fixture"}))

    def test_gate_weight_strict(self):
        for bad in (0, 101, 1.5, True):
            p = base_policy()
            p["buckets"]["fixture"]["gate_weight"] = bad
            with pytest.raises(PolicyError):
                validate(p)
        p = base_policy()
        p["buckets"]["fixture"]["gate_weight"] = 7
        assert validate(p)["buckets"]["fixture"]["gate_weight"] == 7


class TestCanonicalHash:
    def test_64_hex_and_stable_across_key_order(self):
        a = canonical_sha256(base_policy(egress_gate=ok_gate()))
        p2 = base_policy(egress_gate=dict(reversed(list(GATE.items()))))
        assert canonical_sha256(p2) == a
        assert len(a) == 64
        int(a, 16)

    def test_content_sensitivity(self):
        a = canonical_sha256(base_policy(egress_gate=ok_gate()))
        b = canonical_sha256(base_policy(egress_gate=ok_gate(burst=241)))
        assert a != b

    def test_defaults_do_not_change_hash(self):
        # 省略 vs 明示預設值：正規化（load 補齊）後同哈希（effective 語意）
        plain = written(base_policy(egress_gate=ok_gate()))
        explicit = written(base_policy(
            egress_gate=ok_gate(),
            buckets={"fixture": {"rate_per_min": 60, "burst": 10,
                                 "concurrency": 2, "daily": 100,
                                 "gate_weight": 1}}))
        assert canonical_sha256(plain) == canonical_sha256(explicit)

    def test_legacy_short_hash_still_returned(self):
        # load() 前 8 字稽核雜湊保留（相容既有 policy_hash 欄）
        import yaml, tempfile, os
        d = tempfile.mkdtemp()
        pth = os.path.join(d, "b.yaml")
        with open(pth, "w", encoding="utf-8") as f:
            yaml.safe_dump(base_policy(), f)
        pol, sha8 = load(pth)
        assert len(sha8) == 8
        assert sha8 == hashlib.sha256(open(pth, "rb").read()).hexdigest()[:8]
