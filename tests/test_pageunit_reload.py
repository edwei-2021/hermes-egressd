"""Page-reload semantics — decision (b), Ed 12-21.

Same-address reload stays ONE page unit (billing canon: bucket token charged
once at the first page_open), but the runaway page_hard_cap is re-armed per
document load: the sidecar re-opens the new document request with the new
`page_reload` phase, which zeroes the page's request_count without touching
daily counters, bucket tokens, or in-flight child permits.

All synthetic; no network, no Chromium.
"""
import json
import tempfile
import unittest
from pathlib import Path

import yaml

from egressd.core import Governor
from egressd.statestore import StateStore
from egressd_sidecar.pageunit_classifier import Classifier


def _document(rid, url, rtype="Document"):
    return {"requestId": rid, "frameId": "f1", "resourceType": rtype,
            "request": {"url": url}}


class ClassifierReloadTest(unittest.TestCase):
    def _opened(self):
        cl = Classifier()
        cl.attach("s1", "t1", "page", "c1", main_frame_id="f1")
        first = cl.classify("s1", _document("r1", "http://a.test/p?x=1"),
                            bucket="b", page_enabled=True)
        self.assertEqual(first.phase, "page_open")
        self.assertTrue(cl.commit_open("t1", first.page_id, "CAP"))
        return cl, first.page_id

    def test_same_url_reload_uses_page_reload_phase(self):
        cl, page_id = self._opened()
        d = cl.classify("s1", _document("r2", "http://a.test/p?x=1#frag"),
                        bucket="b", page_enabled=True)
        self.assertEqual(d.phase, "page_reload")
        self.assertEqual(d.page_id, page_id)
        self.assertEqual(d.capability, "CAP")

    def test_subresource_keeps_child_phase(self):
        cl, _ = self._opened()
        d = cl.classify("s1", _document("r2", "http://a.test/img.png",
                                        "Image"),
                        bucket="b", page_enabled=True)
        self.assertEqual(d.phase, "page_subresource")

    def test_changed_main_url_opens_new_page(self):
        cl, page_id = self._opened()
        d = cl.classify("s1", _document("r2", "http://a.test/other"),
                        bucket="b", page_enabled=True)
        self.assertEqual(d.phase, "page_open")
        self.assertNotEqual(d.page_id, page_id)
        self.assertEqual(d.close_previous, (page_id, "CAP"))


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class Audit:
    def __init__(self):
        self.events = []

    def emit(self, name, **fields):
        self.events.append((name, fields))


def policy():
    return {"version": 1, "lease_s": 8,
            "buckets": {"site": {
                "rate_per_min": 60, "burst": 3, "concurrency": 2,
                "daily": 50, "unit": "page", "page_hard_cap": 3,
                "child_inflight_cap": 2, "page_lease_s": 10,
                "max_page_waiters": 5, "protected": True}},
            "domains": {"site.test": "site"}}


class ReloadHardCapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "policy.yaml"
        self.path.write_text(yaml.safe_dump(policy()), encoding="utf-8")
        self.clock = Clock()
        self.audit = Audit()
        self.g = Governor(str(self.path), self.audit, clock=self.clock)
        self.addCleanup(self.g._reaper_stop.set)

    def acquire(self, phase, page="p", context="ctx", target="tab",
                cap=None, timeout=0):
        return self.g.acquire("site", "get", timeout_s=timeout,
                              host="site.test", phase=phase,
                              page_id=page, context_id=context,
                              top_target_id=target, page_capability=cap)

    def _finish(self, result):
        permit = result["permit"]
        self.g.complete(permit["permit_id"], {"http_status": 200})
        return permit

    def test_reload_rearms_hard_cap_without_billing_change(self):
        first = self._finish(self.acquire("page_open"))
        cap = first["page_capability"]
        tokens_after_open = self.g.state_snapshot("site")["tokens"]
        self._finish(self.acquire("page_subresource", cap=cap))
        self._finish(self.acquire("page_subresource", cap=cap))
        # request_count is now 3 == page_hard_cap: next child is denied.
        denied = self.acquire("page_subresource", cap=cap)
        self.assertEqual(denied["deny"]["reason"], "page_hard_cap")
        daily_before = self.g.state_snapshot("site")["daily"]["used"]
        # Same address reload: re-arms the cap, bills nothing extra.
        reloaded = self.acquire("page_reload", cap=cap)
        self._finish(reloaded)
        snap = self.g.state_snapshot("site")
        self.assertEqual(snap["tokens"], tokens_after_open)
        self.assertEqual(snap["daily"]["used"], daily_before + 1)
        self.assertEqual(snap["pages_open"], 1)
        # A fresh document may fetch children again under a re-armed cap.
        self._finish(self.acquire("page_subresource", cap=cap))
        self._finish(self.acquire("page_subresource", cap=cap))
        self.assertEqual(
            self.acquire("page_subresource", cap=cap)["deny"]["reason"],
            "page_hard_cap")
        self.assertIn("page_document_reload", [n for n, _ in self.audit.events])

    def test_reload_requires_valid_capability(self):
        first = self._finish(self.acquire("page_open"))
        self.assertEqual(
            self.acquire("page_reload", cap="nope")["deny"]["reason"],
            "invalid_page_capability")
        self.assertEqual(
            self.acquire("page_reload", page="ghost",
                         cap=first["page_capability"])["deny"]["reason"],
            "unknown_page")

    def test_reload_phase_validated_like_child(self):
        from egressd.core import RpcError
        with self.assertRaises(RpcError):
            self.g.acquire("site", "get", timeout_s=0, host="site.test",
                           phase="page_reload")
        with self.assertRaises(RpcError):
            # page_open must not smuggle a capability, reload must carry one.
            self.g.acquire("site", "get", timeout_s=0, host="site.test",
                           phase="page_reload", page_id="p",
                           context_id="ctx", top_target_id="tab")


class DeniedReloadAdmissionTest(unittest.TestCase):
    """R2（外部覆核 12-21）：被拒的重載不得解鎖 cap、稽核不得說謊。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = policy()
        cfg["buckets"]["site"]["child_inflight_cap"] = 1
        cfg["buckets"]["site"]["burst"] = 10     # token is not the tested gate
        cfg["buckets"]["site"]["rate_per_min"] = 600
        self.path = Path(self.tmp.name) / "policy.yaml"
        self.path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        self.clock = Clock()
        self.audit = Audit()
        self.g = Governor(str(self.path), self.audit, clock=self.clock)
        self.addCleanup(self.g._reaper_stop.set)

    def acquire(self, phase, page="p", context="ctx", target="tab",
                cap=None, timeout=0):
        return self.g.acquire("site", "get", timeout_s=timeout,
                              host="site.test", phase=phase,
                              page_id=page, context_id=context,
                              top_target_id=target, page_capability=cap)

    def _finish(self, result):
        permit = result["permit"]
        self.g.complete(permit["permit_id"], {"http_status": 200})
        return permit

    def _audits(self, name):
        return [n for n, _ in self.audit.events if n == name]

    def test_child_slot_denied_reload_keeps_cap_and_stays_quiet(self):
        first = self._finish(self.acquire("page_open"))
        cap = first["page_capability"]
        self._finish(self.acquire("page_subresource", cap=cap))
        inflight = self.acquire("page_subresource", cap=cap)  # slot full
        denied = self.acquire("page_reload", cap=cap)
        self.assertEqual(denied["deny"]["reason"], "child_wait_for_slot")
        self.assertEqual(self._audits("page_document_reload"), [])
        self._finish(inflight)
        # count is now 3 == page_hard_cap: the denied reload re-armed nothing.
        self.assertEqual(
            self.acquire("page_subresource", cap=cap)["deny"]["reason"],
            "page_hard_cap")
        # An admitted reload re-arms exactly once and audits exactly once.
        self._finish(self.acquire("page_reload", cap=cap))
        self.assertEqual(len(self._audits("page_document_reload")), 1)
        self._finish(self.acquire("page_subresource", cap=cap))

    def test_unusable_page_reload_leaves_no_reload_audit(self):
        first = self._finish(self.acquire("page_open"))
        cap = first["page_capability"]
        self.clock.now += 3600.0     # far past page_lease_s
        denied = self.acquire("page_reload", cap=cap)
        self.assertIn(denied["deny"]["reason"],
                      ("page_expired", "unknown_page"))
        self.assertEqual(self._audits("page_document_reload"), [])


class CapabilityPersistenceTest(unittest.TestCase):
    """R1（外部覆核 12-21）：bearer 不落盤；舊快照載入時消毒。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.policy_path = Path(self.tmp.name) / "policy.yaml"
        self.policy_path.write_text(yaml.safe_dump(policy()), encoding="utf-8")
        self.dir = Path(self.tmp.name) / "state"
        self.clock = Clock()

    def test_capability_never_hits_disk_and_old_snapshot_is_sanitized(self):
        audit = Audit()
        g1 = Governor(str(self.policy_path), audit, clock=self.clock,
                      store=StateStore(self.dir, audit))
        self.addCleanup(g1._reaper_stop.set)
        opened = g1.acquire("site", "get", timeout_s=0, host="site.test",
                            phase="page_open", page_id="p",
                            context_id="ctx", top_target_id="tab")["permit"]
        cap = opened["page_capability"]
        g1.complete(opened["permit_id"], {"http_status": 200})
        g1.store.write_snapshot(g1, truncate_journal=False)
        disk = ((self.dir / "state.json").read_text(encoding="utf-8")
                + (self.dir / "journal.jsonl").read_text(encoding="utf-8"))
        self.assertNotIn(cap, disk)
        # Poison the snapshot the way the pre-fix daemon used to write it,
        # then restart: the loader must sanitize closed records on read.
        snap_path = self.dir / "state.json"
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        closed = snap["buckets"]["site"]["closed"]
        self.assertTrue(closed)
        closed[0]["page_capability"] = "LEGACY-POISON-CAPABILITY"
        snap_path.write_text(json.dumps(snap), encoding="utf-8")
        g1._reaper_stop.set()
        g1.store.close()             # 讓出 state-dir 單寫鎖（模擬進程結束）
        audit2 = Audit()
        g2 = Governor(str(self.policy_path), audit2, clock=self.clock,
                      store=StateStore(self.dir, audit2))
        self.addCleanup(g2._reaper_stop.set)
        for rec in g2.state["site"].closed:
            self.assertNotIn("page_capability", rec)
        g2.store.write_snapshot(g2, truncate_journal=False)
        rewritten = (self.dir / "state.json").read_text(encoding="utf-8")
        self.assertNotIn("LEGACY-POISON-CAPABILITY", rewritten)
