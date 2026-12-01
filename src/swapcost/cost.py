"""Compare what someone received with what the market price just before the swap suggested.

These are exact calculations with no network access. Prices come from a separate source, and never from the swap itself.
"""
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

HUNDRED = Decimal(100)


class NoPrice(Exception):
    """There is no price we can trust. The message is safe to show to people."""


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
class Cost:
    expected: Decimal     # how much they would have received at the market price
    shortfall: Decimal    # how much less they received. Below zero means they received more
    percent: Decimal
    usd: Decimal
    margin_percent: Decimal
    margin_usd: Decimal

    @property
    def measurable(self) -> bool:
        """False if the difference is too small to tell apart from the margin of error."""
        return abs(self.percent) > self.margin_percent


def measure(paid: Decimal, received: Decimal, paid_price: Decimal, received_price: Decimal,
            margin_percent: Decimal) -> Cost:
    """Both prices are in US dollars, from just before the swap.

    Trading fees are usually already part of the shortfall, so never add them again. Network fees and tips are not.
    """
    if not all(value.is_finite() and value > 0 for value in (paid, received, paid_price, received_price)):
        raise NoPrice('An amount or price is missing.')
    if not margin_percent.is_finite() or margin_percent < 0:
        raise ValueError('the margin of error cannot be below zero')
    expected = paid * paid_price / received_price
    shortfall = expected - received
    return Cost(expected, shortfall, shortfall / expected * HUNDRED, shortfall * received_price, margin_percent,
                expected * received_price * margin_percent / HUNDRED)


@dataclass(frozen=True)
class Total:
    usd: Decimal
    margin_usd: Decimal
    measured: int
    too_small: int  # part of `measured`. These are still included in the total
    skipped: int

    @property
    def complete(self) -> bool:
        return self.skipped == 0


def total(costs: Sequence[Cost], skipped: int) -> Total:
    """Add up every measured swap, including better prices and differences that are too small to measure one by one.

    Leaving those out would make the total look worse than it was. Margins are added together, because errors can be
    related and may not cancel out.
    """
    if skipped < 0:
        raise ValueError('skipped cannot be below zero')
    return Total(sum((cost.usd for cost in costs), Decimal(0)), sum((cost.margin_usd for cost in costs), Decimal(0)),
                 len(costs), sum(not cost.measurable for cost in costs), skipped)
