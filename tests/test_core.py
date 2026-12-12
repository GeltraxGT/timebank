import random
import unittest

from timebank.core import Account, Market, Request, TickResult


def req(req_id, client_id, arrival=0, **kw):
    return Request(req_id=req_id, client_id=client_id, arrival=arrival, **kw)


class ValidationTest(unittest.TestCase):
    def test_capacity_must_be_at_least_one(self):
        with self.assertRaises(ValueError):
            Market(capacity=0)
        with self.assertRaises(ValueError):
            Market(capacity=-2)

    def test_bank_account_created(self):
        m = Market(capacity=1)
        self.assertEqual(Market.BANK_ID, "__bank__")
        self.assertIn("__bank__", m.accounts)
        self.assertEqual(m.accounts["__bank__"].balance, 0.0)
        self.assertEqual(m.total_balance(), 0.0)

    def test_add_account_returns_account_and_rejects_duplicates(self):
        m = Market(capacity=1)
        acct = m.add_account("a", balance=12.5, credit_limit=40.0)
        self.assertIsInstance(acct, Account)
        self.assertEqual((acct.balance, acct.credit_limit, acct.defaults,
                          acct.frozen_until), (12.5, 40.0, 0, -1))
        with self.assertRaises(ValueError):
            m.add_account("a")
        with self.assertRaises(ValueError):
            m.add_account("__bank__")

    def test_submit_unknown_client(self):
        m = Market(capacity=1)
        with self.assertRaises(ValueError):
            m.submit(req("r1", "ghost"))

    def test_submit_size_must_be_at_least_one(self):
        m = Market(capacity=1)
        m.add_account("a")
        with self.assertRaises(ValueError):
            m.submit(req("r1", "a", size=0))
        with self.assertRaises(ValueError):
            m.submit(req("r2", "a", size=-1))

    def test_submit_duplicate_queued_req_id(self):
        m = Market(capacity=1)
        m.add_account("a")
        m.add_account("b")
        m.submit(req("r1", "a"))
        with self.assertRaises(ValueError):
            m.submit(req("r1", "b"))
        self.assertEqual(len(m.queued()), 1)

    def test_req_id_reusable_after_completion(self):
        m = Market(capacity=1)
        m.add_account("a", balance=100.0)
        m.submit(req("r1", "a", bid=1.0))
        m.tick(0)
        self.assertEqual(m.queued(), [])
        m.submit(req("r1", "a", arrival=1, bid=1.0))  # no error
        self.assertEqual(len(m.queued()), 1)

    def test_remaining_defaults_to_size(self):
        self.assertEqual(req("r", "a", size=3).remaining, 3)
        self.assertEqual(req("r", "a").remaining, 1)
        self.assertEqual(req("r", "a", size=3, remaining=2).remaining, 2)


class InterestAndDefaultTest(unittest.TestCase):
    def test_interest_exact_amount_paid_to_bank(self):
        m = Market(capacity=1, interest_rate=0.01)
        a = m.add_account("a", balance=-100.0, credit_limit=1000.0)
        m.add_account("b", balance=50.0)
        before = m.total_balance()
        result = m.tick(0)
        self.assertAlmostEqual(result.interest_paid["a"], 1.0)
        self.assertNotIn("b", result.interest_paid)
        self.assertAlmostEqual(a.balance, -101.0)
        self.assertAlmostEqual(m.accounts["__bank__"].balance, 1.0)
        self.assertAlmostEqual(m.total_balance(), before)
        self.assertAlmostEqual(m.ledger_totals()["interest"], 1.0)

    def test_no_interest_on_positive_or_bank(self):
        m = Market(capacity=1, interest_rate=0.5)
        m.add_account("a", balance=10.0)
        m.accounts["__bank__"].balance = -50.0  # bank in debt: never charged
        result = m.tick(0)
        self.assertEqual(result.interest_paid, {})
        self.assertEqual(m.accounts["__bank__"].balance, -50.0)

    def test_default_restructuring_exact(self):
        m = Market(capacity=1, interest_rate=0.0, freeze_ticks=50)
        a = m.add_account("a", balance=-150.0, credit_limit=100.0)
        before = m.total_balance()
        result = m.tick(10)
        self.assertEqual(result.defaults, ["a"])
        # Written down to -100/4 = -25; bank absorbs 125; limit halved.
        self.assertAlmostEqual(a.balance, -25.0)
        self.assertAlmostEqual(a.credit_limit, 50.0)
        self.assertEqual(a.frozen_until, 60)
        self.assertEqual(a.defaults, 1)
        self.assertAlmostEqual(m.accounts["__bank__"].balance, -125.0)
        self.assertAlmostEqual(m.ledger_totals()["writeoffs"], 125.0)
        self.assertAlmostEqual(m.total_balance(), before)

    def test_interest_can_trigger_default_same_tick(self):
        m = Market(capacity=1, interest_rate=0.01, freeze_ticks=5)
        a = m.add_account("a", balance=-100.0, credit_limit=100.0)
        result = m.tick(3)
        # Interest: -100 -> -101 (< -100), default: -> -25, writeoff 76.
        self.assertAlmostEqual(result.interest_paid["a"], 1.0)
        self.assertEqual(result.defaults, ["a"])
        self.assertAlmostEqual(a.balance, -25.0)
        self.assertAlmostEqual(a.credit_limit, 50.0)
        self.assertEqual(a.frozen_until, 8)
        self.assertAlmostEqual(m.ledger_totals()["writeoffs"], 76.0)
        self.assertAlmostEqual(m.total_balance(), -100.0)

    def test_exactly_at_limit_does_not_default(self):
        m = Market(capacity=1, interest_rate=0.0)
        a = m.add_account("a", balance=-100.0, credit_limit=100.0)
        result = m.tick(0)
        self.assertEqual(result.defaults, [])
        self.assertEqual(a.defaults, 0)
        self.assertAlmostEqual(a.balance, -100.0)

    def test_at_most_one_default_per_tick_and_no_repeat_at_new_limit(self):
        m = Market(capacity=1, interest_rate=0.0)
        a = m.add_account("a", balance=-10000.0, credit_limit=100.0)
        first = m.tick(0)
        self.assertEqual(first.defaults, ["a"])
        self.assertAlmostEqual(a.balance, -25.0)  # == -new limit / 2
        second = m.tick(1)
        self.assertEqual(second.defaults, [])
        self.assertEqual(a.defaults, 1)

    def test_interest_alone_does_not_immediately_redefault(self):
        # Regression: writing down to exactly the new limit let the next
        # tick's interest re-trigger default every tick (739 default
        # events from 4 accounts in the first benchmark run).
        m = Market(capacity=1, interest_rate=0.02, freeze_ticks=50)
        a = m.add_account("a", balance=-150.0, credit_limit=100.0)
        self.assertEqual(m.tick(0).defaults, ["a"])
        for t in range(1, 20):
            self.assertEqual(m.tick(t).defaults, [], msg=f"tick {t}")
        self.assertEqual(a.defaults, 1)


class ClearingTest(unittest.TestCase):
    def test_uniform_price_is_highest_losing_bid(self):
        m = Market(capacity=1, patience_rate=1.0)
        a = m.add_account("a", balance=100.0)
        b = m.add_account("b")
        c = m.add_account("c")
        m.submit(req("ra", "a", bid=10.0))
        m.submit(req("rb", "b", bid=4.0))
        m.submit(req("rc", "c", bid=7.0))
        result = m.tick(0)
        self.assertEqual(result.allocations, ["ra"])
        self.assertAlmostEqual(result.clearing_price, 7.0)
        self.assertAlmostEqual(result.payments["ra"], 7.0)
        self.assertEqual(result.completed, ["ra"])
        self.assertAlmostEqual(a.balance, 93.0)
        self.assertAlmostEqual(b.balance, 1.0)  # patience
        self.assertAlmostEqual(c.balance, 1.0)
        self.assertAlmostEqual(m.accounts["__bank__"].balance, 5.0)
        self.assertAlmostEqual(m.total_balance(), 100.0)

    def test_no_losers_price_is_lowest_winning_bid(self):
        m = Market(capacity=2)
        m.add_account("a", balance=100.0)
        m.add_account("b", balance=100.0)
        m.submit(req("ra", "a", bid=10.0))
        m.submit(req("rb", "b", bid=4.0))
        result = m.tick(0)
        self.assertEqual(sorted(result.allocations), ["ra", "rb"])
        self.assertAlmostEqual(result.clearing_price, 4.0)
        self.assertAlmostEqual(result.payments["ra"], 4.0)
        self.assertAlmostEqual(result.payments["rb"], 4.0)
        self.assertEqual(result.patience_paid, {})

    def test_min_price_floor_with_losers(self):
        m = Market(capacity=1, min_price=5.0)
        m.add_account("a", balance=100.0)
        m.add_account("b", balance=100.0)
        m.submit(req("ra", "a", bid=10.0))
        m.submit(req("rb", "b", bid=2.0))
        result = m.tick(0)
        self.assertAlmostEqual(result.clearing_price, 5.0)
        self.assertAlmostEqual(result.payments["ra"], 5.0)

    def test_min_price_floor_payment_capped_at_own_bid(self):
        m = Market(capacity=2, min_price=5.0)
        m.add_account("a", balance=100.0)
        m.add_account("b", balance=100.0)
        m.submit(req("ra", "a", bid=10.0))
        m.submit(req("rb", "b", bid=2.0))
        result = m.tick(0)
        self.assertAlmostEqual(result.clearing_price, 5.0)
        self.assertAlmostEqual(result.payments["ra"], 5.0)
        self.assertAlmostEqual(result.payments["rb"], 2.0)  # min(price, bid)

    def test_tie_break_by_arrival_then_req_id(self):
        m = Market(capacity=1)
        for cid in ("a", "b", "c"):
            m.add_account(cid, balance=100.0)
        m.submit(req("r2", "a", arrival=1, bid=5.0))
        m.submit(req("r1", "b", arrival=1, bid=5.0))
        m.submit(req("r9", "c", arrival=0, bid=5.0))
        self.assertEqual(m.tick(2).allocations, ["r9"])  # earliest arrival

        m2 = Market(capacity=1)
        for cid in ("a", "b"):
            m2.add_account(cid, balance=100.0)
        m2.submit(req("rb", "a", arrival=0, bid=5.0))
        m2.submit(req("ra", "b", arrival=0, bid=5.0))
        self.assertEqual(m2.tick(0).allocations, ["ra"])  # req_id order

    def test_capacity_bound(self):
        m = Market(capacity=2)
        m.add_account("a", balance=1000.0)
        for i in range(5):
            m.submit(req("r%d" % i, "a", bid=float(10 - i)))
        result = m.tick(0)
        self.assertEqual(len(result.allocations), 2)
        self.assertEqual(result.allocations, ["r0", "r1"])

    def test_one_slot_per_request_per_tick(self):
        m = Market(capacity=5)
        m.add_account("a", balance=100.0)
        r = req("r1", "a", size=3, bid=10.0)
        m.submit(r)
        result = m.tick(0)
        self.assertEqual(result.allocations, ["r1"])  # not 3 slots at once
        self.assertEqual(r.remaining, 2)
        self.assertEqual(result.completed, [])
        self.assertEqual(result.patience_paid, {})  # got a slot: no patience
        self.assertEqual(m.queued(), [r])

    def test_default_bid_is_urgency_and_explicit_bid_overrides(self):
        m = Market(capacity=1)
        m.add_account("a", balance=100.0)
        m.add_account("b", balance=100.0)
        m.submit(req("ra", "a", urgency=3.0))          # bids 3
        m.submit(req("rb", "b", urgency=99.0, bid=1.0))  # bids 1
        result = m.tick(0)
        self.assertEqual(result.allocations, ["ra"])
        self.assertAlmostEqual(result.clearing_price, 1.0)

    def test_negative_bid_floored_at_zero(self):
        m = Market(capacity=1)
        m.add_account("a", balance=100.0)
        m.add_account("b", balance=100.0)
        m.submit(req("ra", "a", bid=-5.0))
        m.submit(req("rb", "b", urgency=1.0))
        result = m.tick(0)
        self.assertEqual(result.allocations, ["rb"])
        self.assertAlmostEqual(result.clearing_price, 0.0)
        self.assertAlmostEqual(result.payments["rb"], 0.0)
        self.assertAlmostEqual(result.patience_paid["a"], 1.0)

    def test_empty_queue_tick(self):
        m = Market(capacity=3, min_price=2.0)
        m.add_account("a", balance=10.0)
        result = m.tick(7)
        self.assertIsInstance(result, TickResult)
        self.assertEqual(result.tick, 7)
        self.assertEqual(result.allocations, [])
        self.assertEqual(result.payments, {})
        self.assertAlmostEqual(result.clearing_price, 2.0)
        self.assertEqual(result.completed, [])


class AffordabilityTest(unittest.TestCase):
    def test_bid_capped_by_balance_plus_credit_limit(self):
        m = Market(capacity=1)
        a = m.add_account("a", balance=0.0, credit_limit=10.0)
        m.submit(req("ra", "a", bid=100.0))
        result = m.tick(0)
        # Effective bid 10; no losers, so price = lowest winning bid = 10.
        self.assertAlmostEqual(result.clearing_price, 10.0)
        self.assertAlmostEqual(result.payments["ra"], 10.0)
        self.assertAlmostEqual(a.balance, -10.0)  # exactly at the limit

    def test_capped_bid_sets_losing_price(self):
        m = Market(capacity=1)
        m.add_account("a", balance=0.0, credit_limit=10.0)
        m.add_account("b", balance=100.0)
        m.submit(req("ra", "a", bid=100.0))  # effective 10
        m.submit(req("rb", "b", bid=50.0))
        result = m.tick(0)
        self.assertEqual(result.allocations, ["rb"])
        self.assertAlmostEqual(result.clearing_price, 10.0)
        self.assertAlmostEqual(result.payments["rb"], 10.0)

    def test_multiple_wins_never_breach_affordability(self):
        m = Market(capacity=3, patience_rate=1.0)
        a = m.add_account("a", balance=15.0, credit_limit=0.0)
        b = m.add_account("b", balance=100.0, credit_limit=0.0)
        m.submit(req("ra1", "a", bid=10.0))
        m.submit(req("ra2", "a", bid=10.0))
        m.submit(req("rb", "b", bid=1.0))
        result = m.tick(0)
        # Greedy reservation: ra1 (10) fits in 15, ra2 (another 10) does
        # not, rb still allocated. ra2 is the highest losing bid.
        self.assertEqual(result.allocations, ["ra1", "rb"])
        self.assertAlmostEqual(result.clearing_price, 10.0)
        a_paid = sum(p for rid, p in result.payments.items()
                     if rid.startswith("ra"))
        self.assertLessEqual(a_paid, 15.0)
        self.assertAlmostEqual(result.payments["rb"], 1.0)
        self.assertAlmostEqual(a.balance, 15.0 - 10.0 + 1.0)  # + patience
        self.assertAlmostEqual(b.balance, 99.0)
        self.assertAlmostEqual(m.total_balance(), 115.0)

    def test_multiple_wins_that_fit_all_allocated(self):
        m = Market(capacity=2)
        a = m.add_account("a", balance=25.0, credit_limit=0.0)
        m.submit(req("ra1", "a", bid=10.0))
        m.submit(req("ra2", "a", bid=10.0))
        result = m.tick(0)
        self.assertEqual(sorted(result.allocations), ["ra1", "ra2"])
        self.assertAlmostEqual(sum(result.payments.values()), 20.0)
        self.assertAlmostEqual(a.balance, 5.0)

    def test_frozen_account_cannot_borrow(self):
        m = Market(capacity=1, interest_rate=0.0)
        a = m.add_account("a", balance=5.0, credit_limit=100.0)
        a.frozen_until = 10
        m.submit(req("ra", "a", bid=100.0))
        result = m.tick(0)
        # Affordability while frozen is max(balance, 0) = 5, not 105.
        self.assertAlmostEqual(result.payments["ra"], 5.0)
        self.assertAlmostEqual(a.balance, 0.0)

    def test_frozen_account_in_debt_bids_zero(self):
        m = Market(capacity=1, interest_rate=0.0, patience_rate=1.0)
        a = m.add_account("a", balance=-20.0, credit_limit=100.0)
        a.frozen_until = 10
        m.add_account("b", balance=100.0)
        m.submit(req("ra", "a", bid=10.0))  # effective 0 while frozen
        m.submit(req("rb", "b", bid=1.0))
        result = m.tick(0)
        self.assertEqual(result.allocations, ["rb"])
        self.assertAlmostEqual(result.clearing_price, 0.0)
        self.assertAlmostEqual(a.balance, -19.0)  # patience only

    def test_freeze_expires_at_frozen_until(self):
        m = Market(capacity=1, interest_rate=0.0)
        a = m.add_account("a", balance=0.0, credit_limit=10.0)
        a.frozen_until = 5
        m.submit(req("ra", "a", arrival=5, bid=100.0))
        result = m.tick(5)  # now == frozen_until: no longer frozen
        self.assertAlmostEqual(result.payments["ra"], 10.0)
        self.assertAlmostEqual(a.balance, -10.0)

    def test_defaulted_account_cannot_borrow_same_tick(self):
        m = Market(capacity=1, interest_rate=0.0, freeze_ticks=50)
        a = m.add_account("a", balance=-150.0, credit_limit=100.0)
        m.submit(req("ra", "a", bid=10.0))
        result = m.tick(0)
        self.assertEqual(result.defaults, ["a"])
        # After restructuring balance -25, frozen: affordability 0.
        self.assertEqual(result.allocations, ["ra"])
        self.assertAlmostEqual(result.payments["ra"], 0.0)
        self.assertAlmostEqual(a.balance, -25.0)


class PatienceAndServiceTest(unittest.TestCase):
    def test_patience_per_unallocated_request_aggregated_per_client(self):
        m = Market(capacity=1, patience_rate=2.5)
        m.add_account("a", balance=100.0)
        b = m.add_account("b")
        m.submit(req("ra", "a", bid=10.0))
        m.submit(req("rb1", "b", bid=1.0))
        m.submit(req("rb2", "b", bid=1.0))
        result = m.tick(0)
        self.assertAlmostEqual(result.patience_paid["b"], 5.0)
        self.assertNotIn("a", result.patience_paid)
        self.assertAlmostEqual(b.balance, 5.0)
        self.assertAlmostEqual(m.ledger_totals()["patience_issued"], 5.0)
        self.assertAlmostEqual(m.total_balance(), 100.0)

    def test_completion_and_latency_basics(self):
        m = Market(capacity=1)
        m.add_account("a", balance=100.0)
        r = req("r1", "a", arrival=0, size=2, bid=1.0)
        m.submit(r)
        first = m.tick(0)
        self.assertEqual(first.completed, [])
        self.assertEqual(r.remaining, 1)
        second = m.tick(1)
        self.assertEqual(second.completed, ["r1"])  # latency 1 tick
        self.assertEqual(m.queued(), [])

    def test_queued_returns_snapshot_in_submission_order(self):
        m = Market(capacity=1)
        m.add_account("a", balance=100.0)
        r1, r2 = req("r1", "a"), req("r2", "a")
        m.submit(r1)
        m.submit(r2)
        snapshot = m.queued()
        self.assertEqual(snapshot, [r1, r2])
        snapshot.clear()
        self.assertEqual(len(m.queued()), 2)  # internal queue unaffected


class LedgerAndInvariantTest(unittest.TestCase):
    def test_ledger_totals_consistent_with_tick_results(self):
        m = Market(capacity=1, patience_rate=1.0, interest_rate=0.1)
        m.add_account("a", balance=-200.0, credit_limit=100.0)  # defaults
        m.add_account("b", balance=100.0)
        m.add_account("c", balance=0.0)
        totals = {"payments": 0.0, "patience_issued": 0.0, "interest": 0.0}
        for now in range(10):
            m.submit(req("rb%d" % now, "b", arrival=now, bid=3.0))
            m.submit(req("rc%d" % now, "c", arrival=now, bid=1.0))
            result = m.tick(now)
            totals["payments"] += sum(result.payments.values())
            totals["patience_issued"] += sum(result.patience_paid.values())
            totals["interest"] += sum(result.interest_paid.values())
        ledger = m.ledger_totals()
        for key, expected in totals.items():
            self.assertAlmostEqual(ledger[key], expected, msg=key)
        self.assertGreater(ledger["writeoffs"], 0.0)
        # ledger_totals returns a copy.
        ledger["payments"] = -999.0
        self.assertNotEqual(m.ledger_totals()["payments"], -999.0)

    def _run_scenario(self):
        rng = random.Random(42)
        m = Market(capacity=3, patience_rate=1.0, interest_rate=0.02,
                   freeze_ticks=10, min_price=0.1)
        m.add_account("deep", balance=-500.0, credit_limit=100.0)
        clients = ["deep"]
        for i in range(8):
            cid = "c%d" % i
            m.add_account(cid, balance=rng.uniform(-50.0, 50.0),
                          credit_limit=rng.choice([0.0, 20.0, 100.0]))
            clients.append(cid)
        initial_total = m.total_balance()
        results = []
        counter = 0
        for now in range(200):
            for _ in range(rng.randint(0, 5)):
                counter += 1
                m.submit(req(
                    "r%d" % counter, rng.choice(clients), arrival=now,
                    size=rng.randint(1, 3), urgency=rng.uniform(0.0, 8.0),
                    bid=(rng.uniform(0.0, 12.0) if rng.random() < 0.5
                         else None),
                ))
            result = m.tick(now)
            results.append(result)
            # Conservation, including through defaults/writeoffs.
            self.assertAlmostEqual(m.total_balance(), initial_total, places=6)
            self.assertLessEqual(len(result.allocations), 3)
            self.assertEqual(len(result.allocations),
                             len(set(result.allocations)))
            self.assertEqual(set(result.payments), set(result.allocations))
            for cid, account in m.accounts.items():
                if cid != Market.BANK_ID:
                    self.assertGreaterEqual(
                        account.balance, -account.credit_limit - 1e-6,
                        msg="%s below limit at tick %d" % (cid, now))
        return m, results

    def test_conservation_and_invariants_over_many_ticks_with_defaults(self):
        m, results = self._run_scenario()
        self.assertTrue(any(r.defaults for r in results))
        self.assertGreater(m.ledger_totals()["writeoffs"], 0.0)
        self.assertGreater(m.ledger_totals()["interest"], 0.0)
        self.assertGreater(m.ledger_totals()["patience_issued"], 0.0)
        self.assertGreater(m.ledger_totals()["payments"], 0.0)

    def test_determinism_same_scenario_twice_identical(self):
        m1, results1 = self._run_scenario()
        m2, results2 = self._run_scenario()
        self.assertEqual(results1, results2)
        self.assertEqual(
            {cid: (a.balance, a.credit_limit, a.defaults, a.frozen_until)
             for cid, a in m1.accounts.items()},
            {cid: (a.balance, a.credit_limit, a.defaults, a.frozen_until)
             for cid, a in m2.accounts.items()},
        )
        self.assertEqual(m1.ledger_totals(), m2.ledger_totals())


if __name__ == "__main__":
    unittest.main()
