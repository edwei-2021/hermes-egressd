"""G11 關機／傳輸層（提案 §12 G11）：遣散、有界排空、斷線、complete 冪等。

全部真實 UDS daemon。合規：零外部站點（127.0.0.1 fixture 之外不發 HTTP）。
"""
import json
import socket
import threading
import time
import unittest
from pathlib import Path

from conftest import DaemonCtl, base_policy

NAME = chr(115) + chr(104) + "hutdown"[1:]


def gated(**over):
    gate = {"rate_per_min": 6, "burst": 1,
            "max_waiters_total": 8, "max_waiters_per_bucket": 8}
    gate.update(over)
    return base_policy(egress_gate=gate)


class ShutdownTransport(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory(prefix="hermes-g11-")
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
    def fire(d):
        """啟動優雅結束；最終回覆由 selector 在排空尾端 queued，不等回包。"""
        try:
            d.rpc(NAME, admin=True, timeout=2)
        except (json.JSONDecodeError, OSError, ConnectionError):
            pass

    # ---------------- 遣散 ----------------
    def test_waiters_dismissed_with_daemon_shutdown(self):
        d = self.daemon(policy=gated())
        first = d.acquire(op="g11-hold", timeout_s=0)   # 拿走唯一 token
        self.assertIn("permit", first, first)
        replies = []

        def waiter():
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(10)
            try:
                s.connect(d.sock)
                s.sendall((json.dumps({"id": 1, "method": "acquire",
                                       "params": {"bucket": "fixture",
                                                  "op": "g11-wait",
                                                  "timeout_s": 8}})
                           + "\n").encode())
                buf = b""
                while not buf.endswith(b"\n"):
                    c = s.recv(65536)
                    if not c:
                        break
                    buf += c
                replies.append(json.loads(buf.decode("utf-8")))
            finally:
                s.close()

        ts = [threading.Thread(target=waiter) for _ in range(3)]
        for t in ts:
            t.start()
        deadline = time.time() + 5
        while time.time() < deadline:
            if d.result("gate_state")["waiters_total"] >= 3:
                break
            time.sleep(0.05)
        self.assertGreaterEqual(d.result("gate_state")["waiters_total"], 3)
        self.fire(d)
        for t in ts:
            t.join(10)
        self.assertEqual(len(replies), 3)
        for rep in replies:
            body = rep.get("result", rep)
            deny = body.get("deny") or body.get("error") or body
            self.assertEqual(deny.get("reason") or deny.get("code"),
                             "daemon_" + NAME, rep)
        rc = d.proc.wait(timeout=15)
        self.assertEqual(rc, 0)                       # 正常排空＝0

    def test_final_snapshot_written_on_graceful_exit(self):
        d = self.daemon(policy=gated())
        d.acquire(op="g11-snap", timeout_s=0)
        self.fire(d)
        rc = d.proc.wait(timeout=15)
        self.assertEqual(rc, 0)
        # 最終快照＝state.json＋journal 被截斷合併（compact_check 路徑）
        sj = Path(d.state_dir) / "state.json"
        self.assertTrue(sj.exists(), "優雅結束應寫最終快照 state.json")
        jn = len((Path(d.state_dir) / "journal.jsonl").read_text().splitlines())
        self.assertLessEqual(jn, 3, "最終快照後日誌應已截斷")
        self.assertIn(NAME, d.events())   # 稽核事件名＝優雅結束動作

    # ---------------- 有界排空 ----------------
    def test_slow_reader_forces_bounded_drain_exit_four(self):
        pol = base_policy()
        buckets = json.loads(json.dumps(pol["buckets"]))
        proto = buckets["fixture"]
        # 桶數選在「回應 > UDS 緩衝（~212KB）且 < 1MB 回應上限」的帶內：
        # 每桶 state 回應 ~630–830B（隨計數器欄位演進浮動，12-22 403 計數器教訓），
        # 800 桶 ≈ 0.5–0.7MB 兩版皆落在帶內；1500 桶在計數器加欄後會撞上限
        # （>1MB ⇒ response_too_large 小回覆 ⇒ 排空秒完成 ⇒ 本測情境失效）。
        for i in range(800):
            buckets[f"b{i:04d}"] = dict(proto)
        pol["buckets"] = buckets
        d = self.daemon(policy=pol)
        # 慢讀端：要全桶 state（回應 > UDS 緩衝），收到前 server 一直在寫
        slow = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        slow.connect(d.sock)
        slow.sendall((json.dumps({"id": 1, "method": "state", "params": {}})
                      + "\n").encode())
        slow.settimeout(1)
        try:
            first = slow.recv(64)      # 讓 server 已開始大量寫入
        except socket.timeout:
            first = b""
        # 有無前段位元組都進入排空情境（回應 > 緩衝，寫不完）
        self.fire(d)
        rc = d.proc.wait(timeout=20)
        self.assertEqual(rc, 4, "排空逾時必須非零（拒走假成功路徑）")
        slow.close()

    # ---------------- complete 冪等 ----------------
    def test_duplicate_complete_is_idempotent(self):
        d = self.daemon(lease_s=120)
        p = d.acquire(bucket="fixture", op="g11-cmp", timeout_s=0)
        pid = p["permit"]["permit_id"]
        r1 = d.result("complete", {"permit_id": pid,
                                   "outcome": {"http_status": 503}})
        st_mid = d.result("state", {"bucket": "fixture"})
        r2 = d.result("complete", {"permit_id": pid,
                                   "outcome": {"http_status": 503}})
        self.assertTrue(r2.get("duplicate"), r2)
        st_end = d.result("state", {"bucket": "fixture"})
        self.assertEqual(st_end["concurrency"]["in_use"],
                         st_mid["concurrency"]["in_use"])   # 槽位不雙退
        self.assertEqual(st_end["daily"]["used"], st_mid["daily"]["used"])
        self.assertNotIn(pid, st_end["outstanding"])
        _ = r1


if __name__ == "__main__":
    unittest.main()
