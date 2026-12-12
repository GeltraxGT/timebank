# TimeBank — CONTRACT (binding)

Crazy slate 4. GeltraxGT only. Python stdlib only. Simulated credits only —
labelled everywhere; no real money, no real network.

## Idea

A latency trading market. Clients **bank patience**: every tick a queued
request waits, its account earns patience credits. Clients **spend** credits
to buy service slots in a per-tick uniform-price auction, and may **borrow**
against future patience (negative balance down to a credit limit) paying
interest per tick. Accounts that sink past their limit **default**: debt is
restructured, the credit limit is cut, borrowing freezes for a while.

## Core model (Slice A: `timebank/core.py`)

```python
@dataclass
class Account:
    client_id: str
    balance: float = 0.0          # negative = debt
    credit_limit: float = 100.0
    defaults: int = 0
    frozen_until: int = -1        # tick until which borrowing is frozen

@dataclass
class Request:
    req_id: str
    client_id: str
    arrival: int                  # tick
    size: int = 1                 # service slots needed, >= 1
    urgency: float = 1.0          # value of one tick saved; default bid basis
    deadline: int | None = None
    remaining: int = ...          # defaults to size
    bid: float | None = None      # explicit bid override per slot

@dataclass
class TickResult:
    tick: int
    allocations: list[str]        # req_ids that received a slot
    payments: dict[str, float]    # req_id -> credits paid this tick
    clearing_price: float
    patience_paid: dict[str, float]   # client_id -> credits earned
    interest_paid: dict[str, float]   # client_id -> credits charged
    defaults: list[str]           # client_ids that defaulted this tick
    completed: list[str]          # req_ids finished this tick

class Market:
    BANK_ID = "__bank__"
    def __init__(self, capacity: int, patience_rate: float = 1.0,
                 interest_rate: float = 0.01, freeze_ticks: int = 50,
                 min_price: float = 0.0): ...
    def add_account(self, client_id, balance=0.0, credit_limit=100.0) -> Account
    def submit(self, request: Request) -> None
    def tick(self, now: int) -> TickResult
    def queued(self) -> list[Request]
    def ledger_totals(self) -> dict   # patience_issued, payments, interest, writeoffs
    def total_balance(self) -> float  # sum over all accounts incl. bank
```

### Tick semantics (exact order)

1. **Interest**: for each account with `balance < 0`, charge
   `abs(balance) * interest_rate`, paid to the bank account.
2. **Default check**: if `balance < -credit_limit` after interest, the
   account defaults: debt is written down to `-credit_limit / 4` — half
   the new limit after halving, so interest alone does not instantly
   re-trigger default (bank
   absorbs the writeoff, recorded in ledger), `credit_limit` is halved,
   `frozen_until = now + freeze_ticks`, `defaults += 1`. At most one
   default per account per tick.
3. **Bids**: each queued request bids per slot:
   `bid = request.bid if set else request.urgency`, then capped by
   affordability: a client may not pay more this tick in total than
   `balance + credit_limit` (or `max(balance, 0)` while frozen).
   Bids are floored at 0. A client with several queued requests bids on
   each, but total payments that tick never exceed affordability —
   allocate greedily and stop when the next win would breach it.
4. **Clearing**: sort queued requests by bid descending, tie-break by
   arrival then req_id (deterministic). Allocate up to `capacity` slots,
   at most one slot per request per tick. Uniform clearing price =
   highest losing bid (floored at `min_price`); if there are no losers,
   price = lowest winning bid (floored at `min_price`); each winner pays
   `min(price, own bid)`. Payments go to the bank.
5. **Service**: allocated requests decrement `remaining`; at 0 they
   complete and leave the queue.
6. **Patience**: every queued request that received no slot earns its
   client `patience_rate` credits, paid by the bank.

### Accounting invariants (must be tested)

- **Conservation**: `total_balance()` (incl. bank) is constant across
  ticks, including through defaults/writeoffs.
- Payments per client per tick never exceed affordability at bid time.
- Allocations per tick `<= capacity`; at most one slot per request.
- No account's balance goes below `-credit_limit` except transiently via
  interest within a tick (default handling then restructures it).
- Determinism: same inputs -> same TickResults.

## Simulation (Slice B: `timebank/sim.py`, `bench/benchmark.py`, `bin/timebank`)

- Client archetypes with seeded arrival processes: urgent, patient,
  bursty, saver, spender/borrower, and a Sybil gamer (one actor split
  across many identities farming patience) — gaming measured, not hidden.
- Baselines on the **identical arrival trace**: FIFO and strict priority
  (by urgency class), same capacity, one slot per request per tick.
- Scenarios: steady, bursty, overload, gaming.
- Metrics per strategy: mean/p50/p95/p99 latency overall and per class,
  max wait, Jain fairness over per-client mean latency, utilisation,
  completed count; TimeBank additionally: default rate (accounts ever
  defaulted / accounts), total writeoffs, mean debt, credit concentration.
- `bench/benchmark.py` deterministic (seed 42) writes `bench/results.json`.
  If core is not yet merged, results must be regenerated at integration
  against the real core — never commit fabricated numbers.
- CLI `bin/timebank demo|bench`, exit 0/2/1. Demo prints a small market
  run in words; bench runs benchmark and prints the table.

## SPEC + demo (Slice C: `SPEC.md`, `web/`, `index.html`)

- `SPEC.md` RFC-style, explicitly not an IETF document: accounts,
  patience issuance, auction clearing, interest, credit limits, default
  restructuring, fairness floor discussion (is there one? state honestly
  if starvation is possible and what bounds it), gaming (Sybil patience
  farming, bid shading, collusion, wash waiting), honest limits.
- `web/` self-contained demo (no external resources): time market floor —
  accounts with balance/debt bars, queued requests, per-tick clearing with
  price, patience earnings, defaults flashing, controls for interest /
  patience rate / capacity, latency chart vs FIFO toggle, loading state,
  status in words not colour alone, keyboard support, reduced-motion.
  Honestly labelled in-browser simulation mirroring core rules.
- `index.html` at repo root redirects to `web/`; favicon included.

## Rules for all slices

- Branch per slice, PR per slice, merge only after green CI
  (Python 3.10 + 3.12, `python -m unittest discover -s tests`).
- Push via `~/workspace/ci-healer-tools/api_push.py <clone> <branch> timebank`
  (plain git push never works for GeltraxGT). Note: API push may drop the
  executable bit on `bin/timebank`; integration restores mode 100755.
- Identity: GeltraxGT <88043201+GeltraxGT@users.noreply.github.com>.
- Real PRs/issues, no backdating. Never read/print/commit credentials.
- Honest limits in README/SPEC: simulated credits, gaming discussed.
