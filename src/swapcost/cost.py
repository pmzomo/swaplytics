"""What a swap cost, compared with the pool's own price just before it, split into parts that add up exactly.

    expected = what the trader would have received at the price just before the swap, with no fees and no price change
    cost     = expected - what the trader received
             = trading fees + price impact + other costs

- Trading fees: what the pools' programs charged.
- Price impact: how much the swap's own size moved the price against the trader.
- Other costs: anything else that went missing between the trader and the pools, such as an app's fee.

Every amount comes from Solana. The prices come from the trading program's record of the pool before the swap (see
exact.py). CoinGecko's price is only used for a comparison, never for the cost.
"""
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext
from itertools import pairwise
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .exact import Fill

PRECISION = 60
OTHER_LIMIT = Decimal('0.05')  # more than this is not an app's fee: the money went somewhere we cannot see


class NoPrice(Exception):
    """There is no number we can trust. The message is safe to show to people."""


@dataclass(frozen=True)
class Candle:
    start: int    # Unix time, in seconds, when the candle starts
    length: int   # in seconds
    high: Decimal
    low: Decimal
    close: Decimal

    @property
    def end(self) -> int:
        return self.start + self.length


def candle_before(candles: Iterable[Candle], swap_time: int, oldest: int) -> Candle:
    """The last candle that cannot include the swap.

    Solana block times are whole seconds, so a swap shown at 10:00:05 could share that second with other trades. The
    candle must end at least one full second earlier, at 10:00:04 or before. `oldest` is its greatest age in seconds.
    """
    finished = [candle for candle in candles if candle.end <= swap_time - 1]
    if not finished:
        raise NoPrice('There is no price from before this swap.')
    latest = max(finished, key=lambda candle: candle.end)
    if swap_time - latest.end > oldest:
        raise NoPrice('The last price before this swap is too old.')
    if not (latest.low > 0 and latest.low <= latest.close <= latest.high):
        raise NoPrice('The last price before this swap does not make sense.')
    return latest


@dataclass(frozen=True)
class Parts:
    """All in the token received."""
    expected: Decimal
    fees: Decimal
    impact: Decimal
    other: Decimal

    @property
    def total(self) -> Decimal:
        return self.fees + self.impact + self.other

    def share(self, amount: Decimal) -> Decimal:
        return amount / self.expected


def split(paid: Decimal, received: Decimal, fills: Sequence['Fill']) -> Parts:
    """`fills` are the pools in order, from the token paid to the token received.

    Each amount is turned into the token received at the prices just before the swap, so the parts add up exactly:
    expected - received = fees + impact + other.
    """
    if not fills:
        raise NoPrice('There are no pools to measure.')
    if paid < fills[0].given:
        raise NoPrice('Someone else paid part of this swap.')
    if received > fills[-1].out:
        raise NoPrice('This wallet received more than the pools paid out.')
    for earlier, later in pairwise(fills):
        if later.given > earlier.out:
            raise NoPrice('Money was added between the pools.')
    for fill in fills:
        if not (fill.price > 0 and fill.given >= fill.traded > 0 and fill.gross >= fill.out > 0):
            raise NoPrice('A pool\'s amounts cannot be used.')
    with localcontext() as context:
        context.prec = PRECISION
        later = [Decimal(1)] * (len(fills) + 1)  # later[i]: one token paid into pool i, in the token received
        for i in range(len(fills) - 1, -1, -1):
            later[i] = fills[i].price * later[i + 1]
        expected = paid * later[0]
        fees = impact = Decimal(0)
        other = (paid - fills[0].given) * later[0] + fills[-1].out - received
        for i, fill in enumerate(fills):
            fees += (fill.given - fill.traded) * later[i] + (fill.gross - fill.out) * later[i + 1]
            impact += fill.traded * later[i] - fill.gross * later[i + 1]
            if i + 1 < len(fills):
                other += (fill.out - fills[i + 1].given) * later[i + 1]
        parts = Parts(expected, fees, impact, other)
        if other > expected * OTHER_LIMIT:
            raise NoPrice('More than 5% of this swap went somewhere other than the pools, such as another program or '
                          'account, so we cannot measure it.')
        rounding = sum((fill.rounding for fill in fills), Decimal(0))
        if impact < -rounding * expected:
            raise NoPrice('The pools gave more than their own prices allow.')
        if abs(expected - received - parts.total) > expected * Decimal('1e-40'):  # pragma: no cover - a coding error
            raise AssertionError('the parts do not add up')
        return parts
