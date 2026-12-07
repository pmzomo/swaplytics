"""Market movement: how much the price moved in the seconds before a swap, because of other people's trades.

A swap's cost starts from the pool's exact price just before it. But people decide a few seconds earlier, when their
app shows them a price. If other trades move the price in between, the swap gets a worse (or better) price than they
saw. That is market movement. It is not a fee, so it is never added to the cost.

It is measured with Solana alone:
1. Solana lists the transactions that used the pool before the swap, newest first, in the order they ran.
2. The latest one that traded in the pool must leave it exactly as the swap found it. If it does not, the order or a
   trade could not be read, and there is no answer. A liquidity change keeps the price, so that still counts.
3. The price about 10 seconds earlier (25 slots of about 0.4 seconds) is the price after the last trade before then.
4. Market movement is how much worse the price was just before the swap than at that moment, for this trader.

Trades in the same block, just before the swap, are shown on their own. When they pushed the price against the trader,
the trader's app had shown a better price than they got. Bots sometimes do this on purpose ("front-running"), but other
traders do it by chance, so the report says what happened, never why.

The one assumption: the trader saw the price about 10 seconds before the swap. Most wallet apps refresh it every few
seconds.
"""
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any

from .chain import Chain, ChainError, OutOfTime
from .cost import NoPrice
from .exact import PRECISION, Fill, Trade, price_ratio, trades_in

WINDOW = 25            # slots, about 10 seconds
PAGE = 1000            # transactions listed at a time: the most Solana allows. A busy pool can have 160 in 10 seconds
PAGES = 2
READS = 20             # transactions read for one swap, at most. Many transactions use a pool without trading in it
KEPT = Decimal('1e-9')  # a liquidity change can move the price by rounding, but never by more than this

REASONS = {
    'route': 'Only checked for swaps through a single pool.',
    'busy': 'The pool was too busy to look back far enough.',
    'unread': 'An earlier transaction in the pool could not be read.',
    'order': 'The trade just before this swap did not leave the pool as this swap found it.',
    'new': 'The pool is too new to look back 10 seconds.',
    'not_checked': 'Not checked: we check the largest swaps first, and stop after a time limit.',
}


@dataclass(frozen=True)
class Movement:
    share: Decimal             # how much worse the price was just before the swap than WINDOW earlier; below 0: better
    seconds: int | None        # how many seconds before the swap that earlier price was set
    others: int                # other successful transactions that used the pool in that time, before this swap
    same_block: int            # of those, how many were in the same block as the swap
    pushed: Decimal | None     # how much the same-block trades pushed the price against the trader. None: not read
    pushers: tuple[str, ...]   # who made the trades that pushed it, when their records say
    reference: str             # the transaction that set the earlier price
    # The pool's numbers at the two moments that the limit replay uses (replay.py): WINDOW earlier, and just before the
    # swap's block, before any trades in that block. The second is None when the trades in the block could not be read.
    state: tuple[int, ...] = ()
    block_state: tuple[int, ...] | None = None


@dataclass(frozen=True)
class NoMovement:
    reason: str

    @property
    def message(self) -> str:
        return REASONS[self.reason]


class _Stop(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _worse(fill: Fill, now: tuple[int, ...], then: tuple[int, ...]) -> Decimal:
    """How much worse the price at `now` is than at `then` for this trader, as a share. Below zero: better."""
    with localcontext() as context:
        context.prec = PRECISION
        return 1 - price_ratio(fill.program, fill.forward, now, then)


def measure(chain: Chain, *, signature: str, slot: int, time: int | None, pool: str, fill: Fill,
            wallet: str) -> Movement | NoMovement:
    try:
        return _Look(chain, signature, slot, pool, fill).movement(time, wallet)
    except _Stop as stop:
        return NoMovement(stop.reason)
    except OutOfTime:
        return NoMovement('not_checked')  # the time limit for this part of the report ran out
    except (ChainError, NoPrice):
        return NoMovement('unread')


class _Look:
    """One swap's look back through its pool's history."""

    def __init__(self, chain: Chain, signature: str, slot: int, pool: str, fill: Fill):
        self.chain, self.slot, self.pool, self.fill = chain, slot, pool, fill
        self.reads = 0
        rows: list[dict[str, Any]] = []
        before, self.ended = signature, False
        for page_number in range(PAGES):
            page = chain.history(pool, before, PAGE)
            rows += page
            self.ended = len(page) < PAGE  # the pool's whole history has been listed
            if self.ended or page[-1]['slot'] <= slot - WINDOW:
                break
            if page_number == PAGES - 1:
                raise _Stop('busy')
            before = page[-1]['signature']
        if any(row['slot'] > slot for row in rows):
            raise _Stop('order')
        self.done = [row for row in rows if not row['failed']]  # a failed transaction changes nothing
        self.found: dict[str, list[Trade]] = {}

    def trades(self, row: dict[str, Any], extra: int = 0) -> list[Trade]:
        """The trades one earlier transaction made in the pool. `extra` reads may go over the usual limit."""
        if row['signature'] in self.found:
            return self.found[row['signature']]
        if self.reads >= READS + extra:
            raise _Stop('busy')
        self.reads += 1
        tx = self.chain.transaction(row['signature'])
        if tx is None:
            raise _Stop('unread')
        self.found[row['signature']] = trades_in(tx, self.pool)
        return self.found[row['signature']]

    def movement(self, time: int | None, wallet: str) -> Movement:
        fill, slot, start = self.fill, self.slot, self.slot - WINDOW
        # 1. The latest earlier trade must leave the pool exactly as this swap found it.
        latest = next(((i, found) for i, row in enumerate(self.done) if (found := self.trades(row))), None)
        if latest is None:
            raise _Stop('new' if self.ended else 'busy')
        position, trades = latest
        if trades[-1].after != fill.state_before and abs(_worse(fill, fill.state_before, trades[-1].after)) > KEPT:
            raise _Stop('order')
        # 2. The price at the start of the window: after the last trade before it.
        reference_row = reference = None
        for row in self.done[position:]:
            if row['slot'] <= start and (found := self.trades(row)):
                reference_row, reference = row, found[-1]
                break
        if reference is None or reference_row is None:
            raise _Stop('new' if self.ended and all(row['slot'] > start for row in self.done) else 'busy')
        # 3. With what is left to read: every trade in the same block, before this swap.
        pushed: Decimal | None = Decimal(0)
        pushers: tuple[str, ...] = ()
        same = [row for row in self.done if row['slot'] == slot]
        try:
            in_block = [trade for row in reversed(same) for trade in self.trades(row, extra=4)]
        except _Stop:
            pushed, in_block = None, []
        if in_block:
            pushed = max(_worse(fill, fill.state_before, in_block[0].before), Decimal(0))
            if pushed:
                against = [trade for trade in in_block if _worse(fill, trade.after, trade.before) > 0]
                pushers = tuple(dict.fromkeys(t.trader for t in against if t.trader and t.trader != wallet))
        seconds = time - reference_row['time'] if time is not None and reference_row.get('time') is not None else None
        block_state = None if pushed is None else in_block[0].before if in_block else fill.state_before
        return Movement(_worse(fill, fill.state_before, reference.after), seconds,
                        sum(1 for row in self.done if row['slot'] > start), len(same), pushed, pushers,
                        reference_row['signature'], reference.after, block_state)


__all__ = ['PAGE', 'PAGES', 'READS', 'REASONS', 'WINDOW', 'Movement', 'NoMovement', 'measure']
