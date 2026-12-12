# TimeBank Protocol Specification

```
Crazy Concepts slate 4                                   GeltraxGT
Document: SPEC.md                                        December 2026
Category: Experimental

        TimeBank: A Latency Trading Market with Patience
              Credits, Borrowing, and Default

Abstract

   TimeBank is a simulated market for service latency.  Clients whose
   queued requests wait earn "patience credits"; clients spend credits
   in a per-tick uniform-price auction to buy service slots; and
   clients may borrow against future patience, paying interest, up to
   a credit limit.  Accounts that sink past their limit default: the
   debt is restructured, the limit is cut, and borrowing freezes.

   This document specifies the model implemented by the Python core
   (timebank/core.py, per CONTRACT.md) and mirrored by the in-browser
   demo (web/).  All credits are simulated.  There is no real money,
   no real network, and no real service being allocated.

Status of This Memo

   This is NOT an IETF document.  It is not an RFC, has not been
   reviewed by the IETF, IANA, or any standards body, and must not be
   cited as one.  It borrows the RFC layout purely because that layout
   is a convenient, familiar way to write a precise protocol-style
   specification.  The binding implementation contract for this
   repository is CONTRACT.md; where this document and CONTRACT.md
   disagree, CONTRACT.md wins and this document has a bug.
```

## Table of Contents

1. Introduction
2. Terminology
3. Accounts and Patience Issuance
4. Request and Bid Format
5. Per-Tick Clearing Algorithm
6. Interest
7. Credit Limits, Default Restructuring, and Freeze
8. Accounting and the Conservation Invariant
9. Fairness and Starvation Analysis
10. Gaming and Security Considerations
11. Comparison with FIFO, Strict Priority, and Auction Bandwidth
12. Honest Limits
13. Future Work

## 1. Introduction

Most schedulers decide who waits by a fixed rule: first come, first
served (FIFO); highest priority class first; earliest deadline first.
Those rules are simple and predictable, but they cannot express a
trade that real clients would often like to make: "this request is
urgent, let me go first, and I will wait longer next time to pay for
it." TimeBank makes that trade explicit and priced.

The market has three moving parts:

- **Patience issuance.** Every tick a queued request receives no
  service slot, its account earns `patience_rate` credits, paid by the
  bank. Waiting is therefore not pure loss; it accumulates a claim on
  future priority.
- **A per-tick uniform-price auction.** Each tick, up to `capacity`
  service slots are allocated to the highest bidders. All winners pay
  the same clearing price (capped at their own bid), set by the
  highest losing bid. A request's default bid is its urgency — its
  stated value of one tick saved.
- **Credit.** An account may spend below zero, down to
  `-credit_limit`, borrowing against patience it has not yet earned.
  Debt accrues interest per tick. Sinking past the limit triggers a
  default: restructuring, a halved limit, and a borrowing freeze.

The design question TimeBank explores is whether pricing latency this
way — with an explicit currency earned by waiting — beats fixed
scheduling rules on latency, fairness, and resistance to gaming, and
where it honestly does not. Section 9 gives the uncomfortable answer
on starvation; Section 10 gives the uncomfortable answers on gaming;
Section 12 lists what the simulation does not prove.

TimeBank is a research toy and a demo, not a deployable scheduler.
Credits are simulated, identities are free unless an operator makes
them costly (Section 10.1), and no parameter in this document has
been tuned against a production workload.

## 2. Terminology

The key words "MUST", "MUST NOT", "SHOULD", and "MAY" in this
document are to be interpreted as in RFC 2119, for precision of
language only; this document creates no obligations for anyone.

- **Tick**: one discrete round of the market. Time is integer ticks.
  All interest, clearing, service, and patience issuance happen once
  per tick, in the exact order of Section 5.1.
- **Capacity**: the maximum number of service slots allocated per
  tick. Capacity is a property of the market, set at construction
  (and adjustable in the demo).
- **Slot**: one unit of service in one tick. A request of size `k`
  needs `k` slots in total, but receives at most one slot per tick.
- **Account**: a client's credit balance, credit limit, default
  count, and freeze state (Section 3).
- **Balance**: credits held. Negative balance is debt.
- **Credit limit**: the most negative balance an account may reach
  through spending. Interest can push a balance transiently below
  `-credit_limit` within a tick; Section 7 then restructures it.
- **Patience credits**: credits issued by the bank to accounts whose
  queued requests waited unserved for a tick.
- **Urgency**: a request's stated value of one tick saved, in credits
  per slot. It is the default bid basis.
- **Bid**: credits per slot a request offers this tick. Either an
  explicit override or the urgency, then capped by affordability
  (Section 5.3).
- **Affordability**: the maximum total a client may pay in one tick:
  `balance + credit_limit`, or `max(balance, 0)` while frozen.
- **Clearing price**: the uniform per-slot price winners pay this
  tick, defined in Section 5.4.
- **Default**: the restructuring event of Section 7.
- **Frozen**: borrowing is suspended; the account may spend only
  credits it actually holds.
- **Bank**: the market's own account (`__bank__`), counterparty to
  every payment, interest charge, patience issuance, and writeoff.
  The bank's balance is normally negative by the amount of credit
  outstanding; that is bookkeeping, not insolvency.
- **Latency / wait**: for a completed request, completion tick minus
  arrival tick. (Benchmarks in `bench/` use the same definition for
  every strategy on an identical arrival trace.)

## 3. Accounts and Patience Issuance

### 3.1 Account record

```python
@dataclass
class Account:
    client_id: str
    balance: float = 0.0          # negative = debt
    credit_limit: float = 100.0
    defaults: int = 0
    frozen_until: int = -1        # tick until which borrowing is frozen
```

An account is created with `add_account(client_id, balance=0.0,
credit_limit=100.0)`. The market itself holds one special account,
the bank, with id `__bank__`. The bank MUST NOT submit requests, bid,
earn patience, or default.

### 3.2 Where credits come from

Credits enter circulation only as patience issuance, and leave only
as payments and interest; defaults move credits between the defaulter
and the bank as a writeoff (Section 8). There is no other mint. In
particular:

- A new account starts at its initial balance (default 0). It is not
  granted a signing bonus; its first spending power is its credit
  limit — it borrows first and earns later, if it chooses to.
- Patience is issued per unserved queued request per tick, at
  `patience_rate` credits (default 1.0), paid by the bank. A client
  with three requests waiting earns three times the rate. This
  per-request (not per-client) issuance is deliberate — each waiting
  request is a real unit of endured latency — and it is also the
  root of the Sybil and wash-waiting attacks in Sections 10.1–10.2.
- A request that receives a slot in a tick earns no patience that
  tick, even if it still has remaining size and stays queued.
- A completed request earns no patience for its completion tick
  (it received a slot that tick, by definition).

### 3.3 What patience issuance is, economically

Patience issuance is a transfer from future winners to current
waiters, intermediated by the bank: waiters accumulate credits, then
spend them (back to the bank) when they win. Over a long run in a
loaded market, issuance and payments roughly balance at a clearing
price related to the patience rate and the overload factor; the bank
balance drifts by the difference. Nothing in the mechanism targets a
price level — see parameter sensitivity, Section 12.3.

## 4. Request and Bid Format

### 4.1 Request record

```python
@dataclass
class Request:
    req_id: str
    client_id: str
    arrival: int                  # tick
    size: int = 1                 # service slots needed, >= 1
    urgency: float = 1.0          # value of one tick saved; default bid
    deadline: int | None = None
    remaining: int = ...          # defaults to size
    bid: float | None = None      # explicit bid override per slot
```

- `req_id` MUST be unique among queued requests; it is the final
  tie-break key (Section 5.4), so uniqueness is what makes clearing
  deterministic.
- `size` MUST be at least 1. `remaining` starts equal to `size` and
  decrements by one per slot received; at 0 the request completes
  and leaves the queue.
- `urgency` is in credits per slot. It SHOULD reflect how much the
  client values finishing one tick sooner; the mechanism cannot
  verify that it does (Section 10.3).
- `deadline` is carried for analysis and future policy (Section 13).
  The core clearing algorithm does not currently use it: a request
  past its deadline bids exactly like any other. Operators MUST NOT
  assume deadline enforcement.
- `bid`, when set, overrides urgency as the bid basis for every tick
  until changed. It is the hook for ageing bid policies
  (Section 9.4): a client (or a client library) MAY raise `bid` as
  the request waits.

### 4.2 Tick result record

Each tick returns a `TickResult`: the tick number, allocated
`req_ids`, per-request payments, the clearing price, per-client
patience paid, per-client interest paid, defaulted client ids, and
completed `req_ids`. Every credit movement in a tick MUST be
attributable through this record plus the ledger totals
(`patience_issued`, `payments`, `interest`, `writeoffs`); there are
no silent balance changes.

## 5. Per-Tick Clearing Algorithm

### 5.1 Exact tick order

`Market.tick(now)` MUST execute these steps in this order. The order
is observable — interest before the default check is what makes
interest-triggered defaults possible, and patience after service is
what denies patience to served requests — so implementations (core,
demo, any port) MUST NOT reorder them.

1. **Interest** (Section 6).
2. **Default check** (Section 7). At most one default per account
   per tick.
3. **Bids and affordability caps** (Section 5.3).
4. **Uniform-price clearing and allocation** (Section 5.4).
5. **Service**: winners decrement `remaining`; requests reaching 0
   complete and leave the queue.
6. **Patience**: every still-queued request that received no slot
   this tick earns its client `patience_rate` credits from the bank.

Arrivals are external to the tick: a request submitted before
`tick(now)` participates in that tick. Simulations decide their own
arrival process; the market does not generate demand.

### 5.2 Market parameters

```python
Market(capacity, patience_rate=1.0, interest_rate=0.01,
       freeze_ticks=50, min_price=0.0)
```

- `capacity`: slots per tick, at least 1 in any useful market.
- `patience_rate`: credits per unserved request per tick.
- `interest_rate`: fraction of outstanding debt charged per tick.
- `freeze_ticks`: borrowing-freeze duration after a default.
- `min_price`: floor under the clearing price. With the default 0,
  uncontested slots are free (or priced at the lowest winning bid
  when there are no losers; Section 5.4).

### 5.3 Bids and the affordability cap

For each queued request, the raw bid is:

```
raw_bid = request.bid if request.bid is not None else request.urgency
```

The effective bid is the raw bid capped by the client's
affordability and floored at 0:

```
affordability = max(balance, 0)            if now <= frozen_until
              = balance + credit_limit     otherwise
effective_bid = min(max(raw_bid, 0), max(affordability, 0))
```

Affordability is evaluated at bid time, after interest and defaults.
A client with several queued requests bids on each of them, but the
client's total payments in the tick MUST NOT exceed affordability.
Allocation is greedy in bid order (Section 5.4): when the next win
for a client would breach that client's affordability, that client
takes no further slots this tick. Because a winner never pays more
than its own effective bid (Section 5.4), capping bids and checking
the running total against affordability is sufficient to guarantee
the invariant.

Note what the cap does to a deeply indebted client: as balance
approaches `-credit_limit`, affordability approaches 0, effective
bids approach 0, and the client effectively stops competing until
patience earnings (or a default restructuring) restore headroom.
Credit exhaustion, not an explicit ban, is the first line of
discipline; the freeze (Section 7) is the second.

### 5.4 Clearing: ranking, allocation, uniform price

1. Sort queued requests by effective bid descending; tie-break by
   arrival tick ascending, then by `req_id` ascending. The sort MUST
   be total and deterministic: same queue, same order, every run.
2. Walk the sorted list, allocating one slot per request, until
   `capacity` slots are allocated or the list is exhausted, skipping
   (for this tick) any request whose client has no affordability
   headroom left for another win.
3. The clearing price is:
   - if there is at least one losing bid (a queued request that
     received no slot): the highest losing effective bid;
   - if there are no losers but at least one winner: the lowest
     winning effective bid;
   - if there are no bids at all: `min_price`.
   The price is floored at `min_price` in all cases.
4. Each winner pays `min(clearing_price, own effective bid)` to the
   bank. A winner whose bid was below the highest losing bid — which
   can happen when a high bidder was skipped for affordability, or
   under the no-losers rule — therefore pays its own bid, never more.

Uniform pricing is the point: winners do not pay what they bid, they
pay what the marginal loser bid. That blunts (but does not remove;
Section 10.3) the incentive to shade bids, and it makes the clearing
price a readable market signal — "a slot this tick cost X credits."

### 5.5 Worked example

Capacity 2, patience rate 1, no debt. Queued: A (urgency 5),
B (urgency 3), C (urgency 1), all affordable. Bids sort A, B, C.
A and B win slots; C is the highest (only) loser, so the clearing
price is 1. A pays 1, B pays 1, C earns 1 patience credit and waits.
Next tick, if C's client raises C's bid to 2 (ageing, Section 9.4)
and a new request D arrives with urgency 1.5, the order is A (if
still queued), C, D: C now wins a slot at price 1.5, paying 1.5 of
the patience it banked. That is the whole idea in miniature: C
waited, was paid for waiting, and spent the payment on priority.

## 6. Interest

At the start of each tick, every account with `balance < 0` is
charged `abs(balance) * interest_rate` credits, paid to the bank.
The default rate is 0.01 — 1% of outstanding debt per tick, which is
steep by design: borrowing is meant for genuine urgency spikes, not
as a permanent overdraft. Interest is charged on the balance as it
stands at tick start, before any of this tick's bids, payments, or
patience.

Interest has three jobs:

- **Price of impatience.** A client that habitually borrows to jump
  the queue pays continuously for the privilege, in the same
  currency waiters earn.
- **Debt discipline.** Unpaid debt grows geometrically; an account
  that stops earning patience will eventually breach its limit on
  interest alone and default (Section 7). There is no stable
  "borrow to the limit and sit there" equilibrium unless patience
  earnings cover the interest.
- **Sink.** Interest returns credits to the bank, offsetting
  patience issuance.

Interest is NOT charged on positive balances: saving patience earns
nothing beyond the credits themselves. A saver strategy is therefore
about timing (spend when urgency spikes), not yield.

## 7. Credit Limits, Default Restructuring, and Freeze

### 7.1 The limit

Spending may take a balance down to `-credit_limit` and no further:
the affordability cap (Section 5.3) makes a deeper balance
unreachable through payments. The only way below the limit is
interest, charged before bids. That transient breach is detected
immediately, in the same tick, by the default check.

### 7.2 Default event

After interest, if `balance < -credit_limit`, the account defaults,
exactly once per tick at most:

1. **Write-down.** The balance is written up to `-credit_limit / 4`.
   The bank absorbs the difference; the amount is recorded in the
   ledger as a writeoff. The debtor is not forgiven to zero — a
   quarter of the (pre-halving) limit of debt remains, so default is
   relief, not a clean slate. The quarter (not half) matters: writing
   down to exactly the new limit would let the next tick's interest
   charge re-trigger default immediately, forever — measured in the
   first benchmark run (739 default events from 4 accounts) and fixed.
2. **Limit cut.** `credit_limit` is halved. Repeated defaults shrink
   the limit geometrically toward zero; a serial defaulter's
   borrowing capacity decays to nothing.
3. **Freeze.** `frozen_until = now + freeze_ticks` (default 50
   ticks). While frozen, affordability is `max(balance, 0)`: the
   account may spend credits it holds — including patience it earns
   during the freeze — but MUST NOT borrow.
4. **Record.** `defaults` increments. The client id appears in the
   tick's `TickResult.defaults`.

After restructuring the account is at `-credit_limit_old / 4` with a
new limit of `credit_limit_old / 2` — half its new limit in debt,
with headroom so interest alone cannot instantly re-trigger default.
While frozen it must still earn patience (by waiting) to spend again.
Default thus converts an over-borrower into a forced waiter, which
is the mechanism working as intended.

### 7.3 What default is not

Default is not expulsion: queued requests stay queued, the account
keeps earning patience, and after the freeze it may borrow again up
to its reduced limit. Default is also not free money in aggregate —
the writeoff is paid by the bank, which is to say by the rest of the
market through the credit supply — but it IS a transfer to the
defaulter, which is why default-and-reenter is a gaming vector
(Section 10.5) rather than a curiosity.

## 8. Accounting and the Conservation Invariant

Every credit movement is a transfer between two accounts, with the
bank as counterparty to all of them:

| Event            | Client balance | Bank balance | Ledger entry     |
|------------------|----------------|--------------|------------------|
| Patience issued  | `+patience_rate` | `-patience_rate` | `patience_issued` |
| Slot payment     | `-payment`     | `+payment`   | `payments`       |
| Interest         | `-interest`    | `+interest`  | `interest`       |
| Default writeoff | `+writeoff`    | `-writeoff`  | `writeoffs`      |

**Conservation invariant:** `total_balance()` — the sum over all
accounts including the bank — is constant across ticks, including
through defaults and writeoffs. Credits are never created or
destroyed inside a tick; patience issuance is the bank going (more)
negative, not minting from nothing. This invariant MUST be tested,
along with:

- payments per client per tick never exceed affordability at bid
  time;
- allocations per tick `<= capacity`, at most one slot per request;
- no balance below `-credit_limit` except transiently via interest
  within a tick, restructured by the default check in that same tick;
- determinism: identical inputs produce identical `TickResult`s.

Conservation is what makes gaming analysis tractable: any strategy
that "creates" credits for one actor takes them from the bank, and
therefore from everyone else's future patience value. If a proposed
feature breaks conservation, it is a monetary-policy change and must
be argued as one.

## 9. Fairness and Starvation Analysis

This section is deliberately precise, because "waiters earn credits,
so nobody starves" is the claim everyone wants to make about
TimeBank, and as specified it is **not true** without qualification.

### 9.1 What patience accrual does guarantee

A waiting request's account balance grows by `patience_rate` per
unserved tick (per waiting request). Affordability therefore grows
without bound as long as the request keeps waiting and the account
does not spend the earnings elsewhere. **If** the request's bid grows
with its balance — for example a bid policy of "bid my whole
affordability" or "bid urgency plus waited ticks times patience
rate" — then its effective bid eventually exceeds any bounded
competing bid, and it wins a slot. Under such an ageing bid policy,
with bounded competing urgency and finite arrival bursts, starvation
is bounded: the wait is at most roughly
`(max competing bid - urgency) / patience_rate` ticks beyond the
point where the queue ahead clears, plus queueing for capacity.

### 9.2 What it does not guarantee: the default bid

The default bid is urgency, a constant. A low-urgency request
bidding a constant 0.5 in a market where every tick brings at least
`capacity` fresh requests bidding 2.0 will lose every tick, forever,
while its account grows rich on patience it never spends. Patience
accrual funds a winning bid; it does not place one. **With default
bids, starvation is possible and, under sustained overload from
higher-urgency arrivals, certain for the lowest-urgency class.**
The credits pile up as compensation, but compensation is not
service, and for a request with a deadline the distinction is
everything.

Three further qualifications, even with ageing bids:

- **Sustained overload.** If arrival demand (slots per tick) exceeds
  capacity indefinitely, some requests wait indefinitely under ANY
  work-conserving discipline; TimeBank chooses who, it cannot repeal
  arithmetic. Ageing bids convert starvation-by-class into
  ever-rising clearing prices and ever-longer waits for everyone.
- **Multi-request clients.** Patience earned by one request can be
  spent by a sibling request of the same client. A client that keeps
  submitting urgent work can starve its own patient request
  indefinitely while looking, account-wise, perfectly solvent.
- **Frozen and exhausted accounts.** A frozen account's effective
  bid is capped at `max(balance, 0)`. It still earns patience while
  waiting, so an ageing bid still eventually wins — but "eventually"
  includes digging out of restructured debt first.

### 9.3 Fairness, measured rather than asserted

The benchmark (`bench/`) reports, per strategy on identical arrival
traces: mean/p50/p95/p99 latency overall and per urgency class, max
wait, Jain's fairness index over per-client mean latency,
utilisation, and completed count. The honest expectation — to be
checked against measured numbers, never assumed — is that TimeBank
improves mean latency weighted by urgency (urgent work goes sooner)
at the cost of worse tail latency for patient work, and that its
Jain index is worse than FIFO's. That is a trade an operator might
want; it is not a free lunch, and the spec does not claim one.

### 9.4 Bid policies that age

Because the core takes `bid` as an input, ageing is a client-side
policy. Reasonable policies, in increasing aggressiveness:

- **Linear ageing:** `bid = urgency + waited_ticks * patience_rate`.
  The request spends exactly the patience it has earned on this
  request. This bounds starvation as in Section 9.1 and has a clean
  interpretation: "I will pay back everything waiting earned me."
- **Balance-fraction:** `bid = urgency + f * max(balance, 0)` for
  some fraction `f`. Rich savers bid more; a client that waited a
  lot in the past can jump once, hard.
- **Deadline pressure:** `bid` rises steeply as a deadline
  approaches, e.g. proportional to `1 / max(1, deadline - now)`.
  This uses the `deadline` field the core carries but ignores.
- **All-in:** `bid = affordability`. Guarantees eventual service
  fastest, and guarantees paying the highest losing bid when it
  finally wins; also drains the account for sibling requests.

A deployment that wants a fairness floor SHOULD ship linear ageing
as the default client policy rather than raw urgency. The core
default remains urgency so that the benchmark measures the market,
not the policy — but nobody should deploy the core default and call
the result starvation-free.

### 9.5 Is there a fairness floor?

No — not in the core mechanism. There is no reserved capacity for
old requests, no maximum-wait guarantee, and no minimum service
share per client. The floor, if wanted, must come from bid policy
(Section 9.4) or from a mechanism change (Section 13: e.g. reserving
one slot per tick for the oldest queued request, at the cost of
auction purity). This document states the absence plainly so that
nobody builds on a guarantee that does not exist.

## 10. Gaming and Security Considerations

TimeBank assumes clients are strategic. The simulation includes a
Sybil gamer archetype precisely so gaming is measured, not hidden.
None of the attacks below is fully solved by the mechanism; each
entry states the attack, why it works, and what mitigations exist
inside or outside the market.

### 10.1 Sybil patience farming

**Attack.** One actor splits into many identities. Each identity
keeps a request queued, earning `patience_rate` per tick per
request, then the actor concentrates the farmed credits' spending
power — or simply enjoys `n` parallel patience incomes — to outbid
honest single-identity clients.

**Why it works.** Patience is issued per request, and identities
are free in the model. The cost of an identity is the only thing
bounding the farm, and the market itself sets that cost at zero.

**Mitigations.** Outside the market: identity cost (accounts tied
to something scarce — a real customer relationship, a deposit, a
rate-limited API key). Inside the market, partial only: issue
patience per client rather than per request (breaks the honest
multi-request case and merely moves the farm to per-identity
requests); cap patience earnings per account per tick; make new
accounts' credit limits small and grow them with history
(Section 10.6). **Identity cost is unsolved by this specification**
(Section 12.2); any real deployment lives or dies on it.

### 10.2 Wash waiting

**Attack.** Submit requests the actor does not actually want served
— or wants served eventually at leisure — purely to harvest
patience credits, then spend the harvest on requests that matter.
The waiting is "wash" because the latency endured costs the actor
nothing it values.

**Why it works.** The market cannot distinguish endured latency
that hurts from endured latency that does not. Patience pays for
queue occupancy, and queue occupancy can be manufactured.

**Mitigations.** Partial: patience only for requests that
eventually complete (retroactive issuance — but then a starving
request never gets funded to win, breaking Section 9.1); diminishing
patience per additional queued request from one client; requiring
requests to bid at least `min_price` to earn patience, so farming
carries auction risk. Each mitigation taxes honest bursty clients
too. The benchmark's gaming scenario measures how much latency the
farmer extracts; it does not claim the extraction is prevented.

### 10.3 Bid shading and urgency inflation

**Attack.** Misstate urgency: inflate it to win sooner, or shade
the bid below true value to pay less.

**Why it is blunted, not solved.** Uniform pricing means a winner
pays the highest losing bid, so inflating your bid mostly changes
whether you win, not what you pay — until your inflated bid becomes
the price-setting losing bid for others, or you win at a price set
by another inflater. Shading risks losing slots you valued above
the clearing price. But urgency is unverifiable, affordability caps
bids only at the credit limit, and a rich or borrowing client can
sustain inflated bids for a long time. The market prices stated
urgency; it cannot audit true urgency. That is inherent to any
auction over self-reported value.

### 10.4 Collusion

**Attack.** A ring of clients agrees to bid low in rotation — each
tick only the designated winner bids seriously, the rest bid near
zero — so the clearing price collapses toward `min_price` and the
ring collectively pays almost nothing, while non-members face a
queue the ring still occupies.

**Why it works.** Uniform price is set by the highest loser; if all
losers cooperate to bid low, the price is low. The mechanism has no
reserve price beyond `min_price` and no way to distinguish
collusive low bids from genuinely patient clients.

**Mitigations.** A meaningful `min_price` (a reserve) bounds the
discount but taxes everyone in quiet ticks. Randomised tie-breaking
or allocation jitter raises coordination cost slightly. Detecting
collusion from bid histories is possible in principle and out of
scope here. Note the ring's members still wait their rotation
turns; collusion steals price, not capacity, unless combined with
Sybil queue-flooding.

### 10.5 Default-and-reenter

**Attack.** Borrow to the limit, spend the borrowed priority on
urgent work, default, accept the write-down (a real transfer from
the bank), wait out or work around the freeze, and repeat — ideally
under a fresh identity with a fresh full credit limit.

**Why it works.** Default forgives part of the debt by design
(Section 7.2), and a new identity resets `defaults`, the halved
limit, and the freeze all at once.

**Mitigations.** Inside the market: the write-down leaves quarter-limit
debt, the limit halves each default, and the freeze forces a
patience-earning period, so same-identity repetition decays
geometrically. Against fresh identities there is no in-market
defence; again, identity cost (Section 10.1) is the load-bearing
assumption. A deployment SHOULD also start new accounts at a small
credit limit that grows with repayment history, so a re-entrant
identity starts with little to steal.

### 10.6 Credit-limit farming

**Attack.** Cultivate many accounts (or one account over time) to
maximise aggregate credit limit — e.g. behave impeccably on small
limits to earn increases, then draw everything at once for a burst
of priority, defaulting on the way out.

**Why it works.** A credit limit is an option to spend future
patience now; any rule that grows limits with good behaviour can be
farmed by patient attackers, and the draw-down is indistinguishable
from a genuine emergency until the defaults land.

**Mitigations.** Cap aggregate exposure per verified identity;
grow limits slowly relative to patience earnings; make limit growth
depend on patience actually earned and repaid, not merely on time
served. The core model has fixed limits (halved on default, never
grown), which is itself a mitigation by omission: there is nothing
to farm because limits never increase. Any future limit-growth
feature (Section 13) MUST be analysed against this attack first.

### 10.7 Queue flooding and denial of service

Submitting unbounded requests floods the queue, dilutes patience
issuance across farm requests, and — under tie-break by arrival —
can bury honest requests behind junk at equal bids. The market
assumes an admission layer (per-client queue caps, submission rate
limits) that this specification does not define. Without one,
TimeBank's fairness properties, such as they are, do not survive
contact with a flooder.

## 11. Comparison with FIFO, Strict Priority, and Auction Bandwidth

### 11.1 FIFO

FIFO serves in arrival order (one slot per request per tick, same
capacity). It is starvation-free under finite bursts, trivially
fair in the Jain sense, immune to bid gaming because there are no
bids, and completely unable to express urgency: a heart-monitor
packet waits behind a software update. TimeBank's entire reason to
exist is to beat FIFO on urgency-weighted latency; if benchmarks on
a given workload show it does not, FIFO is the right choice for
that workload, and it is not close on simplicity.

### 11.2 Strict priority

Strict priority serves the highest urgency class first, FIFO within
class. It expresses urgency but not degree, and not compensation:
the low class starves under sustained high-class load with no
patience income and no recourse — strictly worse starvation than
TimeBank-with-ageing (Section 9.1), comparable to
TimeBank-with-default-bids (Section 9.2). It also invites priority
inflation (everyone declares top class) with no price mechanism to
punish it. TimeBank can be read as strict priority plus prices,
credit, and compensation for waiting; whether the additions earn
their complexity is an empirical question the benchmark answers per
scenario.

### 11.3 Auction bandwidth

Auction-based bandwidth allocation (the closest prior art in
spirit: clients bid for link capacity, often with a currency earned
or endowed over time) shares TimeBank's uniform-price clearing and
its bid-shading and collusion surface. TimeBank differs in three
ways: the currency is earned specifically by enduring the latency
being priced (patience issuance), so the system is self-funding
without an external endowment schedule; borrowing against future
patience is a first-class feature with interest and default, not an
afterthought; and the unit allocated is a discrete service slot per
tick for a queued request, not a divisible bandwidth share, which
makes tie-breaks, per-request caps, and starvation behaviour
different in kind. Where auction-bandwidth designs typically assume
a trusted identity and billing layer, TimeBank states that
assumption as its main unsolved problem (Section 12.2).

## 12. Honest Limits

### 12.1 Simulated credits only

Every credit in this system is a number in a simulation. No real
money, no real network, no real service is allocated, and no result
here is evidence about any production scheduler. The demo is an
in-browser simulation mirroring the Python core rules; the benchmark
is a seeded simulation on synthetic arrival traces. Both are
labelled as such, and the labels are part of the deliverable.

### 12.2 Identity cost is unsolved

Sybil farming (10.1), default-and-reenter (10.5), and credit-limit
farming (10.6) all reduce to: what does a new identity cost, and
what history does it inherit? This specification has no answer.
Until an operator supplies one — scarce accounts, deposits,
reputation that cannot be reset for free — TimeBank's gaming
resistance should be assumed weak against a determined actor, and
the gaming-scenario benchmark numbers should be read as a lower
bound on extraction, not an upper bound.

### 12.3 Parameter sensitivity

Behaviour is sensitive to `patience_rate`, `interest_rate`,
`credit_limit`, `freeze_ticks`, `capacity` relative to demand, and
the urgency distribution, and the interactions are not all benign:

- Patience rate too high relative to urgency spreads: clearing
  prices inflate, savings dominate urgency, and the market drifts
  toward "whoever waited longest overall" — FIFO with extra steps.
- Patience rate too low: waiters never accumulate enough to matter;
  the market drifts toward strict priority by urgency, with
  starvation to match.
- Interest too low: permanent max-borrowing is cheap; defaults
  become routine transfers. Interest too high: credit is unusable
  and genuine urgency spikes cannot borrow.
- Credit limit too generous relative to prices: affordability caps
  never bind and bids are cheap talk. Too tight: nobody can express
  urgency above a low ceiling.

No parameter set in this repository has been validated against a
real workload. The defaults (`patience_rate=1.0`,
`interest_rate=0.01`, `credit_limit=100`, `freeze_ticks=50`) are
chosen so the demo shows all mechanisms — earning, spending,
borrowing, defaulting — within a few dozen ticks. That is a
pedagogical choice, not a tuned one.

### 12.4 Model simplifications

Discrete ticks; one slot per request per tick regardless of size;
no preemption cost; no request abandonment or deadline enforcement;
urgency static unless the client changes `bid`; a single market with
a single capacity pool (no locality, no multi-resource requests);
float arithmetic for credits. Each simplification is a place where
reality would push back.

### 12.5 What would falsify the idea

If, on identical traces, TimeBank does not beat FIFO on
urgency-weighted mean latency, or beats it only by destroying p99
for the patient class beyond what an operator would accept, or the
Sybil gamer extracts most of the benefit — then the honest
conclusion for that workload is that pricing latency this way does
not pay. The benchmark exists to make that conclusion reachable;
this spec does not pre-judge it.

## 13. Future Work

- **Ageing as default client policy** (Section 9.4), with the
  starvation bound stated and tested.
- **Fairness floor mechanism**: e.g. reserve one slot per tick for
  the oldest queued request, or a maximum-wait override, analysed
  for its effect on prices and gaming.
- **Deadline-aware bidding** using the carried `deadline` field,
  and abandonment semantics for expired requests.
- **Identity and limit policy**: small starting limits growing with
  repaid patience, per-identity aggregate exposure caps, admission
  control (queue caps, submission rate limits).
- **Anti-wash-waiting issuance rules**: diminishing patience per
  additional queued request; patience contingent on eventual
  completion, with the starvation interaction analysed.
- **Reserve price policy**: `min_price` as a function of load,
  against collusive price collapse (Section 10.4).
- **Multi-resource and multi-market extensions**: requests needing
  two kinds of slots; markets that trade credits between pools.
  Both break the simple conservation story and need their own
  accounting section before any code.
- **Formal analysis**: equilibrium behaviour under ageing policies,
  price dynamics under overload, and a proof (or refutation) of the
  starvation bound in Section 9.1 under stated arrival assumptions.

## References

- CONTRACT.md in this repository — the binding implementation
  contract for the core model, tick semantics, and invariants.
- `timebank/core.py` — reference implementation (Slice A).
- `bench/benchmark.py` — seeded benchmark vs FIFO and strict
  priority on identical traces (Slice B).
- `web/` — self-contained in-browser simulation mirroring the core
  rules; simulated credits only.

```
End of SPEC.md — an experimental specification in RFC style.
Not an IETF document.
```
