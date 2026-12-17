"""Repeatable pseudo-random lifecycle checks over the sidecar ledger model."""
import random
import unittest

from egressd_sidecar.governor import Grant
from egressd_sidecar.ledger import PairingLedger


class ModelGovernor:
    def __init__(self):
        self.issued = []
        self.settled = []

    async def bucket_for(self, url):
        return "fixture"

    async def acquire(self, bucket, op, trace_id, timeout_s):
        permit = f"p{len(self.issued)}"
        self.issued.append(permit)
        return Grant(permit, bucket, 120)

    async def complete(self, grant, *, status=None, error=None):
        self.settled.append((grant.permit_id, status, error))


class SeededLedgerModel(unittest.IsolatedAsyncioTestCase):
    async def test_two_fixed_seeds_four_hundred_actions_each(self):
        for seed in (0x1A05, 0xD2A7):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                gov = ModelGovernor()
                ledger = PairingLedger(gov, per_context=16, global_cap=16)
                active = []
                for step in range(400):
                    if len(active) < 16 and (not active or rng.random() < 0.57):
                        key = f"{seed}:{step}"
                        await ledger.acquire(key, "ctx", "https://fixture.test/",
                                             "get")
                        active.append(key)
                    else:
                        pos = rng.randrange(len(active))
                        key = active.pop(pos)
                        if rng.random() < 0.2:
                            await ledger.cancel(key)
                        elif rng.random() < 0.3:
                            await ledger.settle(key, error="network_failed")
                        else:
                            await ledger.settle(key, status=rng.choice((200, 404, 429, 503)))
                    snapshot = await ledger.snapshot()
                    self.assertLessEqual(len(snapshot), 16)
                    self.assertEqual(len(snapshot), len(active))
                    self.assertLessEqual(len(gov.settled), len(gov.issued))
                for key in active:
                    await ledger.settle(key, status=200)
                self.assertEqual(await ledger.snapshot(), {})
                self.assertEqual(len(gov.issued), len(gov.settled))
                self.assertEqual(len({p for p, _, _ in gov.settled}), len(gov.issued))


if __name__ == "__main__":
    unittest.main()
