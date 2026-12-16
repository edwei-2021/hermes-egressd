"""Virtual-time crash replay across a gate policy epoch.

No server or real elapsed time is involved. The test closes the first
StateStore without Governor.shutdown(), modeling a process killed before its
graceful snapshot; the next Governor replays the same journal. Production
source is only imported and clock dependencies are patched in memory.
"""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

import yaml

from h1test.support import FakeClock, MemoryAudit, policy


class EpochReplayContract(unittest.TestCase):
    def test_rate_reload_and_sigkill_replay_match_live_decision(self):
        import egressd.core as core
        import egressd.statestore as persistence

        clock = FakeClock()
        old_core_time, old_store_time = core.time, persistence.time
        core.time = persistence.time = clock
        try:
            with tempfile.TemporaryDirectory(prefix="h1-epoch-") as directory:
                root = Path(directory)
                path = root / "policy.yaml"
                config = policy(gate_rate=120, gate_burst=1)
                path.write_text(yaml.safe_dump(config), encoding="utf-8")
                state_dir = str(root / "state")

                # Grant at t=0, leaving zero global credit. After 0.25 s
                # at 2/s the live gate has 0.5 credit. The new rate is 1/s.
                audit1 = MemoryAudit()
                store1 = persistence.StateStore(state_dir, audit1)
                gov1 = None
                try:
                    gov1 = core.Governor(str(path), audit1, store=store1)
                    permit = gov1.acquire("a", "epoch")["permit"]["permit_id"]
                    gov1.complete(permit, {"http_status": 200})
                    clock.advance(0.25)
                    config["egress_gate"]["rate_per_min"] = 60
                    path.write_text(yaml.safe_dump(config), encoding="utf-8")
                    gov1.reload_if_changed()
                    clock.advance(0.25)
                    self.assertEqual(gov1.acquire("b", "epoch")["deny"]["reason"],
                                     "global_rate_exhausted")
                finally:
                    if gov1:
                        gov1._reaper_stop.set()
                        gov1._reaper.join(timeout=2)
                    # No final_snapshot: only the journal may recover state.
                    store1.close()

                # Another 0.25 s at 1/s completes the original credit.
                # Incorrect replay at the *current* rate throughout history
                # leaves only 0.75 and falsely denies this request.
                clock.advance(0.25)
                audit2 = MemoryAudit()
                store2 = persistence.StateStore(state_dir, audit2)
                gov2 = None
                try:
                    gov2 = core.Governor(str(path), audit2, store=store2)
                    result = gov2.acquire("b", "epoch", timeout_s=0)
                    self.assertIn("permit", result)
                finally:
                    if gov2:
                        gov2._reaper_stop.set()
                        gov2._reaper.join(timeout=2)
                    store2.close()
        finally:
            core.time, persistence.time = old_core_time, old_store_time


if __name__ == "__main__":
    unittest.main()
