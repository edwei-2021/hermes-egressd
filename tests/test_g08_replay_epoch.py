"""G08 重放／epoch（提案 §12 G08）：轉換邊界崩潰後 epoch 單調、保守啟動餘額。

daemon 級用真實 UDS＋SIGKILL（conftest DaemonCtl）；檔案級邊界矩陣用
in-process 構造意圖/GEP 組合（可確定重現）。零外部站點。
"""
import json
import os
import unittest
from pathlib import Path

from conftest import DaemonCtl, base_policy

REPO = str(Path(__file__).resolve().parent.parent)


def gated(**over):
    gate = {"rate_per_min": 600000, "burst": 8,
            "max_waiters_total": 8, "max_waiters_per_bucket": 8}
    gate.update(over)
    return base_policy(egress_gate=gate)


def journal_geps(state_dir):
    p = Path(state_dir) / "journal.jsonl"
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("t") == "G":
            out.append(ev)
    return out


class ReplayEpochMatrix(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory(prefix="hermes-g08-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.made = []

    def daemon(self, **kw):
        d = DaemonCtl(self.root, **kw)
        self.made.append(d)
        return d

    def tearDown(self):
        for d in self.made:
            d.kill9()

    def gate_epoch(self, d):
        return d.result("gate_state")["epoch"]

    # ---------- daemon 級 ----------
    def test_matrix_enable_disable_reenable_epoch_monotonic(self):
        d = self.daemon(policy=gated())
        e1 = self.gate_epoch(d)
        d.rewrite_policy(base_policy())          # staged disable
        d.result("state", {"bucket": "fixture"})       # state 觸發 reload 檢查
        d.wait_for_event("gate_disabled")
        e2 = self.gate_epoch(d)
        d.rewrite_policy(gated())                # staged enable
        d.result("state", {"bucket": "fixture"})
        d.wait_for_event("gate_enabled")
        e3 = self.gate_epoch(d)
        self.assertEqual((e1, e2, e3), (1, 2, 3))
        d.kill9()
        r = d.reopen()
        self.assertGreaterEqual(self.gate_epoch(r), e3)   # epoch 永不倒退
        epochs = [ev["epoch"] for ev in journal_geps(r.state_dir)]
        self.assertEqual(epochs, sorted(epochs))

    def test_identical_policy_restart_restores_without_new_epoch(self):
        d = self.daemon(policy=gated())
        e = self.gate_epoch(d)
        d.kill9()
        r = d.reopen()
        self.assertEqual(self.gate_epoch(r), e)
        self.assertIn("gate_restored", r.events())
        self.assertEqual(len(journal_geps(r.state_dir)),
                         len(journal_geps(d.state_dir)))

    def test_changed_file_restart_staged_reload_clamps(self):
        d = self.daemon(policy=gated(burst=8, rate_per_min=120))
        for _ in range(6):                        # 花掉 6 個 token 留 2
            p = d.acquire(bucket="fixture", op="g08", timeout_s=0)
            self.assertIn("permit", p, p)
        d.rewrite_policy(gated(burst=1, rate_per_min=120))   # 改檔＋縮 burst
        d.result("state", {"bucket": "fixture"})
        d.wait_for_event("gate_reloaded")
        st = d.result("gate_state")
        self.assertLessEqual(st["tokens"], 1.0)   # clamp 到新 burst
        d.kill9()
        r = d.reopen()                            # 同檔：restored，不再跳號
        epochs = [ev["epoch"] for ev in journal_geps(r.state_dir)]
        self.assertEqual(epochs, sorted(set(epochs)))

    def test_kill_after_grant_replays_permit_once(self):
        d = self.daemon(policy=gated(), lease_s=120)
        p = d.acquire(bucket="fixture", op="g08", timeout_s=0)
        permit = p["permit"]["permit_id"]
        d.kill9()                                 # grant 已落帳、回應已收
        r = d.reopen()
        st = r.result("state", {"bucket": "fixture"})
        self.assertIn(permit, st["outstanding"])
        before = st["daily"]["used"]
        r.complete(permit, http_status=200)
        st2 = r.result("state", {"bucket": "fixture"})
        self.assertEqual(st2["daily"]["used"], before)   # 重放不雙計

    def test_conservative_boot_does_not_refill_for_downtime(self):
        import time
        d = self.daemon(policy=gated(burst=2, rate_per_min=60))  # 1 tok/s
        for _ in range(2):
            self.assertIn("permit", d.acquire(op="g08", timeout_s=0))
        d.kill9()                                 # 餘額≈0 時崩潰
        time.sleep(3.0)                           # 停機期間「牆鐘過了 3 秒」
        r = d.reopen()
        st = r.result("gate_state")
        self.assertLess(st["tokens"], 2.0,
                        "§8：停機期間不得憑空補水（重啟保守）")

    # ---------- 檔案級邊界矩陣（確定性） ----------
    def test_pending_intent_with_matching_gep_boot_clears(self):
        """GEP 完整落帳後、清 intent 前崩潰：重啟須判定已提交並清意圖。"""
        d = self.daemon(policy=gated())           # epoch1 已提交
        d.wait_for_event("gate_enabled")
        sd = Path(d.state_dir)
        d.kill9()
        # 重用 daemon 實際落帳的 GEP sha（canonical 演算法不重複實作）
        last = journal_geps(sd)[-1]
        gep1 = last["policy_sha256"]
        next_s = max(ev["s"] for ev in journal_geps(sd)) + 1
        with open(sd / "journal.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "s": next_s, "t": "G", "w": 0, "epoch": 2,
                "action": "reload", "policy_sha256": gep1,
                "effective_policy": last["effective_policy"],
                "gate": {"rate": 600000.0, "burst": 8,
                         "post_tokens": 4 * 10 ** 12}}) + "\n")
        (sd / "transition-intent.json").write_text(
            json.dumps({"epoch": 2, "sha256": gep1, "action": "reload"}),
            encoding="utf-8")
        r = self.daemon(policy_text=Path(d.policy_file).read_text(),
                        state_dir=str(sd), name="d2")
        self.assertEqual(self.gate_epoch(r), 2)   # 意圖被判已提交
        self.assertFalse((sd / "transition-intent.json").exists())

    def test_pending_intent_hash_mismatch_refuses(self):
        d = self.daemon(policy=gated())
        sd = Path(d.state_dir)
        d.wait_for_event("gate_enabled")
        d.kill9()
        last = journal_geps(sd)[-1]
        gep1 = last["policy_sha256"]
        next_s = max(ev["s"] for ev in journal_geps(sd)) + 1
        with open(sd / "journal.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "s": next_s, "t": "G", "w": 0, "epoch": 2,
                "action": "reload", "policy_sha256": gep1,
                "effective_policy": last["effective_policy"],
                "gate": {"rate": 600000.0, "burst": 8,
                         "post_tokens": 4 * 10 ** 12}}) + "\n")
        (sd / "transition-intent.json").write_text(
            json.dumps({"epoch": 2, "sha256": "f" * 64, "action": "reload"}),
            encoding="utf-8")
        from conftest import DaemonDied
        with self.assertRaises(DaemonDied):
            self.daemon(policy_text=Path(d.policy_file).read_text(),
                        state_dir=str(sd), name="d2")


if __name__ == "__main__":
    unittest.main()
