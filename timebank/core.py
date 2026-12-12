"""TimeBank core market (simulated credits only; no real money).

Implements the binding tick semantics in CONTRACT.md, in exact order:

1. Interest on negative balances, paid to the bank.
2. Default check / debt restructuring (bank absorbs the writeoff).
3. Bids (explicit bid or urgency, floored at 0, affordability-capped).
4. Uniform-price clearing (greedy, affordability-respecting).
5. Service (one slot per allocated request; completion at ``remaining == 0``).
6. Patience issuance to queued requests that received no slot, paid by bank.

Accounting invariant: every credit movement is a transfer between accounts
(including the bank), so ``total_balance()`` is constant across ticks,
including through defaults/writeoffs.

Affordability / clearing design note
------------------------------------
The clearing price is only known once the winner set is known, and a
winner's payment is ``min(price, own_bid) <= own_bid``.  Greedy allocation
therefore *reserves* each prospective win at its (affordability-capped) bid:
a request is allocated only if the client's cumulative reserved bids plus
this bid stay within the client's affordability for the tick.  Actual
payments can only be <= the reserved amount, so total payments per client
per tick can never exceed affordability.  This is deliberately conservative
(a win that would have fitted at the eventual, lower clearing price may be
skipped); it is deterministic and invariant-safe.

A request skipped for affordability (or for capacity) is a losing queued
request for pricing purposes: the uniform price is the highest losing bid,
floored at ``min_price``; with no losers it is the lowest winning bid,
floored at ``min_price``.  With an empty queue there is no auction and the
reported clearing price is ``min_price``.

Frozen semantics: an account is frozen (cannot borrow; affordability is
``max(balance, 0)``) while ``now < frozen_until``.  A default at tick ``t``
sets ``frozen_until = t + freeze_ticks``, so borrowing is frozen for the
``freeze_ticks`` ticks ``t .. t + freeze_ticks - 1`` inclusive.
"""

from __future__ import annotations

from dataclasses import dataclass, field

__all__ = ["Account", "Request", "TickResult", "Market"]

_EPS = 1e-9


@dataclass
class Account:
    client_id: str
    balance: float = 0.0  # negative = debt
    credit_limit: float = 100.0
    defaults: int = 0
    frozen_until: int = -1  # borrowing frozen while now < frozen_until


@dataclass
class Request:
    req_id: str
    client_id: str
    arrival: int  # tick
    size: int = 1  # service slots needed, >= 1
    urgency: float = 1.0  # value of one tick saved; default bid basis
    deadline: int | None = None
    remaining: int | None = None  # defaults to size (see __post_init__)
    bid: float | None = None  # explicit bid override per slot

    def __post_init__(self) -> None:
        if self.remaining is None:
            self.remaining = self.size


@dataclass
class TickResult:
    tick: int
    allocations: list[str] = field(default_factory=list)  # req_ids, allocation order
    payments: dict[str, float] = field(default_factory=dict)  # req_id -> paid
    clearing_price: float = 0.0
    patience_paid: dict[str, float] = field(default_factory=dict)  # client_id -> earned
    interest_paid: dict[str, float] = field(default_factory=dict)  # client_id -> charged
    defaults: list[str] = field(default_factory=list)  # client_ids defaulted this tick
    completed: list[str] = field(default_factory=list)  # req_ids finished this tick


class Market:
    BANK_ID = "__bank__"

    def __init__(
        self,
        capacity: int,
        patience_rate: float = 1.0,
        interest_rate: float = 0.01,
        freeze_ticks: int = 50,
        min_price: float = 0.0,
    ) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        if patience_rate < 0:
            raise ValueError("patience_rate must be >= 0")
        if interest_rate < 0:
            raise ValueError("interest_rate must be >= 0")
        if freeze_ticks < 0:
            raise ValueError("freeze_ticks must be >= 0")
        if min_price < 0:
            raise ValueError("min_price must be >= 0")
        self.capacity = capacity
        self.patience_rate = float(patience_rate)
        self.interest_rate = float(interest_rate)
        self.freeze_ticks = freeze_ticks
        self.min_price = float(min_price)

        self.accounts: dict[str, Account] = {}
        # Bank: counterparty for patience, payments, interest and writeoffs.
        # Effectively unconstrained; never charged interest, never defaults.
        self.accounts[self.BANK_ID] = Account(
            client_id=self.BANK_ID, balance=0.0, credit_limit=1e15
        )
        self._queue: list[Request] = []
        self._ledger = {
            "patience_issued": 0.0,
            "payments": 0.0,
            "interest": 0.0,
            "writeoffs": 0.0,
        }

    # -- accounts / queue -------------------------------------------------

    @property
    def bank(self) -> Account:
        return self.accounts[self.BANK_ID]

    def add_account(
        self, client_id: str, balance: float = 0.0, credit_limit: float = 100.0
    ) -> Account:
        if client_id in self.accounts:
            raise ValueError("duplicate account: %r" % (client_id,))
        if credit_limit < 0:
            raise ValueError("credit_limit must be >= 0")
        account = Account(
            client_id=client_id,
            balance=float(balance),
            credit_limit=float(credit_limit),
        )
        self.accounts[client_id] = account
        return account

    def submit(self, request: Request) -> None:
        if request.client_id not in self.accounts:
            raise ValueError("unknown client: %r" % (request.client_id,))
        if request.size < 1:
            raise ValueError("request size must be >= 1")
        if request.remaining is None:
            request.remaining = request.size
        if request.remaining < 1:
            raise ValueError("request remaining must be >= 1")
        if any(r.req_id == request.req_id for r in self._queue):
            raise ValueError("duplicate queued req_id: %r" % (request.req_id,))
        self._queue.append(request)

    def queued(self) -> list[Request]:
        """Snapshot of queued requests, in submission order."""
        return list(self._queue)

    def ledger_totals(self) -> dict:
        """Cumulative totals: patience_issued, payments, interest, writeoffs."""
        return dict(self._ledger)

    def total_balance(self) -> float:
        """Sum of balances over all accounts, including the bank."""
        return sum(a.balance for a in self.accounts.values())

    # -- tick -------------------------------------------------------------

    def _affordability(self, account: Account, now: int) -> float:
        if now < account.frozen_until:
            return max(account.balance, 0.0)
        return max(account.balance + account.credit_limit, 0.0)

    def tick(self, now: int) -> TickResult:
        bank = self.bank
        result = TickResult(tick=now, clearing_price=self.min_price)

        # 1. Interest on negative balances, paid to the bank.
        for account in self.accounts.values():
            if account.client_id == self.BANK_ID:
                continue
            if account.balance < 0 and self.interest_rate > 0:
                charge = abs(account.balance) * self.interest_rate
                if charge > 0:
                    account.balance -= charge
                    bank.balance += charge
                    self._ledger["interest"] += charge
                    result.interest_paid[account.client_id] = (
                        result.interest_paid.get(account.client_id, 0.0) + charge
                    )

        # 2. Default check: restructure debt past the credit limit.
        for account in self.accounts.values():
            if account.client_id == self.BANK_ID:
                continue
            if account.balance < -account.credit_limit:
                # Write down to a quarter of the old limit (= half the new
                # limit after halving) so interest alone does not instantly
                # re-trigger default next tick.
                target = -account.credit_limit / 4.0
                writeoff = target - account.balance  # > 0; bank absorbs it
                account.balance = target
                bank.balance -= writeoff
                self._ledger["writeoffs"] += writeoff
                account.credit_limit /= 2.0
                account.frozen_until = now + self.freeze_ticks
                account.defaults += 1
                result.defaults.append(account.client_id)

        if not self._queue:
            return result

        # 3. Bids: explicit bid else urgency, floored at 0, capped per
        #    request by the client's total affordability this tick.
        affordability = {
            cid: self._affordability(account, now)
            for cid, account in self.accounts.items()
        }
        bids: dict[str, float] = {}
        for request in self._queue:
            raw = request.bid if request.bid is not None else request.urgency
            bids[request.req_id] = min(max(float(raw), 0.0),
                                       affordability[request.client_id])

        # 4. Uniform-price clearing. Deterministic order: bid desc,
        #    arrival asc, req_id asc. Greedy allocation reserving each
        #    win at its bid so per-client payments cannot breach
        #    affordability (actual payment <= bid).
        ordered = sorted(
            self._queue,
            key=lambda r: (-bids[r.req_id], r.arrival, r.req_id),
        )
        winners: list[Request] = []
        reserved: dict[str, float] = {}
        for request in ordered:
            if len(winners) >= self.capacity:
                break
            bid = bids[request.req_id]
            already = reserved.get(request.client_id, 0.0)
            if already + bid > affordability[request.client_id] + _EPS:
                continue  # would breach affordability; request loses
            winners.append(request)
            reserved[request.client_id] = already + bid

        winner_ids = {r.req_id for r in winners}
        losing_bids = [bids[r.req_id] for r in ordered
                       if r.req_id not in winner_ids]
        if losing_bids:
            price = max(losing_bids)
        elif winners:
            price = min(bids[r.req_id] for r in winners)
        else:  # pragma: no cover - capacity >= 1 guarantees a winner
            price = 0.0
        price = max(price, self.min_price)
        result.clearing_price = price

        for request in winners:
            payment = min(price, bids[request.req_id])
            account = self.accounts[request.client_id]
            account.balance -= payment
            bank.balance += payment
            self._ledger["payments"] += payment
            result.allocations.append(request.req_id)
            result.payments[request.req_id] = payment

        # 5. Service: one slot per allocated request; complete at 0.
        for request in winners:
            request.remaining -= 1
            if request.remaining <= 0:
                result.completed.append(request.req_id)
        if result.completed:
            completed_ids = set(result.completed)
            self._queue = [r for r in self._queue
                           if r.req_id not in completed_ids]

        # 6. Patience: queued requests that received no slot earn their
        #    client patience_rate, paid by the bank.
        if self.patience_rate > 0:
            for request in self._queue:
                if request.req_id in winner_ids:
                    continue
                account = self.accounts[request.client_id]
                account.balance += self.patience_rate
                bank.balance -= self.patience_rate
                self._ledger["patience_issued"] += self.patience_rate
                result.patience_paid[request.client_id] = (
                    result.patience_paid.get(request.client_id, 0.0)
                    + self.patience_rate
                )

        return result
