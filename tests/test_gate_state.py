"""H1-05 第 2 步：全域閘狀態層（GEP／轉換意圖／開機矩陣／定點精度）。

紅基線對照（實作前）：
- 冷啟動啟用：journal 無 t="G" 行 → GEP 斷言失敗；
- intent／部分 GEP 開機：不raise（旧規則無聲丟尾）→ raises 失敗；
- NullStore＋閘：不 raise → raises 失敗；EV_ACQ 無 e/g 欄。
正典：docs/reviews/2026-12-16-h1-05-consolidated-external-proposal.md §8。
"""
from __future__ import annotations

import json
import os
import time

import pytest
import yaml

from egressd.audit import AuditLog
from egressd.core import Governor
from egressd.gate import fx, unfx
from egressd.policy import canonical_sha256
from egressd.statestore import StateError, StateStore


def gate_policy(rate=6000.0, burst=5, gate=True):
    pol = {
        "version": 1, "lease_s": 120,
        "breaker": {"window_s": 60, "trip_count": 2, "base_s": 21600,
                    "max_s": 172800, "jitter": 0.2},
        "buckets": {"fixture": {"rate_per_min": 6000, "burst": 100,
                                "concurrency": 50, "protected": False}},
        "domains": {"127.0.0.1": "fixture"},
        # R1（12-17 專家包）：顯式預留，啟用/停用切換時 effective server
        # 恆等於啟動實際分配（見 conftest.base_policy 同註）。
        "server": {"max_workers": 280, "max_connections": 640},
    }
    if gate:
        pol["egress_gate"] = {"rate_per_min": rate, "burst": burst}
    return pol


class Boot:
    """一組 policy 檔＋state-dir＋audit 的開機環境（可反覆重開）。"""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.govs = []
        self.audits = []

    def boot(self, pol):
        pf = self.tmp / "policy.yaml"
        pf.write_text(yaml.safe_dump(pol), encoding="utf-8")
        audit = AuditLog(str(self.tmp / "audit.jsonl"))
        self.audits.append(audit)
        sd = str(self.tmp / "state")
        gov = Governor(str(pf), audit, seed=0, store=StateStore(sd, audit))
        self.govs.append(gov)
        return gov

    def close(self):
        for g in self.govs:
            g.store.close()
            g._reaper_stop.set()
        self.govs = []

    @property
    def state_dir(self):
        return str(self.tmp / "state")

    def journal(self):
        p = os.path.join(self.state_dir, "journal.jsonl")
        if not os.path.exists(p):
            return []
        return [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()]

    def events(self, kind):
        return [e for e in self.journal() if e["t"] == kind]

    def audit_events(self):
        with open(self.tmp / "audit.jsonl", encoding="utf-8") as f:
            return [json.loads(l)["event"] for l in f if l.strip()]


# ---------- G01：冷啟動啟用必寫 GEP(epoch=1) ----------
def test_cold_start_enable_writes_gep(tmp_path):
    b = Boot(tmp_path)
    gov = b.boot(gate_policy(rate=6000.0, burst=5))
    gep = b.events("G")
    assert len(gep) == 1, "冷啟動啟用必須恰一筆 GEP"
    rec = gep[0]
    assert rec["epoch"] == 1 and rec["action"] == "enable"
    assert rec["gate"]["post_tokens"] == fx(5)
    assert rec["policy_sha256"] == canonical_sha256(gov.policy)
    assert len(rec["policy_sha256"]) == 64
    assert gov.gate.enabled and gov.gate.epoch == 1
    assert gov.gate.tokens == pytest.approx(5.0)
    assert "gate_enabled" in b.audit_events()
    b.close()


# ---------- 重啟政策未變：只 restore，不再寫 GEP ----------
def test_restart_same_policy_restores(tmp_path):
    b = Boot(tmp_path)
    pol = gate_policy()
    b.boot(pol)
    b.close()
    gov2 = b.boot(pol)
    assert len(b.events("G")) == 1, "政策未變的重啟不得再寫 GEP"
    assert gov2.gate.epoch == 1 and gov2.gate.enabled
    assert "gate_restored" in b.audit_events()
    b.close()


# ---------- 政策檔變動：reload 新 epoch、挾到新 burst ----------
def test_policy_change_triggers_reload_gep(tmp_path):
    b = Boot(tmp_path)
    gov = b.boot(gate_policy(rate=6000.0, burst=100))
    gov.acquire("fixture", "op", timeout_s=0)
    tok_before = gov.gate.tokens
    b.close()
    gov2 = b.boot(gate_policy(rate=12000.0, burst=3))
    gep = b.events("G")
    assert [r["epoch"] for r in gep] == [1, 2]
    assert gep[1]["action"] == "reload"
    assert gov2.gate.epoch == 2 and gov2.gate.rate_per_min == 12000.0
    assert gov2.gate.tokens <= 3.0 + 1e-9, "reload 後必須挾到新 burst"
    b.close()


# ---------- 停機不補水（保守 rebase） ----------
def test_no_refill_downtime(tmp_path):
    b = Boot(tmp_path)
    gov = b.boot(gate_policy(rate=60000.0, burst=1000))   # 1000 令牌/秒
    t0 = time.monotonic()
    for _ in range(5):
        gov.acquire("fixture", "op", timeout_s=0)
    tok = gov.gate.tokens
    elapsed = time.monotonic() - t0
    # 可推導信封：初始 1000 − 5 張證＋領證窗口內的牆鐘補水（1000/s×Δt）。
    # 定值上限（996）在慢機上會假紅，故以實測 Δt 推容許量。
    assert tok < 1000.0 - 5.0 + 1000.0 * elapsed + 1e-6
    b.close()
    time.sleep(0.5)                                        # 停機 0.5s＝+500 水
    gov2 = b.boot(gate_policy(rate=60000.0, burst=1000))
    assert gov2.gate.tokens < 999.0, "停機期間牆鐘補水＝違反保守 rebase"
    assert gov2.gate.tokens > tok - 1.0
    b.close()


# ---------- 定點序列化：EV_ACQ 帶 epoch＋整數 post-balance ----------
def test_acquire_records_epoch_and_fixed_balance(tmp_path):
    b = Boot(tmp_path)
    gov = b.boot(gate_policy(rate=6000.0, burst=5))
    out = gov.acquire("fixture", "op", timeout_s=0)
    assert "permit" in out
    acq = b.events("a")[-1]
    assert acq["e"] == 1
    assert isinstance(acq["g"], int), "全局水落盤必為定點整數"
    assert acq["g"] == fx(4), "滿水 5 領 1 張後餘額必恰 4（上限不超發）"
    b.close()


# ---------- NullStore＋啟用閘：拒絕啟動 ----------
def test_gate_requires_state_dir(tmp_path):
    pf = tmp_path / "policy.yaml"
    pf.write_text(yaml.safe_dump(gate_policy()), encoding="utf-8")
    audit = AuditLog(str(tmp_path / "audit.jsonl"))
    with pytest.raises(StateError):
        Governor(str(pf), audit, seed=0)     # store=None → NullStore


# ---------- intent 相符＋GEP 完整：正常復原並清 intent ----------
def test_intent_matching_gep_clears(tmp_path):
    b = Boot(tmp_path)
    gov = b.boot(gate_policy())
    sha = gov.gate.policy_sha256
    with open(os.path.join(b.state_dir, "transition-intent.json"), "w") as f:
        json.dump({"epoch": 1, "sha256": sha, "action": "enable"}, f)
    b.close()
    gov2 = b.boot(gate_policy())
    assert gov2.gate.epoch == 1 and gov2.gate.enabled
    assert not os.path.exists(os.path.join(b.state_dir,
                                           "transition-intent.json"))
    b.close()


# ---------- intent 無對應 GEP：拒服 ----------
def test_intent_without_gep_refuses(tmp_path):
    b = Boot(tmp_path)
    b.boot(gate_policy())
    with open(os.path.join(b.state_dir, "transition-intent.json"), "w") as f:
        json.dump({"epoch": 99, "sha256": "0" * 64, "action": "reload"}, f)
    b.close()
    with pytest.raises(StateError):
        b.boot(gate_policy())
    b.close()


# ---------- intent 損壞：拒服 ----------
def test_corrupt_intent_refuses(tmp_path):
    b = Boot(tmp_path)
    b.boot(gate_policy())
    with open(os.path.join(b.state_dir, "transition-intent.json"), "w") as f:
        f.write("{not json")
    b.close()
    with pytest.raises(StateError):
        b.boot(gate_policy())
    b.close()


# ---------- 部分 GEP 末行：絕不可當普通尾巴丟 ----------
def test_partial_gep_tail_refuses(tmp_path):
    b = Boot(tmp_path)
    b.boot(gate_policy())
    with open(os.path.join(b.state_dir, "journal.jsonl"), "a") as f:
        full = json.dumps({"s": 999, "t": "G", "w": time.time(),
                           "epoch": 2, "action": "reload",
                           "policy_sha256": "0" * 64,
                           "effective_policy": gate_policy(),
                           "gate": {"rate": 1.0, "burst": 1,
                                    "post_tokens": fx(1)}})
        f.write(full[: len(full) // 2])          # 截一半：無換行
    b.close()
    with pytest.raises(StateError):
        b.boot(gate_policy())
    b.close()


# ---------- 普通末行截斷（無 intent）：仍走 H0-02 丟棄規則 ----------
def test_plain_truncation_still_dropped(tmp_path):
    b = Boot(tmp_path)
    b.boot(gate_policy())
    with open(os.path.join(b.state_dir, "journal.jsonl"), "a") as f:
        f.write('{"s":998,"t":"d","w":1.0,')     # 非 GEP 的撕裂尾
    b.close()
    gov = b.boot(gate_policy())                  # 應正常啟服
    assert "journal_tail_dropped" in b.audit_events()
    b.close()


# ---------- l0.1 快照遷移 l0.2 ----------
def test_migrate_l01_snapshot(tmp_path):
    sd = tmp_path / "state"
    sd.mkdir()
    snap = {"state_version": "l0.1", "ts_w": time.time(), "seq_applied": 0,
            "buckets": {}}
    (sd / "state.json").write_text(json.dumps(snap), encoding="utf-8")
    b = Boot(tmp_path)
    b.boot(gate_policy(gate=False))              # 遷移不得順手啟用
    new = json.loads((sd / "state.json").read_text(encoding="utf-8"))
    assert new["state_version"] == "l0.2"
    assert "state_migrated" in b.audit_events()
    assert len(b.events("G")) == 0, "未啟用閘的遷移不得寫 GEP"
    b.close()


# ---------- EV_ACQ 引用未知 epoch：拒服 ----------
def test_acq_epoch_mismatch_refuses(tmp_path):
    b = Boot(tmp_path)
    gov = b.boot(gate_policy())
    gov.acquire("fixture", "op", timeout_s=0)
    b.close()
    jp = os.path.join(b.state_dir, "journal.jsonl")
    lines = [l for l in open(jp, encoding="utf-8") if l.strip()]
    lines = [l.replace('"e":1', '"e":7') for l in lines]
    with open(jp, "w", encoding="utf-8") as f:
        f.writelines(lines)
    with pytest.raises(StateError):
        b.boot(gate_policy())
    b.close()


# ---------- disable 轉換：gate=null、epoch+1、之後政策拿掉閘可正常開機 ----------
def test_disable_transition_and_boot_without_gate(tmp_path):
    b = Boot(tmp_path)
    gov = b.boot(gate_policy())
    b.close()
    gov2 = b.boot(gate_policy())
    gov2.store.transition(
        gov2, "disable", sha256=canonical_sha256(gov2.policy),
        effective=gov2.policy, post_tokens=None)
    gep = b.events("G")
    assert gep[-1]["epoch"] == 2 and gep[-1]["action"] == "disable"
    assert gep[-1]["gate"] is None
    assert not gov2.gate.enabled and gov2.gate.epoch == 2
    ep = gov2.gate.epoch
    b.close()
    gov3 = b.boot(gate_policy(gate=False))       # 檔拿掉閘：不得炸
    assert gov3.gate.epoch == ep and not gov3.gate.enabled
    assert gov3.acquire("fixture", "op", timeout_s=0).get("permit")
    b.close()


# ---------- 定點工具往返 ----------
def test_fixed_point_roundtrip():
    for x in (0.0, 1.0, 0.000000000001, 999999.123456789012):
        assert unfx(fx(x)) == pytest.approx(x, abs=1e-12)
    assert isinstance(fx(1 / 3), int)


# ---------- 水線：全局無水 → global_rate_exhausted 且不耗本地／探測 ----------
def test_global_exhausted_reason(tmp_path):
    b = Boot(tmp_path)
    gov = b.boot(gate_policy(rate=0.0001, burst=1))   # 幾乎不補水
    ok = gov.acquire("fixture", "op", timeout_s=0)
    assert "permit" in ok
    deny = gov.acquire("fixture", "op", timeout_s=0)
    assert deny["deny"]["reason"] == "global_rate_exhausted"
    assert deny["deny"]["retry_after_s"] is not None
    assert gov.gate.denied == 1
    st = gov.store._serialize_gate(gov, time.monotonic(), time.time())
    assert st["epoch"] == 1 and st["denied"] == 1
    b.close()
