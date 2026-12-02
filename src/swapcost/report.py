"""Measure every swap CoinGecko lists for a wallet, and say why for every one we cannot measure."""
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal, localcontext
from typing import Any

from solders.pubkey import Pubkey

from .chain import Chain, ChainError
from .cost import NoPrice, Parts, split
from .exact import NAMES, Fill, read_fill
from .gecko import Gecko, GeckoError, Leg, Token, price_near
from .swaps import REASONS as SWAP_REASONS
from .swaps import SOL, NotMeasured, Swap, read_swap

# CoinGecko's names for the trading services we can read
SERVICES = {'pumpswap': 'PumpSwap', 'orca': 'Orca', 'pump-fun': 'pump.fun'}
MONEY = {SOL: 'solana', 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v': 'usd-coin',
         'Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB': 'tether',
         '2b1kV6DkPAnxd5ixfnxCpjxmKwqjjaYmCZfHsFu24GXo': 'paypal-usd',
         '2u1tszSeqZ3qBWF3uNGPFc8TzMk2tdiwknnRMWGWjGWH': 'global-dollar'}
DAYS = (1, 7, 30)
DAY = 86_400
MAX_TRANSACTIONS = 200
SETTLE = 600                  # seconds: CoinGecko needs a few minutes to list new trades
FAST = Decimal('0.02')        # CoinGecko's last price this far from the exact price: the price was moving fast
TOO_SMALL = Decimal('0.0001')  # rounding could change the cost by more than 0.01% of the swap
WORKERS = 4

REASONS = {
    **SWAP_REASONS,
    'not_a_swap': 'CoinGecko lists a trade, but this wallet did not pay one token and receive another. The other '
                  'side may be in another wallet, or it may have swapped back.',
    'unreadable': 'CoinGecko listed a trade that we could not read.',
    'not_found': 'Solana could not show this transaction now. Please try again later.',
    'route': 'We could not follow the pools from the token paid to the token received.',
    'both_ways': 'It traded the same tokens both ways in one transaction, so it is not one swap.',
    'unsupported': 'It used a trading service we cannot read yet.',
    'record': 'The pool\'s trade record could not be used.',
    'coingecko_differs': 'CoinGecko and the pool\'s trade record show different amounts.',
    'split': 'The amounts did not fit together.',
    'too_small': 'This swap is too small to measure accurately.',
}


class ReportError(Exception):
    """The message is safe to show to people."""


class Stopped(Exception):
    """The visitor left, so the work stopped."""


@dataclass(frozen=True)
class Measured:
    swap: Swap
    legs: tuple[Leg, ...]
    fills: tuple[Fill, ...]
    parts: Parts


@dataclass(frozen=True)
class Skipped:
    tx: str
    time: int | None
    reason: str
    detail: str = ''


def route(legs: Iterable[Leg], paid: str, received: str) -> list[Leg]:
    """Put the pools in order, from the token paid to the token received. Every pool must be used exactly once."""
    left, order, token = list(legs), [], paid
    while left:
        following = [leg for leg in left if leg.paid == token]
        if len(following) != 1:
            raise NoPrice('The pools do not form one path.')
        order.append(following[0])
        left.remove(following[0])
        token = following[0].received
    if not order or token != received or len({leg.pool for leg in order}) != len(order):
        raise NoPrice('The pools do not form one path.')
    return order


def _close(found: Decimal, listed: Decimal) -> bool:
    return abs(found - listed) <= listed * Decimal('1e-9')


def measure(tx: dict[str, Any], wallet: str, legs: list[Leg], fee_settings: dict[str, bool]) -> Measured | Skipped:
    """One transaction. `fee_settings` says which Token-2022 mints may charge a transfer fee."""
    signature, when = legs[0].tx, legs[0].time
    got = read_swap(tx, wallet)
    if isinstance(got, NotMeasured):
        return Skipped(signature, got.time or when, got.reason)
    directions = {(leg.paid, leg.received) for leg in legs}
    if any((received, paid) in directions for paid, received in directions):
        return Skipped(signature, got.time, 'both_ways')
    try:
        order = route(legs, got.paid_mint, got.received_mint)
    except NoPrice:
        return Skipped(signature, got.time, 'route')
    unsupported = sorted({leg.dex for leg in order if leg.dex not in SERVICES})
    if unsupported:
        return Skipped(signature, got.time, 'unsupported', ', '.join(unsupported))
    if any(fee_settings.get(mint, True) for mint in got.mints_2022):
        return Skipped(signature, got.time, 'token_fee')
    fills = []
    for leg in order:
        try:
            fill = read_fill(tx, leg.pool, leg.paid, leg.received)
        except NoPrice as exc:
            return Skipped(signature, got.time, 'record', str(exc))
        if not (_close(fill.listed[0], leg.paid_amount) and _close(fill.listed[1], leg.received_amount)):
            return Skipped(signature, got.time, 'coingecko_differs')
        fills.append(fill)
    try:
        parts = split(got.paid, got.received, fills)
    except NoPrice as exc:
        return Skipped(signature, got.time, 'split', str(exc))
    if sum((fill.rounding for fill in fills), Decimal(0)) > TOO_SMALL:
        return Skipped(signature, got.time, 'too_small')
    return Measured(got, tuple(order), tuple(fills), parts)


def compare(gecko: Gecko, measured: Measured) -> tuple[Decimal, int] | None:
    """How far CoinGecko's last price before the swap was from the exact price, and how old it was.

    Above zero: CoinGecko's price was better for the trader, so the price moved against them just before the swap.
    """
    product, oldest = Decimal(1), 0
    with localcontext() as context:
        context.prec = 60
        for leg, fill in zip(measured.legs, measured.fills, strict=True):
            try:
                found = gecko.last_price(leg.pool, leg.paid, measured.swap.time)
            except GeckoError:
                return None
            if found is None:
                return None
            product *= found[0] / fill.price
            oldest = max(oldest, found[1])
        return product - 1, oldest


def dollar_value(measured: Measured, dollars: dict[str, list[tuple[int, Decimal]]]) -> Decimal | None:
    """What the trader paid, in US dollars at the prices just before the swap. Only SOL and dollar stablecoins are
    used, from CoinGecko's price history, so a token can never set its own dollar value."""
    tokens = [measured.legs[0].paid] + [leg.received for leg in measured.legs]
    amount = measured.swap.paid
    with localcontext() as context:
        context.prec = 60
        for k, token in enumerate(tokens):
            if token in MONEY:
                price = price_near(dollars.get(MONEY[token], []), measured.swap.time)
                return None if price is None else amount * price
            if k < len(measured.fills):
                amount *= measured.fills[k].price
    return None


# ------------------------------------------------------------------------------------- numbers as text
def iso(seconds: int | None) -> str | None:
    return None if seconds is None else datetime.fromtimestamp(seconds, UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def plain(number: Decimal, digits: int = 12) -> str:
    """At most `digits` significant digits, with no exponent."""
    if number == 0:
        return '0'
    with localcontext() as context:
        context.prec = digits
        text = format(+number, 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def together(values: dict[str, Decimal], places: int) -> dict[str, str]:
    """Round amounts so that the rounded parts add up to the rounded total (largest remainder)."""
    unit = Decimal(1).scaleb(-places)
    total = sum(values.values(), Decimal(0)).quantize(unit, ROUND_HALF_UP)
    floors = {k: v.quantize(unit, ROUND_FLOOR) for k, v in values.items()}
    left = int((total - sum(floors.values(), Decimal(0))) / unit)
    for k in sorted(values, key=lambda k: values[k] - floors[k], reverse=True)[:max(left, 0)]:
        floors[k] += unit
    return {**{k: str(v) for k, v in floors.items()}, 'total': str(total)}


def places_for(amount: Decimal) -> int:
    return 2 if abs(amount) >= 1 else 4


# ------------------------------------------------------------------------------------- the report
def check_wallet(wallet: str) -> str:
    try:
        if not isinstance(wallet, str) or str(Pubkey.from_string(wallet.strip())) != wallet.strip():
            raise ValueError
    except ValueError:
        raise ReportError('That is not a valid Solana wallet address.') from None
    return wallet.strip()


def build(gecko: Gecko, chain: Chain, wallet: str, days: int, *, now: float | None = None,
          progress: Callable[[str, int, int], None] = lambda *_: None, workers: int = WORKERS) -> dict[str, Any]:
    wallet = check_wallet(wallet)
    if days not in DAYS:
        raise ReportError('Choose 1, 7 or 30 days.')
    end = int(now if now is not None else time.time()) - SETTLE
    start = end - days * DAY
    progress('trades', 0, 0)
    legs, unreadable = gecko.trades(wallet, start, end, MAX_TRANSACTIONS)
    by_tx: dict[str, list[Leg]] = defaultdict(list)
    for leg in legs:
        by_tx[leg.tx].append(leg)
    if len(set(by_tx) | unreadable) > MAX_TRANSACTIONS:
        raise ReportError(f'This wallet made more than {MAX_TRANSACTIONS} swaps in this period. Choose a shorter one.')
    chain.check_network()
    # A transaction through a service we cannot read can never be measured, so it is not read from Solana at all.
    # Old transactions are slow to read from free servers, so this makes busy reports faster.
    cannot = {tx: sorted({leg.dex for leg in by_tx[tx] if leg.dex not in SERVICES}) for tx in by_tx}
    readable = [tx for tx in by_tx if tx not in unreadable and not cannot[tx]]
    total, done = len(readable), 0
    progress('transactions', 0, total)

    stop = threading.Event()

    def work(signature: str) -> tuple[Measured | Skipped, tuple[Decimal, int] | None]:
        if stop.is_set():  # the visitor left, so nothing more is read
            raise Stopped
        when = by_tx[signature][0].time
        try:
            tx = chain.transaction(signature)
        except ChainError:
            tx = None
        if tx is None:
            return Skipped(signature, when, 'not_found'), None
        got = read_swap(tx, wallet)
        mints = got.mints_2022 if isinstance(got, Swap) else ()
        try:
            settings = chain.may_charge_fee(mints) if mints else {}
        except ChainError:
            settings = {}
        result = measure(tx, wallet, by_tx[signature], settings)
        return result, compare(gecko, result) if isinstance(result, Measured) else None

    results: list[Measured | Skipped] = [Skipped(tx, by_tx[tx][0].time if tx in by_tx else None, 'unreadable')
                                         for tx in sorted(unreadable)]
    results += [Skipped(tx, by_tx[tx][0].time, 'unsupported', ', '.join(cannot[tx]))
                for tx in by_tx if tx not in unreadable and cannot[tx]]
    checks: dict[str, tuple[Decimal, int] | None] = {}
    with ThreadPoolExecutor(workers) as pool:
        try:
            for result, check in pool.map(work, readable):
                results.append(result)
                if isinstance(result, Measured):
                    checks[result.swap.signature] = check
                done += 1
                progress('transactions', done, total)
        except Stopped:
            stop.set()
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    measured = [r for r in results if isinstance(r, Measured)]
    progress('dollars', 0, 0)
    needed = {MONEY[t] for m in measured for t in [m.legs[0].paid, *(leg.received for leg in m.legs)] if t in MONEY}
    dollars = {coin: gecko.dollar_prices(coin, start, end) for coin in sorted(needed | {'solana'})}
    names = gecko.tokens({m.swap.paid_mint for m in measured} | {m.swap.received_mint for m in measured})
    return _assemble(wallet, days, start, end, results, checks, dollars, names)


def _assemble(wallet: str, days: int, start: int, end: int, results: list[Measured | Skipped],
              checks: dict[str, tuple[Decimal, int] | None], dollars: dict[str, list[tuple[int, Decimal]]],
              names: dict[str, Token]) -> dict[str, Any]:
    rows, skipped = [], []
    sums: dict[str, Decimal] = defaultdict(Decimal)
    counts: Counter[str] = Counter()
    for result in sorted(results, key=lambda r: -(r.swap.time if isinstance(r, Measured) else r.time or 0)):
        if isinstance(result, Skipped):
            counts[result.reason] += 1
            skipped.append({'tx': result.tx, 'time': iso(result.time), 'reason': result.reason,
                            'message': REASONS[result.reason], 'detail': result.detail})
            continue
        row = _row(result, checks.get(result.swap.signature), dollars)
        rows.append(row)
        if row['usd'] is None:
            counts['not_valued'] += 1
            continue
        for k, v in row['_exact'].items():
            sums[k] += v
        counts['fast'] += row['check']['fast']
    for row in rows:
        row.pop('_exact')
    summary: dict[str, Any] = {'transactions': len(results), 'measured': len(rows), 'skipped': len(skipped),
                               'not_valued': counts.pop('not_valued', 0), 'fast': counts.pop('fast', 0),
                               'reasons': dict(counts.most_common())}
    if sums['value']:
        summary['usd'] = {'value': str(sums['value'].quantize(Decimal('0.01'), ROUND_HALF_UP)),
                          **together({k: sums[k] for k in ('fees', 'impact', 'other')}, 2)}
        summary['share'] = plain(sums['cost'] / sums['value'] * 100, 4)
        summary['extras_usd'] = {k: str(sums[k].quantize(Decimal('0.01'), ROUND_HALF_UP))
                                 for k in ('network_fee', 'tip', 'deposits', 'sent_apart')}
    mints = {m for row in rows for m in (row['paid']['mint'], row['received']['mint'])}
    return {'wallet': wallet, 'days': days, 'from': iso(start), 'to': iso(end), 'summary': summary,
            'swaps': rows, 'skipped': skipped,
            'tokens': {m: {'symbol': names[m].symbol, 'name': names[m].name} for m in mints if m in names}}


def _row(m: Measured, check: tuple[Decimal, int] | None, dollars: dict[str, list[tuple[int, Decimal]]]) -> dict:
    parts, swap = m.parts, m.swap
    sol = price_near(dollars.get('solana', []), swap.time)
    extras = {'network_fee': swap.network_fee, 'tip': swap.tip, 'deposits': swap.deposits,
              'sent_apart': swap.sent_apart}
    value = dollar_value(m, dollars)
    usd = exact = None
    if value is not None and sol is not None:
        with localcontext() as context:
            context.prec = 60
            per = value / parts.expected
            exact = {'value': value, 'cost': parts.total * per, 'fees': parts.fees * per,
                     'impact': parts.impact * per, 'other': parts.other * per,
                     **{k: v * sol for k, v in extras.items()}}
        places = places_for(exact['cost'])
        usd = {'value': str(value.quantize(Decimal('0.01'), ROUND_HALF_UP)),
               **together({k: exact[k] for k in ('fees', 'impact', 'other')}, places),
               **{k: str(exact[k].quantize(Decimal(1).scaleb(-places_for(exact[k])), ROUND_HALF_UP))
                  for k in extras}}
    gap, age = check if check else (None, None)
    return {
        'tx': swap.signature, 'time': iso(swap.time),
        'paid': {'mint': swap.paid_mint, 'amount': plain(swap.paid)},
        'received': {'mint': swap.received_mint, 'amount': plain(swap.received)},
        'pools': [{'address': leg.pool, 'service': SERVICES[leg.dex], 'paid': leg.paid, 'received': leg.received,
                   'price': plain(fill.price), 'after': plain(fill.after)}
                  for leg, fill in zip(m.legs, m.fills, strict=True)],
        'expected': plain(parts.expected),
        'cost': {k: plain(getattr(parts, k)) for k in ('total', 'fees', 'impact', 'other')},
        'share': {k: plain(parts.share(getattr(parts, k)) * 100, 6) for k in ('total', 'fees', 'impact', 'other')},
        'usd': usd,
        'extras': {k: plain(v) for k, v in extras.items()},
        'check': {'gap': None if gap is None else plain(gap * 100, 4), 'age': age,
                  'fast': gap is not None and abs(gap) > FAST},
        '_exact': exact or {},
    }


__all__ = ['DAYS', 'MAX_TRANSACTIONS', 'NAMES', 'REASONS', 'Measured', 'ReportError', 'Skipped', 'Stopped', 'build',
           'measure', 'route', 'together']
