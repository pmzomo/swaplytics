"""Where did I get better execution? The trader's own measured swaps, compared like for like.

Swaps are grouped by what was traded (the token paid and the token received, so each direction is its own group) and
by size in US dollars, in steps of ten ($1 to $10, $10 to $100, and so on): price impact grows with size, so only
swaps of a similar size are compared. Within a group, each pool (or, for a swap through several pools, each route) is
one place the trader got a price. A group is compared only when at least two places each have at least MIN_SWAPS
swaps; anything less is chance.

For each place: how many swaps, from when to when, and the median share of the swap lost to fees, price impact and
other costs (all exact, from the pools' own records), and the median market movement where it was measured. Market
movement is shown on its own: it comes from other people's trades, not from the pool. CoinGecko's liquidity for a pool
is today's, with the time CoinGecko gave it. It is context, never proof of how deep the pool was at the time of a swap.

Medians, not averages, so one odd swap does not decide a group. The place with the lowest median cost is named, but a
small sample says what happened to these swaps, not what will happen next time.
"""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from statistics import median
from typing import Any

MIN_SWAPS = 3
PARTS = ('fees', 'impact', 'other')


@dataclass(frozen=True)
class Item:
    """One measured swap, as the comparison needs it. Shares are fractions of what the swap should have given."""
    tx: str
    time: int
    paid: str                  # the token paid
    received: str              # the token received
    value: Decimal | None      # in US dollars, if known
    pools: tuple[str, ...]     # in order, from the token paid
    services: tuple[str, ...]
    shares: dict[str, Decimal]  # fees, impact, other and their total
    moved: Decimal | None      # market movement against the trader, if measured


def size_band(value: Decimal) -> int:
    """The power of ten the value falls in: 1 for $10 to $100, 2 for $100 to $1,000. Below $1 is band 0."""
    band = 0
    while value >= 10 ** (band + 1) and band < 9:
        band += 1
    return band


def _percent(share: Decimal) -> str:
    text = format((share * 100).quantize(Decimal('0.0001')), 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def compare(items: list[Item], pools: dict[str, Any], iso) -> dict[str, Any]:
    """`pools` is CoinGecko's view of the pools today, by address; `iso` turns Unix seconds into text."""
    groups: dict[tuple[str, str, int], dict[tuple[str, ...], list[Item]]] = defaultdict(lambda: defaultdict(list))
    unvalued = 0
    for item in items:
        if item.value is None:
            unvalued += 1
            continue
        groups[(item.paid, item.received, size_band(item.value))][item.pools].append(item)
    compared, single, small = [], 0, 0
    for (paid, received, band), places in groups.items():
        enough = {route: found for route, found in places.items() if len(found) >= MIN_SWAPS}
        if len(enough) < 2:
            single += len(places) == 1
            small += len(places) > 1
            continue
        rows = [_place(route, found, pools, iso) for route, found in enough.items()]
        rows.sort(key=lambda r: Decimal(r['median']['total']))
        # as the page shows them, to 0.01%: a difference too small to show names no place
        shown = [Decimal(r['median']['total']).quantize(Decimal('0.01')) for r in rows[:2]]
        tied = shown[0] == shown[1]
        compared.append({'paid': paid, 'received': received, 'band': band,
                         'low': str(10 ** band) if band else '0', 'high': str(10 ** (band + 1)),
                         'swaps': sum(len(found) for found in places.values()),
                         'left_out': sum(len(found) for route, found in places.items() if route not in enough),
                         'places': rows, 'lowest': None if tied else rows[0]['key']})
    compared.sort(key=lambda g: -g['swaps'])
    return {'min_swaps': MIN_SWAPS, 'groups': compared, 'one_place': single, 'too_few': small,
            'unvalued': unvalued, 'measured': len(items)}


def _place(route: tuple[str, ...], found: list[Item], pools: dict[str, Any], iso) -> dict[str, Any]:
    moved = [item.moved for item in found if item.moved is not None]
    first, last = min(item.time for item in found), max(item.time for item in found)
    known = [pools.get(address) for address in route]
    return {
        'key': '/'.join(route), 'pools': list(route), 'services': list(found[0].services),
        'names': [pool.name if pool else None for pool in known],
        'swaps': len(found), 'from': iso(first), 'to': iso(last),
        'median': {part: _percent(median(item.shares[part] for item in found)) for part in (*PARTS, 'total')},
        'moved': {'median': _percent(median(moved)), 'swaps': len(moved)} if moved else None,
        # CoinGecko's liquidity today, only for a single pool, with when CoinGecko gave it
        'liquidity': _liquidity(known[0], iso) if len(route) == 1 else None,
    }


def _liquidity(pool: Any, iso) -> dict[str, Any] | None:
    if pool is None or pool.liquidity is None:
        return None
    return {'usd': str(pool.liquidity.quantize(Decimal(1))), 'at': iso(pool.at) if pool.at else None}


__all__ = ['MIN_SWAPS', 'Item', 'compare', 'size_band']
