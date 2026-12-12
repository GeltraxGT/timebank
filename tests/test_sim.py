"""Tests for timebank.sim, bench/benchmark.py and bin/timebank.

Core-dependent tests skip cleanly while Slice A (timebank.core) is not
merged; pure trace/metrics/baseline tests always run.
"""

import json
import os
import subprocess
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from timebank import sim  # noqa: E402
from timebank.sim import (  # noqa: E402
    Trace,
    TraceRequest,
    compute_metrics,
    generate_trace,
    jain_fairness,
    percentile,
    run_fifo,
    run_priority,
    run_timebank,
    trace_fingerprint,
)

CORE = sim.CORE_AVAILABLE


def tiny_trace(requests, accounts=None):
    trace = Trace(scenario="tiny", seed=1, duration=10, capacity=1,
                  accounts=accounts or {})
    trace.requests = list(requests)
    return trace


class TraceGenerationTest(unittest.TestCase):
    def test_deterministic_given_seed(self):
        a = generate_trace("overload", seed=42)
        b = generate_trace("overload", seed=42)
        self.assertEqual(trace_fingerprint(a), trace_fingerprint(b))
        self.assertEqual(len(a.requests), len(b.requests))

    def test_different_seed_different_trace(self):
        a = generate_trace("steady", seed=42)
        b = generate_trace("steady", seed=7)
        self.assertNotEqual([r.arrival for r in a.requests],
                            [r.arrival for r in b.requests])

    def test_requests_sorted_and_well_formed(self):
        for scenario in sim.SCENARIOS:
            trace = generate_trace(scenario, seed=42)
            keys = [(r.arrival, r.req_id) for r in trace.requests]
            self.assertEqual(keys, sorted(keys), scenario)
            self.assertEqual(len({r.req_id for r in trace.requests}),
                             len(trace.requests), scenario)
            for r in trace.requests:
                self.assertIn(r.client_id, trace.accounts)
                self.assertGreaterEqual(r.arrival, 0)
                self.assertLess(r.arrival, trace.duration)
                self.assertEqual(r.size, 1)

    def test_unknown_scenario_rejected(self):
        with self.assertRaises(ValueError):
            generate_trace("nope")

    def test_overload_actually_congests(self):
        trace = generate_trace("overload", seed=42)
        # Arrival rate must exceed capacity, sustained.
        self.assertGreater(trace.arrival_rate, trace.capacity)
        self.assertGreater(len(trace.requests),
                           trace.capacity * trace.duration)

    def test_steady_is_under_capacity(self):
        trace = generate_trace("steady", seed=42)
        self.assertLess(trace.arrival_rate, trace.capacity)

    def test_archetypes_present(self):
        archetypes = set()
        for scenario in sim.SCENARIOS:
            trace = generate_trace(scenario, seed=42)
            archetypes.update(spec["archetype"]
                              for spec in trace.accounts.values())
        for expected in ("urgent", "patient", "bursty", "saver",
                         "spender", "gamer", "honest"):
            self.assertIn(expected, archetypes)

    def test_gaming_fleet_vs_honest_matched(self):
        trace = generate_trace("gaming", seed=42)
        gamers = [c for c, s in trace.accounts.items()
                  if s["archetype"] == "gamer"]
        self.assertGreaterEqual(len(gamers), 5)
        self.assertIn("honest-0", trace.accounts)
        gamer_credit = sum(trace.accounts[c]["credit_limit"] for c in gamers)
        self.assertEqual(gamer_credit,
                         trace.accounts["honest-0"]["credit_limit"])
        gamer_reqs = [r for r in trace.requests if r.archetype == "gamer"]
        honest_reqs = [r for r in trace.requests if r.archetype == "honest"]
        self.assertTrue(any(r.kind == "farm" for r in gamer_reqs))
        self.assertTrue(any(r.kind == "spend" for r in gamer_reqs))
        self.assertTrue(any(r.kind == "farm" for r in honest_reqs))
        self.assertTrue(any(r.kind == "spend" for r in honest_reqs))
        # Aggregate rates matched in expectation; counts same order of magnitude.
        self.assertGreater(len(gamer_reqs), 0.4 * len(honest_reqs))
        self.assertLess(len(gamer_reqs), 2.5 * len(honest_reqs))


class MetricsMathTest(unittest.TestCase):
    def test_percentile_nearest_rank(self):
        values = list(range(1, 101))  # 1..100
        self.assertEqual(percentile(values, 50), 50)
        self.assertEqual(percentile(values, 95), 95)
        self.assertEqual(percentile(values, 99), 99)
        self.assertEqual(percentile([5], 99), 5)
        self.assertIsNone(percentile([], 50))

    def test_jain_fairness(self):
        self.assertAlmostEqual(jain_fairness([10, 10, 10]), 1.0)
        self.assertAlmostEqual(jain_fairness([0, 0]), 1.0)
        # (1+3)^2 / (2*(1+9)) = 16/20 = 0.8
        self.assertAlmostEqual(jain_fairness([1, 3]), 0.8)
        self.assertLess(jain_fairness([1, 100]), 0.6)
        self.assertIsNone(jain_fairness([]))

    def test_compute_metrics_hand_checked(self):
        trace = tiny_trace([
            TraceRequest("a", "c1", 0, urgency=10, urgency_class="urgent"),
            TraceRequest("b", "c1", 0, urgency=0.5, urgency_class="patient"),
            TraceRequest("c", "c2", 2, urgency=0.5, urgency_class="patient"),
        ])
        # latencies: a=0, b=4, c=2
        m = compute_metrics(trace, {"a": 0, "b": 4, "c": 4},
                            slots_used=3, ticks_run=5, capacity=1)
        self.assertEqual(m["submitted"], 3)
        self.assertEqual(m["completed"], 3)
        self.assertAlmostEqual(m["latency_mean"], 2.0)
        self.assertEqual(m["latency_p50"], 2)
        self.assertEqual(m["max_wait"], 4)
        self.assertAlmostEqual(m["utilisation"], 3 / 5)
        self.assertAlmostEqual(m["per_class"]["urgent"]["mean"], 0.0)
        self.assertAlmostEqual(m["per_class"]["patient"]["mean"], 3.0)
        self.assertEqual(m["per_class"]["normal"]["count"], 0)
        self.assertIsNone(m["per_class"]["normal"]["mean"])
        # per-client means: c1=2, c2=2 -> perfectly fair
        self.assertAlmostEqual(m["jain_fairness"], 1.0)


class BaselineOrderTest(unittest.TestCase):
    def test_fifo_order_on_tiny_trace(self):
        trace = tiny_trace([
            TraceRequest("r1", "c1", 0, urgency=0.5, urgency_class="patient"),
            TraceRequest("r2", "c2", 0, urgency=10, urgency_class="urgent"),
            TraceRequest("r3", "c3", 1, urgency=10, urgency_class="urgent"),
        ])
        result = run_fifo(trace, capacity=1)
        self.assertEqual(result["completion_order"], ["r1", "r2", "r3"])
        self.assertEqual(result["latencies"], {"r1": 0, "r2": 1, "r3": 1})

    def test_priority_order_on_tiny_trace(self):
        trace = tiny_trace([
            TraceRequest("r1", "c1", 0, urgency=0.5, urgency_class="patient"),
            TraceRequest("r2", "c2", 0, urgency=10, urgency_class="urgent"),
            TraceRequest("r3", "c3", 0, urgency=3, urgency_class="normal"),
            TraceRequest("r4", "c4", 0, urgency=10, urgency_class="urgent"),
        ])
        result = run_priority(trace, capacity=1)
        # urgent class first (FIFO inside), then normal, then patient
        self.assertEqual(result["completion_order"],
                         ["r2", "r4", "r3", "r1"])

    def test_identical_trace_across_strategies_not_mutated(self):
        trace = generate_trace("bursty", seed=42, duration=120)
        before = trace_fingerprint(trace)
        fifo = run_fifo(trace, capacity=4)
        self.assertEqual(trace_fingerprint(trace), before)
        prio = run_priority(trace, capacity=4)
        self.assertEqual(trace_fingerprint(trace), before)
        # Same trace in, same submitted/completed counts out.
        self.assertEqual(fifo["metrics"]["submitted"],
                         prio["metrics"]["submitted"])
        self.assertEqual(fifo["metrics"]["completed"],
                         len(trace.requests))
        self.assertEqual(prio["metrics"]["completed"],
                         len(trace.requests))
        if CORE:
            tb = run_timebank(trace, capacity=4)
            self.assertEqual(trace_fingerprint(trace), before)
            self.assertEqual(tb["metrics"]["submitted"],
                             fifo["metrics"]["submitted"])

    def test_priority_helps_urgent_under_overload(self):
        trace = generate_trace("overload", seed=42)
        fifo = run_fifo(trace, capacity=4)["metrics"]
        prio = run_priority(trace, capacity=4)["metrics"]
        self.assertLess(prio["per_class"]["urgent"]["mean"],
                        fifo["per_class"]["urgent"]["mean"])
        self.assertGreater(prio["per_class"]["patient"]["mean"],
                           fifo["per_class"]["patient"]["mean"])


@unittest.skipUnless(CORE, "timebank.core not merged yet (Slice A)")
class TimeBankRunnerTest(unittest.TestCase):
    def test_timebank_completes_and_reports_extras(self):
        trace = generate_trace("steady", seed=42, duration=200)
        m = run_timebank(trace, capacity=4)["metrics"]
        self.assertEqual(m["completed"], m["submitted"])
        for key in ("default_rate", "writeoffs", "mean_final_debt",
                    "patience_issued", "interest_paid",
                    "credit_concentration_top_decile",
                    "mean_clearing_price"):
            self.assertIn(key, m)

    def test_urgent_benefits_vs_fifo_under_overload(self):
        trace = generate_trace("overload", seed=42)
        fifo = run_fifo(trace, capacity=4)["metrics"]
        tb = run_timebank(trace, capacity=4)["metrics"]
        self.assertLess(tb["per_class"]["urgent"]["mean"],
                        fifo["per_class"]["urgent"]["mean"])

    def test_defaults_occur_under_overload(self):
        trace = generate_trace("overload", seed=42)
        m = run_timebank(trace, capacity=4)["metrics"]
        self.assertGreater(m["defaults_total"], 0,
                           "spender borrowing should default under overload")
        self.assertGreater(m["default_rate"], 0)

    def test_gaming_advantage_measured(self):
        trace = generate_trace("gaming", seed=42)
        m = run_timebank(trace, capacity=4)["metrics"]
        self.assertIsNotNone(m["gamer_spend_mean_latency"])
        self.assertIsNotNone(m["honest_spend_mean_latency"])
        self.assertIsNotNone(m["gaming_advantage_ratio"])


class CliTest(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, os.path.join(REPO_ROOT, "bin", "timebank"),
             *args],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=300)

    def test_usage_exit_2(self):
        self.assertEqual(self.run_cli().returncode, 2)
        self.assertEqual(self.run_cli("bogus").returncode, 2)
        self.assertEqual(self.run_cli("demo", "extra").returncode, 2)

    @unittest.skipUnless(CORE, "timebank.core not merged yet (Slice A)")
    def test_demo_exit_0_and_narrates(self):
        proc = self.run_cli("demo")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("clearing price", proc.stdout)
        self.assertIn("simulated credits", proc.stdout.lower())

    @unittest.skipUnless(CORE, "timebank.core not merged yet (Slice A)")
    def test_bench_exit_0(self):
        proc = self.run_cli("bench")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("overload", proc.stdout)


@unittest.skipUnless(CORE, "timebank.core not merged yet (Slice A)")
class BenchmarkStructureTest(unittest.TestCase):
    def test_benchmark_writes_results_json(self):
        proc = subprocess.run(
            [sys.executable, os.path.join(REPO_ROOT, "bench", "benchmark.py")],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=600)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        path = os.path.join(REPO_ROOT, "bench", "results.json")
        with open(path, encoding="utf-8") as fh:
            results = json.load(fh)
        self.assertEqual(results["seed"], 42)
        self.assertEqual(set(results["scenarios"]), set(sim.SCENARIOS))
        for scenario, entry in results["scenarios"].items():
            self.assertEqual(set(entry["strategies"]), set(sim.STRATEGIES),
                             scenario)
            for strategy, m in entry["strategies"].items():
                for key in ("latency_mean", "latency_p50", "latency_p95",
                            "latency_p99", "max_wait", "jain_fairness",
                            "utilisation", "completed", "per_class"):
                    self.assertIn(key, m, f"{scenario}/{strategy}")
            tb = entry["strategies"]["timebank"]
            for key in ("default_rate", "writeoffs", "mean_final_debt",
                        "patience_issued", "interest_paid"):
                self.assertIn(key, tb, scenario)
        overload = results["scenarios"]["overload"]
        self.assertGreater(overload["load_vs_capacity"], 1.0)


if __name__ == "__main__":
    unittest.main()
