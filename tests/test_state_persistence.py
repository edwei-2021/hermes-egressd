"""H0-02 狀態持久化：journal＋snapshot＋單寫鎖＋fail-closed（設計稿 §7 驗收案）。

全部走真實 daemon 子程序＋SIGKILL 模擬崩潰（端到端，不打任何外部網站）。
"""
from __future__ import annotations

import json
import os

import pytest
import yaml

from conftest import DaemonCtl, DaemonDied, base_policy

LONG_BREAKER = {"window_s": 60, "trip_count": 2,
                "base_s": 30.0, "max_s": 120.0, "jitter": 0}


@pytest.fixture
def ctl(tmp_path):
    """自管生命週期的 daemon（需要 kill9/reopen 語意的測試用）。"""
    made = []

    def make(**kw):
        d = DaemonCtl(tmp_path, **kw)
        made.append(d)
        return d
    yield make
    for d in made:
        d.kill9()


def _journal_path(ctl_):
    return os.path.join(ctl_.state_dir, "journal.jsonl")


def test_kill9_preserves_daily_breaker_and_permits(ctl):
    """崩潰重啟：daily 用量、熔斷層級與在途證照舊（設計稿 §1 病根驗收）。"""
    d = ctl(policy=base_policy(breaker=LONG_BREAKER), lease_s=60)
    p1 = d.permit()
    p2 = d.permit()
    p3 = d.permit()                 # 故意不歸證：重啟後必須仍在途
    d.complete(p1, http_status=429)
    d.complete(p2, http_status=429)  # 窗內第 2 次 429 → 熔斷 OPEN
    st = d.result("state", {"bucket": "fixture"})
    assert st["breaker"]["level"] == 1 and st["breaker"]["open"]

    d.kill9()
    r = d.reopen()
    st2 = r.result("state", {"bucket": "fixture"})
    assert st2["daily"]["used"] == 3, "重啟後配額被清空＝病根復活"
    assert st2["counters"]["completed"] == 2
    assert st2["counters"]["throttle"] == 2
    assert p3 in st2["outstanding"], "在途證必須跨重啟仍在帳（租約繼續倒數）"
    assert st2["concurrency"]["in_use"] == 1
    assert st2["breaker"]["level"] == 1 and st2["breaker"]["open"], "熔斷不得隨崩潰失憶"
    out = r.rpc("acquire", {"bucket": "fixture", "op": "x", "timeout_s": 0},
                admin=False)
    assert out["result"]["deny"]["reason"] == "breaker_open", \
        "重啟後熔斷必須繼續攔住新請求"


def test_second_instance_refused_exit3(ctl, tmp_path):
    """同 state-dir 第二個 daemon：exit 3（單寫鎖），原 daemon 不受影響。"""
    d = ctl()
    with pytest.raises(DaemonDied) as e:
        DaemonCtl(tmp_path, name="d2", state_dir=d.state_dir)
    assert e.value.code == 3
    assert "locked" in e.value.stderr
    assert d.result("health")["status"] == "ok"   # 原 daemon 仍健康
    with open(tmp_path / "d2.audit.jsonl", encoding="utf-8") as f:
        evs = [json.loads(x)["event"] for x in f if x.strip()]
    assert "second_instance_refused" in evs


def test_corrupt_journal_mid_exit3(ctl):
    """日誌中間被人為損壞 → fail-closed：exit 3＋state_corrupt 稽核。"""
    d = ctl()
    d.permit()
    d.permit()
    d.permit()
    d.kill9()
    jp = _journal_path(d)
    with open(jp, "rb") as f:
        lines = f.read().splitlines(keepends=True)
    assert len(lines) >= 2
    lines[1] = b'{"s":2,"t":"a","b":"fixture","id":###}\n'   # 非法 JSON
    with open(jp, "wb") as f:
        f.writelines(lines)
    with pytest.raises(DaemonDied) as e:
        d.reopen()
    assert e.value.code == 3
    assert "corrupt" in e.value.stderr
    assert "state_corrupt" in d.events()


def test_partial_tail_line_dropped(ctl):
    """只有末行被截斷（寫到一半 kill）→ 丟末行續啟＋journal_tail_dropped。"""
    d = ctl()
    d.permit()
    d.kill9()
    with open(_journal_path(d), "ab") as f:
        f.write(b'{"s":99,"t":"a","b":"fixture","id":"deadbeef"')  # 無換行半行
    r = d.reopen()   # 不應拋 DaemonDied
    assert "journal_tail_dropped" in r.events()
    assert "state_replay" in r.events()


def test_clean_restart_zero_replay_daily_continuous(ctl):
    """優雅關機＝完整快照＋截日誌 → 重啟零重放、daily 續算。"""
    d = ctl()
    p1, p2 = d.permit(), d.permit()
    d.complete(p1)
    d.complete(p2)
    d.stop()                          # shutdown RPC → final snapshot
    with open(_journal_path(d), encoding="utf-8") as f:
        assert f.read() == "", "優雅關機後日誌應已截除"
    r = d.reopen()
    st = r.result("state", {"bucket": "fixture"})
    assert st["daily"]["used"] == 2 and st["counters"]["completed"] == 2
    replay = [x for x in r.audit() if x["event"] == "state_replay"][-1]
    assert replay["snapshot"] is True and replay["lines"] == 0


def test_snapshot_compaction_equivalence(tmp_path, monkeypatch):
    """單元級：壓實＝快照＋截日誌，重啟後狀態與壓實前逐欄位等價。"""
    from egressd.audit import AuditLog
    from egressd.core import Governor
    from egressd.statestore import StateStore
    import egressd.statestore as ss

    pol_file = tmp_path / "p.yaml"
    pol_file.write_text(yaml.safe_dump(base_policy()), encoding="utf-8")
    audit = AuditLog(str(tmp_path / "a.jsonl"))
    sdir = str(tmp_path / "st")

    monkeypatch.setattr(ss, "COMPACT_LINES", 2)   # 閾值調小便于觸發
    g1 = Governor(str(pol_file), audit, seed=0, store=StateStore(sdir, audit))
    a1 = g1.acquire("fixture", "op")["permit"]["permit_id"]
    g1.acquire("fixture", "op")
    g1.acquire("fixture", "op")
    g1.complete(a1, outcome={"http_status": 404})
    g1.store.compact_check(g1)            # 等同 reaper tick 所為
    snap_p = os.path.join(sdir, "state.json")
    assert os.path.exists(snap_p), "超閾值未落快照"
    with open(os.path.join(sdir, "journal.jsonl"), encoding="utf-8") as f:
        assert f.read() == "", "壓實後日誌應截除"
    before = g1.state_snapshot("fixture")
    g1._reaper_stop.set()
    g1.store.close()                      # 讓出單寫鎖＝行程結束語意

    g2 = Governor(str(pol_file), audit, seed=0, store=StateStore(sdir, audit))
    after = g2.state_snapshot("fixture")
    for k in ("daily", "counters", "concurrency", "violations"):
        assert before[k] == after[k], f"{k} 壓實前後不一致：{before[k]} vs {after[k]}"
    assert before["outstanding"] == after["outstanding"]
    g2._reaper_stop.set()
    g2.store.close()
