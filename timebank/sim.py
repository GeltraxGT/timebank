"""Seeded simulation workloads and strategy runners for TimeBank.

Simulated credits only; no real money, no real network.

Trace format
------------
A trace is a :class:`Trace`: a scenario name, the seed that produced it,
the arrival horizon (``duration`` ticks), a dict of account specs
(``client_id -> {"archetype", "credit_limit", "initial_balance"}``) and a
list of :class:`TraceRequest` sorted by ``(arrival, req_id)``.  A trace is
fully deterministic given ``(scenario, seed, duration, capacity)`` and is
never mutated by a runner, so TimeBank, FIFO and strict priority can be
run on the *identical* arrival trace.

Latency of a request is ``completion_tick - arrival_tick`` (0 means it was
served in the tick it arrived).  One slot per request per tick; generated
requests all have ``size == 1`` (the runners also support ``size > 1``).
After the arrival horizon the runners keep ticking (draining) until every
request completes or a generous drain cap is hit; latency statistics cover
completed requests only, and ``completed``/``submitted`` make any censoring
visible rather than hiding it.

Client archetypes
-----------------
- ``urgent``: steady arrivals, urgency 10, class ``urgent``.  Bids its
  urgency (no override).
- ``patient``: steady arrivals, urgency 0.5, class ``patient``.  Bids its
  urgency, so banked patience does not raise its bid -- an honest property
  of the contract's default bid rule worth seeing in the numbers.
- ``bursty``: near-silent except during periodic burst windows, urgency 3,
  class ``normal``.
- ``saver``: mostly low-urgency "farm" requests (urgency 0.3) that wait
  and bank patience, plus rare "spend" requests with an explicit high bid
  (30) and a small credit limit (5), so spending power mostly has to be
  earned by waiting first.
- ``spender`` (spender/borrower): frequent high-urgency requests with an
  explicit bid of 15 against a small credit limit (25).  Borrows to jump
  the queue, pays interest, and is expected to default under overload.
- ``gamer`` (Sybil): one actor split across many identities.  ASSUMPTION:
  the core API has no transfers between accounts, so farmed credits cannot
  be moved to a main identity.  Each gamer identity therefore farms with
  low-urgency requests (urgency 0.2) and spends its *own* earnings on its
  own rare high-bid (40) requests.  The ``honest`` client runs the same
  aggregate farm/spend arrival rates through a single identity, with an
  aggregate credit limit equal to the gamer fleet's total, so the only
  differences left are identity splitting itself (per-identity credit and
  freeze/default isolation).  Note patience is paid per queued *request*,
  not per account, so splitting does not multiply farming income when the
  aggregate request rate is held equal; the measured gaming advantage
  (``gaming_advantage_ratio`` > 1 means gamer spend requests were faster
  than honest spend requests) shows whatever residual edge remains.

Chosen market parameters (documented, tunable via ``market_kwargs``)
--------------------------------------------------------------------
``patience_rate=1.0`` (contract default), ``interest_rate=0.02`` per tick
(double the contract default so debt bites within a few hundred ticks),
``freeze_ticks=50`` (contract default), ``min_price=0.0``.  Credit limits
are per archetype as above; ordinary clients get the contract default 100.

Scenarios (arrival rates are quoted at the reference capacity of 4
slots/tick and scale linearly with ``capacity``)
--------------------------------------------------------------------
- ``steady``: ~0.95x capacity, mixed urgent/patient/bursty/saver.
- ``bursty``: ~0.65x capacity on average, but burst windows push the
  instantaneous rate well above capacity, then queues drain.
- ``overload``: ~1.45x capacity sustained for the whole horizon
  (genuinely congested: arrivals exceed capacity), with spenders borrowing
  and savers spending; the queue only drains after arrivals stop.
- ``gaming``: ~1.05x capacity background load plus the Sybil gamer fleet
  and the matched honest client.
"""

from __future__ import annotations

import copy
import math
import random
from dataclasses import dataclass, field

try:  # Slice A core may not be merged yet; baselines/metrics work without it.
    from timebank.core import Market, Request

    CORE_AVAILABLE = True
except Exception:  # pragma: no cover - exercised only pre-integration
    Market = None  # type: ignore[assignment]
    Request = None  # type: ignore[assignment]
    CORE_AVAILABLE = False

SCENARIOS = ("steady", "bursty", "overload", "gaming")
REFERENCE_CAPACITY = 4
DEFAULT_DURATION = {"steady": 600, "bursty": 600, "overload": 400, "gaming": 600}
MARKET_KWARGS = {
    "patience_rate": 1.0,
    "interest_rate": 0.02,
    "freeze_ticks": 50,
    "min_price": 0.0,
}
CLASS_RANK = {"urgent": 0, "normal": 1, "patient": 2}


@dataclass
class TraceRequest:
    req_id: str
    client_id: str
    arrival: int
    urgency: float = 1.0
    urgency_class: str = "normal"
    archetype: str = "normal"
    size: int = 1
    bid: float | None = None  # explicit per-slot bid override (TimeBank only)
    kind: str = "regular"  # "regular" | "farm" | "spend"


@dataclass
class Trace:
    scenario: str
    seed: int
    duration: int
    capacity: int
    accounts: dict = field(default_factory=dict)
    requests: list = field(default_factory=list)

    @property
    def arrival_rate(self) -> float:
        return len(self.requests) / self.duration if self.duration else 0.0


# --------------------------------------------------------------------------
# Trace generation
# --------------------------------------------------------------------------

def _client(trace, client_id, archetype, credit_limit=100.0, initial_balance=0.0):
    trace.accounts[client_id] = {
        "archetype": archetype,
        "credit_limit": float(credit_limit),
        "initial_balance": float(initial_balance),
    }


def generate_trace(scenario, seed=42, duration=None, capacity=REFERENCE_CAPACITY):
    """Deterministically generate an arrival trace for ``scenario``."""
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario {scenario!r}; expected one of {SCENARIOS}")
    if duration is None:
        duration = DEFAULT_DURATION[scenario]
    scale = capacity / REFERENCE_CAPACITY
    # Stable per-scenario stream: same seed, different scenario -> different trace.
    rng = random.Random(f"timebank:{scenario}:{seed}")
    trace = Trace(scenario=scenario, seed=seed, duration=duration, capacity=capacity)
    counter = [0]

    def emit(client_id, tick, urgency, urgency_class, archetype, bid=None, kind="regular"):
        counter[0] += 1
        trace.requests.append(
            TraceRequest(
                req_id=f"r{counter[0]:06d}",
                client_id=client_id,
                arrival=tick,
                urgency=urgency,
                urgency_class=urgency_class,
                archetype=archetype,
                bid=bid,
                kind=kind,
            )
        )

    def bernoulli(client_id, rate, urgency, urgency_class, archetype, bid=None, kind="regular"):
        p = min(1.0, rate * scale)
        for tick in range(duration):
            if rng.random() < p:
                emit(client_id, tick, urgency, urgency_class, archetype, bid, kind)

    def add_urgent(n, rate):
        for i in range(n):
            cid = f"urgent-{i}"
            _client(trace, cid, "urgent")
            bernoulli(cid, rate, 10.0, "urgent", "urgent")

    def add_patient(n, rate):
        for i in range(n):
            cid = f"patient-{i}"
            _client(trace, cid, "patient")
            bernoulli(cid, rate, 0.5, "patient", "patient")

    def add_normal(n, rate):
        for i in range(n):
            cid = f"normal-{i}"
            _client(trace, cid, "normal")
            bernoulli(cid, rate, 3.0, "normal", "normal")

    def add_saver(n, farm_rate, spend_rate):
        for i in range(n):
            cid = f"saver-{i}"
            _client(trace, cid, "saver", credit_limit=5.0)
            bernoulli(cid, farm_rate, 0.3, "patient", "saver", kind="farm")
            bernoulli(cid, spend_rate, 9.0, "urgent", "saver", bid=30.0, kind="spend")

    def add_spender(n, rate):
        for i in range(n):
            cid = f"spender-{i}"
            _client(trace, cid, "spender", credit_limit=25.0)
            bernoulli(cid, rate, 12.0, "urgent", "spender", bid=15.0, kind="spend")

    if scenario == "steady":
        add_urgent(4, 0.18)      # 0.72/tick
        add_patient(8, 0.25)     # 2.00/tick
        add_normal(4, 0.15)      # 0.60/tick
        add_saver(4, 0.12, 0.012)  # ~0.53/tick   total ~3.85/4 = 0.96x
    elif scenario == "bursty":
        add_urgent(4, 0.12)      # 0.48/tick
        add_patient(8, 0.15)     # 1.20/tick
        for i in range(6):       # burst windows: 15 ticks every 120
            cid = f"bursty-{i}"
            _client(trace, cid, "bursty")
            for tick in range(duration):
                in_burst = (tick % 120) < 15
                p = min(1.0, (0.9 if in_burst else 0.02) * scale)
                if rng.random() < p:
                    emit(cid, tick, 3.0, "normal", "bursty")
        # average total ~2.5/4, instantaneous burst rate ~7/4
    elif scenario == "overload":
        add_urgent(6, 0.25)      # 1.50/tick
        add_patient(10, 0.30)    # 3.00/tick
        add_spender(2, 0.35)     # 0.70/tick, borrowing against limit 25
        add_saver(4, 0.15, 0.015)  # ~0.66/tick  total ~5.86/4 = 1.46x
    elif scenario == "gaming":
        add_urgent(4, 0.15)      # 0.60/tick background
        add_patient(8, 0.20)     # 1.60/tick
        add_normal(4, 0.15)      # 0.60/tick
        n_gamer = 10
        for i in range(n_gamer):
            cid = f"gamer-{i}"
            _client(trace, cid, "gamer", credit_limit=10.0)
            bernoulli(cid, 0.06, 0.2, "patient", "gamer", kind="farm")
            bernoulli(cid, 0.008, 9.0, "urgent", "gamer", bid=40.0, kind="spend")
        # Honest single identity: same aggregate rates, aggregate credit equal.
        _client(trace, "honest-0", "honest", credit_limit=10.0 * n_gamer)
        bernoulli("honest-0", 0.06 * n_gamer, 0.2, "patient", "honest", kind="farm")
        bernoulli("honest-0", 0.008 * n_gamer, 9.0, "urgent", "honest",
                  bid=40.0, kind="spend")
        # total ~4.16/4 = 1.04x

    trace.requests.sort(key=lambda r: (r.arrival, r.req_id))
    return trace


# --------------------------------------------------------------------------
# Metrics (pure; no core needed)
# --------------------------------------------------------------------------

def percentile(values, pct):
    """Nearest-rank percentile; ``None`` for an empty sample."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return ordered[rank - 1]


def jain_fairness(values):
    """Jain's fairness index over per-client values; 1.0 is perfectly equal."""
    vals = [float(v) for v in values]
    if not vals:
        return None
    denom = len(vals) * sum(v * v for v in vals)
    if denom == 0:
        return 1.0  # all zero: perfectly (trivially) equal
    return (sum(vals) ** 2) / denom


def _latency_stats(latencies):
    if not latencies:
        return {"count": 0, "mean": None, "p50": None, "p95": None,
                "p99": None, "max": None}
    return {
        "count": len(latencies),
        "mean": sum(latencies) / len(latencies),
        "p50": percentile(latencies, 50),
        "p95": percentile(latencies, 95),
        "p99": percentile(latencies, 99),
        "max": max(latencies),
    }


def compute_metrics(trace, completion_tick, slots_used, ticks_run, capacity):
    """Metrics from a ``req_id -> completion tick`` map.  Pure function."""
    by_id = {r.req_id: r for r in trace.requests}
    latencies = {}
    per_class = {}
    per_client = {}
    spend_latency = {"gamer": [], "honest": []}
    for req_id, done_tick in completion_tick.items():
        req = by_id[req_id]
        lat = done_tick - req.arrival
        latencies[req_id] = lat
        per_class.setdefault(req.urgency_class, []).append(lat)
        per_client.setdefault(req.client_id, []).append(lat)
        if req.kind == "spend" and req.archetype in spend_latency:
            spend_latency[req.archetype].append(lat)

    overall = _latency_stats(list(latencies.values()))
    metrics = {
        "submitted": len(trace.requests),
        "completed": len(latencies),
        "ticks_run": ticks_run,
        "capacity": capacity,
        "utilisation": (slots_used / (capacity * ticks_run)) if ticks_run else 0.0,
        "latency_mean": overall["mean"],
        "latency_p50": overall["p50"],
        "latency_p95": overall["p95"],
        "latency_p99": overall["p99"],
        "max_wait": overall["max"],
        "per_class": {cls: _latency_stats(per_class.get(cls, []))
                      for cls in ("urgent", "normal", "patient")},
        "jain_fairness": jain_fairness(
            [sum(v) / len(v) for v in per_client.values()]),
        "clients_with_completions": len(per_client),
    }
    if spend_latency["gamer"] or spend_latency["honest"]:
        gamer_mean = (sum(spend_latency["gamer"]) / len(spend_latency["gamer"])
                      if spend_latency["gamer"] else None)
        honest_mean = (sum(spend_latency["honest"]) / len(spend_latency["honest"])
                       if spend_latency["honest"] else None)
        metrics["gamer_spend_mean_latency"] = gamer_mean
        metrics["honest_spend_mean_latency"] = honest_mean
        if gamer_mean is None or honest_mean is None:
            ratio = None
        elif gamer_mean == 0:
            # Both served instantly = no advantage; gamer instant while
            # honest waited = unbounded ratio, reported as None (means
            # above still show it) rather than a non-JSON infinity.
            ratio = 1.0 if honest_mean == 0 else None
        else:
            ratio = honest_mean / gamer_mean
        metrics["gaming_advantage_ratio"] = ratio
    return metrics


def _result(trace, completion_tick, completion_order, slots_used, ticks_run,
            capacity, extra=None):
    metrics = compute_metrics(trace, completion_tick, slots_used, ticks_run, capacity)
    if extra:
        metrics.update(extra)
    return {
        "metrics": metrics,
        "completion_order": completion_order,
        "latencies": {r.req_id: completion_tick[r.req_id] - r.arrival
                      for r in trace.requests if r.req_id in completion_tick},
    }


def _drain_cap(trace, capacity):
    total_slots = sum(r.size for r in trace.requests)
    return trace.duration + 3 * math.ceil(total_slots / max(1, capacity)) + 1000


# --------------------------------------------------------------------------
# Baselines: FIFO and strict priority, on the identical trace
# --------------------------------------------------------------------------

def _run_baseline(trace, capacity, key):
    pending = sorted(trace.requests, key=lambda r: (r.arrival, r.req_id))
    queue = []  # list of [TraceRequest, remaining]
    completion_tick, completion_order = {}, []
    slots_used = 0
    idx = 0
    tick = 0
    cap = _drain_cap(trace, capacity)
    while len(completion_tick) < len(trace.requests) and tick <= cap:
        while idx < len(pending) and pending[idx].arrival <= tick:
            queue.append([pending[idx], pending[idx].size])
            idx += 1
        queue.sort(key=lambda item: key(item[0]))
        served = queue[:capacity]
        for item in served:
            item[1] -= 1
            slots_used += 1
            if item[1] == 0:
                completion_tick[item[0].req_id] = tick
                completion_order.append(item[0].req_id)
        queue = [item for item in queue if item[1] > 0]
        tick += 1
    return _result(trace, completion_tick, completion_order, slots_used,
                   tick, capacity)


def run_fifo(trace, capacity):
    """First-in-first-out: order by (arrival, req_id)."""
    return _run_baseline(trace, capacity, key=lambda r: (r.arrival, r.req_id))


def run_priority(trace, capacity):
    """Strict priority by urgency class, FIFO within a class."""
    return _run_baseline(
        trace, capacity,
        key=lambda r: (CLASS_RANK.get(r.urgency_class, 1), r.arrival, r.req_id))


# --------------------------------------------------------------------------
# TimeBank runner (needs Slice A core)
# --------------------------------------------------------------------------

def run_timebank(trace, capacity, **market_kwargs):
    """Run the trace through ``timebank.core.Market``.

    Extra keyword arguments override :data:`MARKET_KWARGS`.  Raises
    ``RuntimeError`` if the core module is not available yet.
    """
    if not CORE_AVAILABLE:
        raise RuntimeError(
            "timebank.core is not available (Slice A not merged yet); "
            "refusing to fabricate TimeBank results")
    kwargs = dict(MARKET_KWARGS)
    kwargs.update(market_kwargs)
    market = Market(capacity=capacity, **kwargs)
    accounts = {}
    for client_id, spec in sorted(trace.accounts.items()):
        accounts[client_id] = market.add_account(
            client_id,
            balance=spec.get("initial_balance", 0.0),
            credit_limit=spec.get("credit_limit", 100.0),
        )

    pending = sorted(trace.requests, key=lambda r: (r.arrival, r.req_id))
    completion_tick, completion_order = {}, []
    slots_used = 0
    clearing_prices = []
    defaults_total = 0
    defaulted_clients = set()
    idx = 0
    tick = 0
    cap = _drain_cap(trace, capacity)
    while len(completion_tick) < len(trace.requests) and tick <= cap:
        while idx < len(pending) and pending[idx].arrival <= tick:
            r = pending[idx]
            market.submit(Request(
                req_id=r.req_id, client_id=r.client_id, arrival=r.arrival,
                size=r.size, urgency=r.urgency, bid=r.bid))
            idx += 1
        result = market.tick(tick)
        slots_used += len(result.allocations)
        if result.allocations:
            clearing_prices.append(result.clearing_price)
        defaults_total += len(result.defaults)
        defaulted_clients.update(result.defaults)
        for req_id in result.completed:
            completion_tick[req_id] = tick
            completion_order.append(req_id)
        tick += 1

    ledger = {}
    try:
        ledger = dict(market.ledger_totals() or {})
    except Exception:
        ledger = {}
    balances = {cid: acct.balance for cid, acct in accounts.items()}
    debts = [max(0.0, -b) for b in balances.values()]
    positives = sorted((b for b in balances.values() if b > 0), reverse=True)
    top_n = max(1, math.ceil(0.1 * len(balances))) if balances else 0
    extra = {
        "default_rate": (len(defaulted_clients) / len(accounts)) if accounts else 0.0,
        "defaults_total": defaults_total,
        "accounts_defaulted": len(defaulted_clients),
        "writeoffs": ledger.get("writeoffs"),
        "patience_issued": ledger.get("patience_issued"),
        "interest_paid": ledger.get("interest"),
        "payments": ledger.get("payments"),
        "mean_final_debt": (sum(debts) / len(debts)) if debts else 0.0,
        "mean_final_balance": (sum(balances.values()) / len(balances))
        if balances else 0.0,
        "credit_concentration_top_decile": (
            sum(positives[:top_n]) / sum(positives)) if positives else 0.0,
        "mean_clearing_price": (sum(clearing_prices) / len(clearing_prices))
        if clearing_prices else None,
        "max_clearing_price": max(clearing_prices) if clearing_prices else None,
        "final_balances": balances,
    }
    return _result(trace, completion_tick, completion_order, slots_used,
                   tick, capacity, extra=extra)


STRATEGIES = ("timebank", "fifo", "priority")


def run_strategy(name, trace, capacity, **market_kwargs):
    if name == "timebank":
        return run_timebank(trace, capacity, **market_kwargs)
    if name == "fifo":
        return run_fifo(trace, capacity)
    if name == "priority":
        return run_priority(trace, capacity)
    raise ValueError(f"unknown strategy {name!r}; expected one of {STRATEGIES}")


def trace_fingerprint(trace):
    """Deep-copied, comparable snapshot (used to prove runners don't mutate)."""
    return copy.deepcopy((trace.accounts, trace.requests))
