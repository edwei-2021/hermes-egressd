"""G09 日誌故障注入（提案 §12 G09）：意圖/GEP/快照/尾巴各故障點 → 可判定的非零後果。

全部 in-process、離線（127.0.0.1 之外零接觸）；以 monkeypatch 注入故障，
斷言「不帶著未知 epoch 服務」「部分 GEP 拒服」「寫成功才報成功」。
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from egressd import core
from egressd.core import Governor
from egressd.statestore import EV_GEP, StateError, StateStore

REPO = str(Path(__file__).resolve().parent.parent)


class Audit:
    def __init__(self):
        self.events = []

    def emit(self, name, **fields):
        self.events.append((name, fields))

    def names(self):
        return [n for n, _ in self.events]


def gated_policy(burst=8, rate=600000):
    return {"version": 1, "lease_s": 120, "domains": {},
            "buckets": {"a": {"rate_per_min": 60000, "burst": 100,
                              "concurrency": 100, "daily": 1000}},
            "egress_gate": {"rate_per_min": rate, "burst": burst,
                            "max_waiters_total": 8,
                            "max_waiters_per_bucket": 8}}


class JournalFaults(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hermes-g09-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "policy.json"
        self.audit = Audit()

    def governor(self, state="state"):
        self.path.write_text(json.dumps(gated_policy()), encoding="utf-8")
        store = StateStore(str(self.root / state), self.audit)
        g = Governor(str(self.path), self.audit, store=store)
        self.addCleanup(self.stop, g)
        return g

    @staticmethod
    def stop(g):
        g._reaper_stop.set()
        g._reaper.join(timeout=2)
        try:
            g.store.close()
        except (StateError, ValueError, AttributeError):
            pass

    def release(self, g):
        g._reaper_stop.set()
        g._reaper.join(timeout=2)
        try:
            g.store.close()
        except (StateError, ValueError):
            pass

    def reboot_none(self):
        with self.assertRaises(StateError):
            Governor(str(self.path), self.audit,
                     store=StateStore(str(self.root / "state"), self.audit))

    def reboot(self, g, expect_code=None):
        """釋放單寫鎖後重啟；Governor.__init__ 自帶 load，構造即驗收。"""
        g._reaper_stop.set()
        g._reaper.join(timeout=2)
        try:
            g.store.close()
        except (StateError, ValueError):
            pass
        if expect_code is None:
            return Governor(str(self.path), self.audit,
                            store=StateStore(str(self.root / "state"),
                                             self.audit))
        with self.assertRaises(StateError) as cm:
            Governor(str(self.path), self.audit,
                     store=StateStore(str(self.root / "state"), self.audit))
        self.assertEqual(cm.exception.code, expect_code)
        return None

    # ---------- 轉換意圖 ----------
    def test_intent_fsync_failure_changes_nothing(self):
        g = self.governor()
        prev_epoch, prev_enabled = g.gate.epoch, g.gate.enabled
        sha = g.policy_sha256
        real_fsync = os.fsync

        def fail_on_intent(fd):
            # 只擋意圖檔的 fsync（tmp 檔名含 intent）
            try:
                name = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                name = ""
            if "ntent" in name:
                raise OSError(5, "injected intent fsync failure")
            return real_fsync(fd)

        with mock.patch("os.fsync", side_effect=fail_on_intent):
            with self.assertRaises(StateError) as cm:
                g.store.transition(g, "enable", sha256=sha,
                                   effective=g.policy, post_tokens=8.0)
        self.assertEqual(cm.exception.code, "io")
        self.assertEqual(g.gate.epoch, prev_epoch)
        self.assertEqual(g.gate.enabled, prev_enabled)
        self.assertFalse(os.path.exists(self.root / "state" / "transition-intent.json"))
        # 故障解除後同一通道必須可重試成功
        g.store.transition(g, "enable", sha256=sha,
                           effective=g.policy, post_tokens=8.0)
        self.assertEqual(g.gate.epoch, prev_epoch + 1)

    def test_corrupt_intent_refuses_serving(self):
        g = self.governor()
        (self.root / "state" / "transition-intent.json").write_text(
            "{not json", encoding="utf-8")
        self.reboot(g, expect_code="corrupt")

    def test_missing_gep_for_pending_intent_refuses_serving(self):
        g = self.governor()
        (self.root / "state" / "transition-intent.json").write_text(
            json.dumps({"epoch": 7, "sha256": "0" * 64, "action": "enable"}),
            encoding="utf-8")
        self.reboot(g, expect_code="corrupt")

    # ---------- GEP 寫入 ----------
    def test_gep_write_failure_marks_unhealthy_and_blocks_boot(self):
        g = self.governor()
        real_append = g.store.append

        def boom(kind, **fields):
            if kind == EV_GEP:
                raise OSError(5, "injected GEP write failure")
            return real_append(kind, **fields)

        sha = g.policy_sha256
        with mock.patch.object(g.store, "append", side_effect=boom):
            with self.assertRaises(StateError) as cm:
                g.store.transition(g, "enable", sha256=sha,
                                   effective=g.policy, post_tokens=8.0)
        self.assertEqual(cm.exception.code, "io")
        self.assertFalse(g.store.journal_ok)
        self.assertFalse(g.gate.journal_ok)
        self.assertIn("gate_journal_failed", self.audit.names())
        # 意圖在、GEP 不在 → 重啟必拒服（絕不帶著未知 epoch 服務）
        self.reboot(g, expect_code="corrupt")

    def test_partial_gep_tail_refused_on_boot(self):
        g = self.governor()
        nxt = g.gate.epoch + 1
        self.release(g)
        with open(self.root / "state" / "journal.jsonl", "a",
                  encoding="utf-8") as f:
            f.write('{"s":%d,"t":"G","epoch":%d,"action":"enable","eff'
                    % (g.store.seq + 1, nxt))  # 半行 GEP：不可當尾巴丟
        self.reboot_none()

    def test_partial_non_gep_tail_dropped_normally(self):
        g = self.governor()
        self.release(g)
        with open(self.root / "state" / "journal.jsonl", "a",
                  encoding="utf-8") as f:
            f.write('{"s":%d,"t":"a","buc' % (g.store.seq + 1))  # 高頻非 GEP 尾巴：可丟
        g2 = self.reboot(g)        # 構造成功＝正常丟尾規則
        self.assertIn("journal_tail_dropped", self.audit.names())

    def test_corrupt_midjournal_refuses_boot(self):
        g = self.governor()
        g.store.close()
        self.release(g)
        (self.root / "state" / "journal.jsonl").write_text(
            '{"s":1,"t":"X"}\nGARBAGE\n', encoding="utf-8")
        self.reboot_none()

    # ---------- 快照／截日誌 ----------
    def test_snapshot_failure_keeps_previous_state(self):
        g = self.governor()
        g.store.write_snapshot(g, truncate_journal=True)
        before = (self.root / "state" / "state.json").read_bytes()

        def fail_replace(src, dst, **kw):
            if dst.endswith("state.json"):
                raise OSError(5, "injected snapshot rename failure")
            return os.replace(src, dst, **kw)

        before_snap_writes = self.audit.names().count("state_snapshot_written")
        with mock.patch("os.replace", side_effect=fail_replace):
            with self.assertRaises(StateError) as cm:
                g.store.write_snapshot(g, truncate_journal=True)
        self.assertEqual(cm.exception.code, "io")
        self.assertEqual((self.root / "state" / "state.json").read_bytes(),
                         before)
        self.assertEqual(
            self.audit.names().count("state_snapshot_written"),
            before_snap_writes)

    # ---------- 進程級：開機 fail-closed 的出口碼 ----------
    def _run_main(self, state_dir):
        return subprocess.run(
            [sys.executable, "-m", "egressd", "--policy", str(self.path),
             "--socket", str(self.root / "s.sock"),
             "--state-dir", str(state_dir)],
            capture_output=True, text=True, timeout=20, cwd=REPO)

    def test_unwritable_state_dir_exits_nonzero_no_socket(self):
        self.path.write_text(json.dumps(gated_policy()), encoding="utf-8")
        ro = self.root / "ro"
        ro.mkdir()
        os.chmod(ro, 0o500)
        try:
            r = self._run_main(ro)
        finally:
            os.chmod(ro, 0o700)
        self.assertEqual(r.returncode, 3)
        self.assertFalse((self.root / "s.sock").exists())
        self.assertFalse((self.root / "s.sock.admin").exists())

    def test_corrupt_state_exits_three(self):
        self.path.write_text(json.dumps(gated_policy()), encoding="utf-8")
        sd = self.root / "st"
        sd.mkdir()
        (sd / "transition-intent.json").write_text("{broken", encoding="utf-8")
        r = self._run_main(sd)
        self.assertEqual(r.returncode, 3)
        self.assertFalse((self.root / "s.sock").exists())


if __name__ == "__main__":
    unittest.main()
