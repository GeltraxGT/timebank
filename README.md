# TimeBank

**A latency trading market.** Clients bank patience — every tick a queued
request waits, its account earns credits. Clients spend credits to win
service slots in a per-tick uniform-price auction, and may borrow against
future patience (negative balance, down to a credit limit) at interest.
Sink past the limit and you default: debt is restructured, the limit is
cut, borrowing freezes.

Crazy Concepts slate 4 · GeltraxGT · **simulated credits only** — no real
money, no real network, no real service is allocated.

- Live demo: https://geltraxgt.github.io/timebank/
- Spec: [SPEC.md](SPEC.md) · Contract: [CONTRACT.md](CONTRACT.md)
- Benchmark data: [bench/results.json](bench/results.json)

![Time market floor](docs/screenshots/demo.png)
![Market clearing over time](docs/screenshots/market.gif)

## How it works

Per tick, exactly in this order (SPEC §5):

1. **Interest** — negative balances are charged `interest_rate` per tick,
   paid to the bank.
2. **Default check** — `balance < -credit_limit` restructures: balance
   written up to `-credit_limit / 4` (bank absorbs the writeoff), limit
   halved, borrowing frozen for `freeze_ticks`.
3. **Bids** — each queued request bids its urgency (or an explicit bid),
   capped by affordability: a client never pays more in a tick than
   `balance + credit_limit` (held credits only while frozen).
4. **Clearing** — uniform price: highest losing bid; winners pay
   `min(price, own bid)`. At most `capacity` slots, one per request.
5. **Service** — allocated requests progress; finished ones leave.
6. **Patience** — every unallocated queued request earns its client
   `patience_rate` credits from the bank.

Accounting is exact: total balance across all accounts **including the
bank** is conserved through payments, interest, patience issuance and
default writeoffs. That invariant is tested every tick over seeded runs.

## Quickstart

```bash
git clone https://github.com/GeltraxGT/timebank.git
cd timebank
./bin/timebank demo     # narrated small market
./bin/timebank bench    # full benchmark, writes bench/results.json
python3 -m unittest discover -s tests -v
```

Python 3.10+, standard library only.

## Benchmark (real run, seed 42, `bench/results.json`)

Capacity 4 slots/tick; market `patience_rate=1.0`, `interest_rate=0.02`,
`freeze_ticks=50`. All three strategies run the **identical** seeded
arrival trace. Latency = completion − arrival tick.

| scenario (load) | strategy | mean | p95 | p99 | urgent mean | patient mean | Jain | defaults |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| steady (0.91×) | fifo | 0.9 | 3 | 4 | 0.6 | 0.9 | 0.894 | – |
| | priority | 0.9 | 4 | 5 | 0.0 | 1.4 | 0.576 | – |
| | **timebank** | 0.9 | 5 | 12 | 0.5 | 1.1 | 0.464 | 55 events, 65% of accounts |
| bursty (0.65×) | fifo | 3.1 | 11 | 13 | 1.8 | 2.0 | 0.746 | – |
| | priority | 3.1 | 17 | 23 | 0.0 | 4.0 | 0.762 | – |
| | **timebank** | 3.1 | 17 | 22 | 1.1 | 3.9 | 0.872 | 33 events, 33% |
| overload (1.40×) | fifo | 79.6 | 152 | 158 | 79.3 | 79.9 | 0.998 | – |
| | priority | 79.6 | 185 | 189 | 0.0 | 130.8 | 0.635 | – |
| | **timebank** | 79.6 | 322 | 475 | 0.9 | 130.2 | 0.461 | 39 events, 36% |
| gaming (1.05×) | fifo | 16.2 | 26 | 28 | 16.3 | 16.3 | 0.997 | – |
| | priority | 16.2 | 36 | 37 | 0.0 | 23.9 | 0.699 | – |
| | **timebank** | 16.2 | 74 | 93 | 0.8 | 23.5 | 0.424 | 30 events, 48% |

### Honest reading

- **The market redistributes latency; it does not create capacity.**
  Mean latency is identical across strategies in every scenario (all
  work-conserving, same trace). What changes is *who* waits.
- **Urgent clients get near-priority treatment without declaring a
  class**: urgent mean 0.5–1.1 ticks vs FIFO's 0.6–79.3, close to strict
  priority's 0.0 — paid for by patient clients, about as under priority.
- **The tail is worse than priority, sometimes much worse** (overload
  p99 475 vs 189, max wait 503): frozen/defaulted accounts and
  low-urgency requests can starve. There is no fairness floor in the
  core; Jain fairness is the worst of the three in three scenarios.
  Patience accrual funds a winning bid but does not place one — the
  default bid is constant urgency (SPEC §9).
- **Defaults are common, not exceptional**: 33–65% of accounts default
  at least once, with serial defaults. At 2%/tick, interest is brutal.
  The first benchmark run exposed a design bug — writing debt down to
  exactly the new limit let next tick's interest re-trigger default
  forever (739 default events from 4 accounts). Fixed to a quarter-limit
  write-down, with a regression test; serial default remains a real
  behaviour, now at a sane rate.
- **Patience issuance is inflationary.** Under overload the bank issued
  178,633 patience credits against 1,563 in payments; mean final
  balance was 8,054 credits. Prices are capped by urgency bids, so
  credits pile up and the bank's balance goes deeply negative. A real
  deployment needs demurrage, issuance caps, or prices that scale with
  the money supply — none implemented here.
- **Sybil splitting bought nothing in this model** (gaming advantage
  ratio 1.000): patience is per queued request and credits don't
  transfer between identities, so ten identities farm no more than one.
  That is a property of these rules, not a proof about real systems
  where identity is cheap and transfers exist (SPEC §10).
- **In steady state the market is mostly overhead**: urgent gain over
  FIFO is 0.1 ticks, bought with a worse tail and 55 default events.

## Honest limits

- Simulated credits, simulated arrivals, one simulated link. Parameters
  (interest, patience rate, credit limits) are chosen, not measured;
  results are parameter-sensitive.
- Identity cost is unsolved: default-and-reenter, credit-limit farming
  and collusion are discussed in SPEC §10, not prevented.
- No fairness floor; starvation is possible by design and measured above.
- Bids default to declared urgency — clients can lie about urgency if
  they can pay; the market prices the lie, it does not detect it.
- Single market, no federation, no persistence, no auth/encryption.

## Future work

Demurrage / issuance caps against patience inflation; ageing bid
policies with a starvation bound; fairness floor reserved capacity;
signed accounts and identity cost; market federation; second
implementation against SPEC.md.

## Layout

- `timebank/core.py` — market, accounts, clearing, defaults
- `timebank/sim.py` — archetypes, scenarios, FIFO/priority baselines
- `bench/benchmark.py` — seed-42 benchmark → `bench/results.json`
- `bin/timebank` — `demo|bench` CLI (exit 0/2/1)
- `web/` — self-contained market-floor demo (labelled simulation)
- `SPEC.md` — RFC-style specification (not an IETF document)
- `tests/` — unittest suite incl. accounting invariants

MIT licence.
