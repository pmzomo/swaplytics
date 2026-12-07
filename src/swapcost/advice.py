"""What to do next, worked out from each swap's own numbers. The page turns these into plain sentences.

Each kind of advice has one rule. The limits were set before we looked at any wallet's results, at sizes a trader
would notice:
- size:   the swap's price impact was at least 1% of what it was worth. Trading less at once in that pool costs less.
- pool:   CoinGecko lists another pool for the same two tokens today, with at least 3 times the money and at least
          $10,000. A deeper pool moves less for the same swap.
- limit:  the swap would still have gone through at a price at least 10% worse. A wide limit lets other trades
          push the price against the trader.
- block:  trades in the same block, just before the swap, pushed the price at least 0.1% against it.
- moving: the price moved at least 2% against the trader in the 10 seconds before the swap.
- app:    at least 0.5% of the swap went somewhere other than the pool, such as a trading app's fee.

"Keep under" is the amount, paid into the same pool at the same moment, that would have moved the price by 1%. For a
simple pool and for pump.fun's curve, price impact is t / (R + t) for an amount t, where R is the pool's own amount of
that token, so the swap's own impact gives R exactly. For Orca it is close while the price stays in one range.
"""
from dataclasses import dataclass
from decimal import Decimal, localcontext

from .exact import PRECISION, Fill
from .gecko import Pool
from .movement import Movement

SIZE, DEEPER, LIMIT, BLOCK, MOVING, APP = 'size', 'pool', 'limit', 'block', 'moving', 'app'
BIG_IMPACT = Decimal('0.01')
SOME_IMPACT = Decimal('0.005')   # enough for a deeper pool to be worth mentioning
DEEPER_TIMES = 3
DEEPER_LEAST = Decimal(10_000)
WIDE_LIMIT = Decimal('0.10')
PUSHED = Decimal('0.001')
MOVED = Decimal('0.02')
APP_SHARE = Decimal('0.005')
TARGET = Decimal('0.01')         # the price impact that "keep under" aims for
# The order the summary lists them in when they cost the same: what already cost money first.
ORDER = (SIZE, APP, BLOCK, MOVING, LIMIT, DEEPER)


@dataclass(frozen=True)
class Advice:
    kind: str
    share: Decimal                    # the size of the problem, as a share of the swap
    usd: Decimal | None = None        # what it cost (for a limit: what it put at risk), in US dollars
    keep_under: Decimal | None = None  # size: an amount of the token paid that would have moved the price by 1%
    keep_under_usd: Decimal | None = None
    pool: Pool | None = None          # pool: the deeper pool
    times: Decimal | None = None      # pool: how many times as much money it has as the pool used
    seconds: int | None = None        # moving: over how many seconds
    others: int | None = None         # moving: how many other transactions used the pool then; block: how many traders


def keep_under(fill: Fill, target: Decimal = TARGET) -> Decimal | None:
    """The amount of the token paid, traded into this pool at the same moment, that would have moved its price by
    `target`. None if the swap had no price impact to learn from."""
    with localcontext() as context:
        context.prec = PRECISION
        if fill.traded <= 0 or fill.price <= 0:
            return None
        impact = 1 - fill.gross / (fill.traded * fill.price)
        if impact <= 0:
            return None
        reserve = fill.traded * (1 - impact) / impact
        return reserve * target / (1 - target)


def deeper_pool(used: Pool | None, listed: list[Pool]) -> tuple[Pool, Decimal | None] | None:
    """A pool for the same two tokens with at least DEEPER_TIMES as much money, and its multiple."""
    if used is None or used.liquidity is None:
        return None
    best = None
    for pool in listed:
        if pool.address == used.address or set(pool.tokens) != set(used.tokens) or pool.liquidity is None:
            continue
        if pool.liquidity >= DEEPER_LEAST and pool.liquidity >= used.liquidity * DEEPER_TIMES \
                and (best is None or pool.liquidity > best.liquidity):
            best = pool
    if best is None or best.liquidity is None:
        return None
    return best, best.liquidity / used.liquidity if used.liquidity > 0 else None


def for_swap(*, fill: Fill | None, expected: Decimal, impact: Decimal, other: Decimal, value: Decimal | None,
             paid: Decimal, movement: Movement | None, deeper: tuple[Pool, Decimal | None] | None,
             room: Decimal | None = None) -> list[Advice]:
    """`fill` is the pool's part of a single pool swap (None for a route). `room` is the room that Jupiter's limit
    left a routed swap, when the wallet called Jupiter itself. `expected`, `impact` and `other` are in
    the token received. `value` is what the trader paid, in US dollars, if known; `paid` is how much they paid."""
    found: list[Advice] = []
    with localcontext() as context:
        context.prec = PRECISION

        def usd(share: Decimal) -> Decimal | None:
            return None if value is None else value * share

        impact_share, other_share = impact / expected, other / expected
        if fill is not None and impact_share >= BIG_IMPACT:
            amount = keep_under(fill)
            found.append(Advice(SIZE, impact_share, usd(impact_share), amount,
                                None if amount is None or value is None or paid <= 0 else amount * value / paid))
        if fill is not None and deeper and impact_share >= SOME_IMPACT:
            pool, times = deeper
            found.append(Advice(DEEPER, impact_share, usd(impact_share), pool=pool, times=times))
        if fill is not None and fill.room is not None:
            room = fill.room
        if room is not None and room >= WIDE_LIMIT:
            found.append(Advice(LIMIT, room, usd(min(room, Decimal(1)))))
        if movement is not None and movement.pushed is not None and movement.pushed >= PUSHED:
            found.append(Advice(BLOCK, movement.pushed, usd(movement.pushed),
                                others=len(movement.pushers)))
        if movement is not None and movement.share >= MOVED:
            found.append(Advice(MOVING, movement.share, usd(min(movement.share, Decimal(1))),
                                seconds=movement.seconds, others=movement.others))
        if other_share >= APP_SHARE:
            found.append(Advice(APP, other_share, usd(other_share)))
    return found


def summary(items: list[tuple[str, Advice]], most: int = 3) -> list[dict]:
    """The few kinds of advice worth most across a report: [{'kind', 'count', 'usd', 'share', 'tx'}].

    `items` are (transaction, advice). Costs already paid come first, by dollars; risks and suggestions follow."""
    kinds: dict[str, dict] = {}
    for tx, advice in items:
        group = kinds.setdefault(advice.kind, {'kind': advice.kind, 'count': 0, 'usd': Decimal(0), 'share': Decimal(0),
                                               'tx': tx, 'priced': False})
        group['count'] += 1
        if advice.usd is not None:
            group['usd'] += advice.usd
            group['priced'] = True
        if advice.share > group['share']:
            group['share'], group['tx'] = advice.share, tx
    ranked = sorted(kinds.values(), key=lambda g: (g['kind'] in (LIMIT, DEEPER), -g['usd'], ORDER.index(g['kind'])))
    return ranked[:most]


__all__ = ['APP', 'BLOCK', 'DEEPER', 'LIMIT', 'MOVING', 'ORDER', 'SIZE', 'Advice', 'deeper_pool', 'for_swap',
           'keep_under', 'summary']
