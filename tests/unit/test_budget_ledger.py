import json
import random
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from app.agent.budget_ledger import BudgetLedger


def budget(rounds=0, tools=0, tokens=0):
    return {"rounds": rounds, "tools": tools, "tokens": tokens}


def reload_ledger(ledger):
    return BudgetLedger.restore(json.loads(json.dumps(ledger.snapshot())))


class BudgetLedgerTests(unittest.TestCase):
    def test_final_reserve_and_atomic_batch(self):
        ledger = BudgetLedger(budget(8, 9, 100), budget(1, 2, 20))
        batch = {"a": budget(3, 3, 40), "b": budget(4, 4, 41)}
        with self.assertRaises(ValueError):
            ledger.reserve_batch("root", batch, "op")
        self.assertEqual(ledger.available("root"), budget(7, 7, 80))
        batch["b"]["tokens"] = 40
        ledger.reserve_batch("root", batch, "op")
        ledger.reserve_batch("root", batch, "op")
        batch["a"]["tokens"] = 41
        with self.assertRaises(ValueError):
            ledger.reserve_batch("root", batch, "op")
        self.assertEqual(ledger.available("a", final=True), budget(3, 3, 40))
        self.assertEqual(ledger.available("root"), budget())
        with self.assertRaises(ValueError):
            ledger.begin_request("root", "last", {"rounds": 1})
        ledger.begin_request("root", "last", budget(1, 2, 20), final=True)
        ledger.assert_conserved()
        ledger.settle("last", budget(1, 0, 12))
        self.assertEqual(ledger.available("root", final=True), budget(0, 2, 8))
        ledger.assert_conserved()

    def test_close_freeze_and_late_settlement(self):
        ledger = BudgetLedger(budget(5, 5, 100), budget())
        ledger.reserve_batch("root", {"a": budget(4, 4, 80)}, "op1")
        ledger.reserve_batch("a", {"b": budget(3, 3, 70)}, "op2")
        ledger.begin_request("b", "r", {"tokens": 50})
        ledger.begin_request("b", "s", {"tokens": 10})
        for lease in ("root", "a", "b"):
            with self.assertRaises(ValueError):
                ledger.close_lease(lease)
        ledger.freeze("r", "timeout")
        ledger.freeze("s", "timeout")
        ledger.close_lease("b")
        ledger.close_lease("b")
        self.assertEqual(ledger.available("a"), budget(4, 4, 20))
        self.assertEqual(ledger.frozen, budget(tokens=60))
        ledger = reload_ledger(ledger)
        ledger.settle("s", {"tokens": 3})
        self.assertEqual(ledger.available("a"), budget(4, 4, 27))
        ledger.close_lease("a")
        self.assertEqual(ledger.available("root"), budget(5, 5, 47))
        ledger.settle("r", {"tokens": 20})
        self.assertEqual(ledger.available("root"), budget(5, 5, 77))
        self.assertEqual(ledger.frozen, budget())
        self.assertEqual(ledger.used, budget(tokens=23))
        ledger.assert_conserved()

    def test_depth_and_lifetime_agent_limits(self):
        ledger = BudgetLedger(budget(), budget(), max_agents=2, max_depth=1)
        ledger.reserve_batch("root", {"a": budget()}, "op")
        with self.assertRaises(ValueError):
            ledger.reserve_batch("a", {"b": budget()}, "deep")
        ledger.close_lease("a")
        ledger = reload_ledger(ledger)
        ledger.reserve_batch("root", {"a": budget()}, "op")
        with self.assertRaises(ValueError):
            ledger.reserve_batch("root", {"a": budget()}, "reuse")
        ledger.reserve_batch("root", {"b": budget()}, "second")
        ledger.close_lease("b")
        with self.assertRaises(ValueError):
            ledger.reserve_batch("root", {"c": budget()}, "third")

    def test_duplicate_and_overrun(self):
        ledger = BudgetLedger(budget(1, 1, 10), budget())
        ledger.begin_request("root", "r", {"tokens": 8})
        with self.assertRaises(ValueError):
            ledger.begin_request("root", "r", {})
        ledger.settle("r", {"tokens": 12})
        ledger = reload_ledger(ledger)
        ledger.settle("r", budget(tokens=12))
        self.assertEqual(ledger.used, budget(tokens=12))
        self.assertTrue(ledger.paused)
        with self.assertRaises(ValueError):
            ledger.settle("r", {"tokens": 11})
        with self.assertRaises(ValueError):
            ledger.begin_request("root", "other", {"tools": 1})
        ledger.assert_conserved()

    def test_validation_and_snapshot_isolation(self):
        for invalid in (budget(-1), budget(True), budget(0, 1.5), {}, None):
            with self.assertRaises(ValueError):
                BudgetLedger(invalid, budget())
        with self.assertRaises(ValueError):
            BudgetLedger(budget(), budget(tokens=1))
        ledger = BudgetLedger(budget(1), budget())
        for invalid in ({"round": 1}, {"tokens": -1}, {"tools": False}):
            with self.assertRaises(ValueError):
                ledger.begin_request("root", "r", invalid)
        ledger.begin_request("root", "r", budget(1))
        snapshot = ledger.snapshot()
        snapshot["events"][0][3]["rounds"] = 2
        with self.assertRaises(ValueError):
            BudgetLedger.restore(snapshot)
        ledger = reload_ledger(ledger)
        ledger.settle("r", {})
        with self.assertRaises(ValueError):
            ledger.begin_request("root", "r", {})
        self.assertEqual(ledger.available("root"), budget(1))

    def test_concurrent_last_unit(self):
        ledger = BudgetLedger(budget(tools=1), budget())
        barrier = Barrier(8)

        def attempt(index):
            barrier.wait(timeout=10)
            try:
                ledger.begin_request("root", str(index), {"tools": 1})
            except ValueError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(attempt, range(8))), 1)
        self.assertEqual(ledger.available("root"), budget())
        ledger.assert_conserved()

    def test_randomized_holds_and_refunds(self):
        rng = random.Random(412)
        limits = budget(100, 200, 300)
        ledger = BudgetLedger(limits, budget())
        remaining = limits.copy()
        pending = {}
        for i in range(300):
            if pending and rng.random() < 0.5:
                rid = rng.choice(list(pending))
                bound = pending.pop(rid)
                actual = {k: rng.randint(0, v) for k, v in bound.items()}
                ledger.settle(rid, actual)
                for k in remaining:
                    remaining[k] += bound[k] - actual[k]
            else:
                bound = {k: rng.randint(0, min(5, v)) for k, v in remaining.items()}
                ledger.begin_request("root", str(i), bound)
                pending[str(i)] = bound
                if rng.random() < 0.3:
                    ledger.freeze(str(i), "timeout")
                for k in remaining:
                    remaining[k] -= bound[k]
            if i % 50 == 0:
                ledger = reload_ledger(ledger)
            self.assertEqual(ledger.available("root"), remaining)
            ledger.assert_conserved()
