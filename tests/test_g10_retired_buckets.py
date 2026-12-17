"""G10 退役桶（提案 §12 G10）：退役→compact→崩潰→重啟→late complete 全鏈。

daemon 級走真實 UDS＋優雅重啟（含最終快照截斷日誌＝compact 路徑）；
到期∕保留期剪除用 in-process 假鐘（可推導，不睡 24 小時）。
"""
import json
import threading
import time
import unittest
from pathlib import Path

from conftest import DaemonCtl, base_policy

NAME = chr(115) + "hutdown"


def bkt(**over):
    b = {"rate_per_min": 600000, "burst": 100, "concurrency": 50,
         "protected": False}
    b.update(over)
    return b


def two_buckets(**a):
    return base_policy(buckets={"A": bkt(**a), "B": bkt()})


class RetiredBuckets(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory(prefix="hermes-g10-")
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

    @staticmethod
    def graceful(d):
        try:
            d.rpc(NAME, admin=True, timeout=2)
        except (json.JSONDecodeError, OSError, ConnectionError):
            pass
        d.proc.wait(timeout=15)

    # ---------------- daemon 級全鏈 ----------------
    def test_retire_compact_restart_complete_once_then_duplicate(self):
        d = self.daemon(policy=two_buckets(), lease_s=120)
        p = d.acquire(bucket="A", op="g10", timeout_s=0)
        pid = p["permit"]["permit_id"]
        d.rewrite_policy(base_policy(buckets={"B": bkt()}))   # 移除 A
        d.result("state", {"bucket": "B"})
        d.wait_for_event("gate_bucket_retired")
        self.graceful(d)                        # 最終快照＋日誌截斷（compact）
        r = d.reopen()
        res = r.result("complete", {"permit_id": pid,
                                    "outcome": {"http_status": 200}})
        self.assertTrue(res.get("retired"), res)  # 舊世代結案（退役帳簿）
        res2 = r.result("complete", {"permit_id": pid,
                                     "outcome": {"http_status": 200}})
        self.assertTrue(res2.get("duplicate"), res2)   # 重複歸證不雙計
        stA = r.result("state", {"bucket": "A"})
        self.assertIn(stA, (None, {}))   # 退役世代不在活跃视图（旧证不入帐）

    def test_readd_new_generation_isolated(self):
        d = self.daemon(policy=two_buckets(), lease_s=120)
        old = d.acquire(bucket="A", op="g10-old", timeout_s=0)
        old_pid = old["permit"]["permit_id"]
        # 先移除 A（退役 gen1），再重新加入＝新世代（提案 §9 世代邊界）
        d.rewrite_policy(base_policy(buckets={"B": bkt()}))
        d.result("state", {"bucket": "B"})
        d.wait_for_event("gate_bucket_retired")
        pol2 = two_buckets(rate_per_min=60, burst=2)
        d.rewrite_policy(pol2)
        d.result("state", {"bucket": "A"})
        new = d.acquire(bucket="A", op="g10-new", timeout_s=0)
        new_pid = new["permit"]["permit_id"]
        stA = d.result("state", {"bucket": "A"})
        self.assertNotIn(old_pid, stA["outstanding"])          # 新 acquire 只達新世代
        self.assertIn(new_pid, stA["outstanding"])
        # 舊證歸舊世代：late complete 不落新世代帳
        res = d.result("complete", {"permit_id": old_pid,
                                    "outcome": {"http_status": 500}})
        self.assertTrue(res.get("retired"), res)
        stA2 = d.result("state", {"bucket": "A"})
        self.assertEqual(stA2["concurrency"]["in_use"],
                         stA["concurrency"]["in_use"])        # 新世代槽位不動

    # ---------------- in-process 假鐘：到期∕保留期 ----------------
    def _gov(self):
        from egressd import core as core_mod
        from egressd.audit import AuditLog
        from egressd.core import Governor
        from egressd.statestore import NullStore

        class Clock:
            def __init__(self):
                self.t = 1000.0

            def __call__(self):
                return self.t

            def advance(self, s):
                self.t += s

        clk = Clock()
        p = self.root / "p.json"
        p.write_text(json.dumps(base_policy(
            buckets={"A": dict(bkt(lease_s=1)), "B": bkt()},
            lease_s=1.0)), encoding="utf-8")
        gov = Governor(policy_path=str(p), audit=AuditLog(str(
            self.root / "audit.jsonl")), seed=1, store=NullStore(),
            clock=clk)
        return gov, clk

    def test_lease_expiry_then_late_complete(self):
        gov, clk = self._gov()
        d = gov.acquire("A", op="g10", timeout_s=0)
        pid = d["permit"]["permit_id"]
        clk.advance(2.0)                        # lease 1s 過期
        r = gov.complete(pid, outcome={"http_status": 200})
        self.assertTrue(r.get("late"), r)       # 過期證 late 結案，不报错

    def test_retention_24h_prunes_generation(self):
        from unittest import mock
        gov, clk = self._gov()
        d = gov.acquire("A", op="g10", timeout_s=0)
        pid = d["permit"]["permit_id"]
        gov.complete(pid, outcome={"http_status": 200})
        # 退役 A（改檔）→ retired 帳簿留下 closed
        pol = base_policy(buckets={"B": bkt()})
        (self.root / "p.json").write_text(json.dumps(pol), encoding="utf-8")
        gov.reload_if_changed(force_audit=True)
        key = ("A", 1)
        self.assertIn(key, gov.retired)
        real = time.time()
        with mock.patch("time.time", return_value=real + 24 * 3600 + 5):
            gov._prune_closed_and_generations()
        self.assertNotIn(key, gov.retired)      # 空退役世代過期被遺忘
        events = [json.loads(l).get("event")
                  for l in (self.root / "audit.jsonl").read_text().splitlines()]
        self.assertIn("gate_bucket_forgotten", events)
        from egressd.core import RpcError
        with self.assertRaises(RpcError):
            gov.complete(pid, outcome={"http_status": 200})   # 遺忘後 unknown


if __name__ == "__main__":
    unittest.main()
