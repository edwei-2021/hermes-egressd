"""第 5 步 C（提案 §8）：staged 熱重載＝intent→GEP(fsync)→可見轉換→清 intent。

紅基準（本刀之前實測失敗點）：
  1. 啟用閘下改檔只換記憶體：rate/burst 不生效、journal 無 GEP、重啟才對；
  2. 運行中政策冒出 egress_gate：NullStore 照樣套用（應整檔拒收）；
  3. 閘下世代超限：舊路徑走記憶體回滾，但 staged 路徑若先寫 intent/GEP
     再失敗＝留待決檔（本刀要求先驗、連 intent 都不寫）。
"""
import json
import os

import pytest
import yaml

from egressd import core as core_mod
from test_gate_state import Boot, gate_policy


class WBoot(Boot):
    """Boot＋改政策檔∕查待決意圖兩個助手。"""

    def write(self, pol):
        (self.tmp / "policy.yaml").write_text(yaml.safe_dump(pol),
                                              encoding="utf-8")

    def load_intent(self):
        p = os.path.join(self.state_dir, "transition-intent.json")
        if not os.path.exists(p):
            return None
        with open(p, encoding="utf-8") as f:
            return json.load(f)


def two_bucket(pol):
    pol = json.loads(json.dumps(pol))
    pol["buckets"]["extra"] = {"rate_per_min": 6000, "burst": 100,
                               "concurrency": 50, "protected": False}
    return pol


def test_runtime_gate_reload_writes_gep_and_survives_restart(tmp_path):
    b = WBoot(tmp_path)
    pol = gate_policy(rate=6000.0, burst=5)
    gov = b.boot(pol)
    assert gov.gate.enabled and gov.gate.epoch == 1
    pol2 = json.loads(json.dumps(pol))
    pol2["egress_gate"] = {"rate_per_min": 12000, "burst": 10}
    b.write(pol2)
    gov.reload_if_changed()
    assert gov.gate.rate_per_min == 12000.0 and gov.gate.burst == 10
    assert gov.gate.epoch == 2
    assert len(b.events("G")) == 2
    assert b.events("G")[-1]["action"] == "reload"
    assert b.load_intent() is None
    assert "gate_reloaded" in b.audit_events()
    b.close()
    gov2 = b.boot(pol2)                      # 重啟：GEP 重放重建，不再補轉換
    assert gov2.gate.rate_per_min == 12000.0 and gov2.gate.epoch == 2
    assert len(b.events("G")) == 2
    b.close()


def test_staged_cap_exceeded_writes_nothing(tmp_path, monkeypatch):
    b = WBoot(tmp_path)
    gov = b.boot(gate_policy(rate=6000.0, burst=5))
    monkeypatch.setattr(core_mod, "MAX_GENERATIONS_PER_NAME", 0)  # 新代一律超限
    b.write(two_bucket(gate_policy(rate=6000.0, burst=5)))
    gov.reload_if_changed()
    assert "extra" not in gov.state                     # 整檔未套用
    assert gov.gate.epoch == 1                          # 無轉換
    assert len(b.events("G")) == 1
    assert b.load_intent() is None                      # 連 intent 都不寫
    assert gov.gate.journal_ok is True
    assert "policy_reload_failed" in b.audit_events()
    b.close()


def test_runtime_enable_gate_via_file(tmp_path):
    b = WBoot(tmp_path)
    gov = b.boot(gate_policy(gate=False))
    assert not gov.gate.enabled and gov.gate.epoch == 0
    b.write(gate_policy(rate=6000.0, burst=5))
    gov.reload_if_changed()
    assert gov.gate.enabled and gov.gate.epoch == 1
    assert gov.gate.tokens == 5.0                       # 啟用＝滿新 burst
    assert "gate_enabled" in b.audit_events()
    b.close()


def test_runtime_disable_gate_via_file(tmp_path):
    b = WBoot(tmp_path)
    gov = b.boot(gate_policy(rate=6000.0, burst=5))
    b.write(gate_policy(gate=False))
    gov.reload_if_changed()
    assert not gov.gate.enabled and gov.gate.epoch == 2
    assert len(b.events("G")) == 2 and b.events("G")[-1]["gate"] is None
    assert "gate_disabled" in b.audit_events()
    pid = gov.acquire("fixture", "op")["permit"]["permit_id"]
    assert gov.complete(pid, outcome={"http_status": 200})["ok"]
    b.close()
    gov2 = b.boot(gate_policy(gate=False))              # 重啟維持停用
    assert not gov2.gate.enabled and len(b.events("G")) == 2
    b.close()


def test_nullstore_gate_appearing_is_rejected(tmp_path):
    from egressd.audit import AuditLog
    from egressd.core import Governor
    from egressd.statestore import NullStore
    import yaml
    pf = tmp_path / "policy.yaml"
    pol = gate_policy(gate=False)
    pf.write_text(yaml.safe_dump(pol), encoding="utf-8")
    audit = AuditLog(str(tmp_path / "a.jsonl"))
    gov = Governor(str(pf), audit, seed=0, store=NullStore())
    old_hash = gov.policy_hash
    pf.write_text(yaml.safe_dump(gate_policy(rate=6000.0, burst=5)),
                  encoding="utf-8")
    gov.reload_if_changed()
    assert gov.policy_hash == old_hash                  # 整檔拒收
    assert not gov.gate.enabled
    with open(audit.path, encoding="utf-8") as f:
        assert "policy_reload_failed" in f.read()
