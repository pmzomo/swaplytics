"""Measure every swap CoinGecko lists for a wallet, and say why for every one we cannot measure."""
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, localcontext
from typing import Any

from solders.pubkey import Pubkey

from . import advice as next_steps
from . import execution
from .chain import Chain, ChainError, OutOfTime
from .cost import NoPrice, Parts, split
from .exact import NAMES, Fill, read_fill
from .gecko import Gecko, GeckoError, Leg, Pool, Token, dex_name, price_near
from .jupiter import Route, read_route
from .movement import REASONS as MOVE_REASONS
from .movement import Movement, NoMovement
from .movement import measure as measure_movement
from .replay import SETTINGS, NoReplay, Replay, RouteReplay, replay_swap, round_setting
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
MAX_DAYS = 30                 # CoinGecko refuses to list a wallet's trades for a longer period
MAX_TRANSACTIONS = 200
SETTLE = 600                  # seconds: CoinGecko needs a few minutes to list new trades
FAST = Decimal('0.02')        # CoinGecko's last price this far from the exact price: the price was moving fast
TOO_SMALL = Decimal('0.0001')  # rounding could change the cost by more than 0.01% of the swap
WORKERS = 4
MOVE_LIMIT = 10    # swaps checked for market movement: the largest first
MOVE_SECONDS = 60  # and for at most this long, because old transactions are slow to read from free servers
TOKEN_LIMIT = 8    # tokens whose other pools are looked up on CoinGecko
ROUTE_LIMIT = 40   # swaps through services we cannot read, read only to replay their Jupiter route: the newest first
ROUTE_SECONDS = 45  # and for at most this long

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
    route: Route | str | None = None  # the Jupiter route the wallet called, or why it cannot be replayed


@dataclass(frozen=True)
class Skipped:
    tx: str
    time: int | None
    reason: str
    detail: str = ''
    route: Route | str | None = None  # its Jupiter route, if it went through one: its limit can still be replayed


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
    return Measured(got, tuple(order), tuple(fills), parts, _route_for(tx, wallet, got))


def _route_for(tx: dict[str, Any], wallet: str, swap: Swap) -> Route | str | None:
    """The Jupiter route that made this swap, if the wallet called Jupiter: it must trade the same two tokens."""
    found = read_route(tx, wallet)
    if isinstance(found, Route) and (found.legs[0].paid != swap.paid_mint or found.received != swap.received_mint):
        return 'jupiter_other_tokens'
    return found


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


@dataclass(frozen=True)
class Dates:
    """Whole days in UTC, both included, such as 2026-12-08 to 2026-12-14."""
    first: str
    last: str


Period = int | Dates   # the last 1, 7 or 30 days, or chosen dates


def times(period: Period, now: float) -> tuple[int, int]:
    """The start and end of a report as Unix times. The end is never in the last 10 minutes, which CoinGecko may not
    have listed yet. Raises ReportError when the period cannot be used."""
    newest = int(now) - SETTLE
    if not isinstance(period, Dates):
        if period not in DAYS:
            raise ReportError('Choose 1, 7 or 30 days.')
        return newest - period * DAY, newest
    try:
        first, last = date.fromisoformat(period.first), date.fromisoformat(period.last)
    except ValueError:
        raise ReportError('Choose a start date and an end date.') from None
    if (first.isoformat(), last.isoformat()) != (period.first, period.last) or first.year < 2020:
        raise ReportError('Choose a start date and an end date.')
    if last < first:
        raise ReportError('The end date is before the start date.')
    if last > datetime.fromtimestamp(now, UTC).date():
        raise ReportError('The end date is in the future. Dates are in UTC.')
    if (last - first).days >= MAX_DAYS:
        raise ReportError(f'Choose up to {MAX_DAYS} days.')
    midnight = datetime.min.time()
    start = int(datetime.combine(first, midnight, UTC).timestamp())
    end = min(int(datetime.combine(last + timedelta(days=1), midnight, UTC).timestamp()), newest)
    if end <= start:
        raise ReportError('This day has only just started. Please try again in a few minutes.')
    return start, end


def build(gecko: Gecko, chain: Chain, wallet: str, period: Period, *, now: float | None = None,
          progress: Callable[[str, int, int], None] = lambda *_: None, workers: int = WORKERS,
          clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    wallet = check_wallet(wallet)
    start, end = times(period, now if now is not None else time.time())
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
        if isinstance(result, Skipped):  # its cost cannot be measured, but a Jupiter route's limit can be replayed
            result = replace(result, route=read_route(tx, wallet))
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
    movements = _movements(chain, wallet, measured, dollars, progress, clock)
    routes = _unmeasured_routes(chain, wallet, results, progress, clock)
    results = [replace(r, route=routes[r.tx]) if isinstance(r, Skipped) and r.tx in routes else r for r in results]
    progress('pools', 0, 0)
    pools, listed = _pools(gecko, measured)
    return _assemble(wallet, period, start, end, results, checks, dollars, names, movements, pools, listed)


def _movements(chain: Chain, wallet: str, measured: list[Measured], dollars: dict[str, list[tuple[int, Decimal]]],
               progress: Callable[[str, int, int], None],
               clock: Callable[[], float]) -> dict[str, Movement | NoMovement]:
    """Market movement for the largest single pool swaps, until the time limit."""
    single = [m for m in measured if len(m.fills) == 1]
    chosen = sorted(single, key=lambda m: (-(dollar_value(m, dollars) or 0), -m.swap.time))[:MOVE_LIMIT]
    found: dict[str, Movement | NoMovement] = {}
    progress('movement', 0, len(chosen))
    deadline = clock() + MOVE_SECONDS
    with _within(chain, MOVE_SECONDS):  # Solana calls stop at the limit too, not just between swaps
        for count, m in enumerate(chosen, 1):
            if clock() > deadline:
                break
            found[m.swap.signature] = measure_movement(chain, signature=m.swap.signature, slot=m.swap.slot,
                                                       time=m.swap.time, pool=m.legs[0].pool, fill=m.fills[0],
                                                       wallet=wallet)
            progress('movement', count, len(chosen))
    return found


def _within(chain: Chain, seconds: float) -> AbstractContextManager[None]:
    """The chain's own time limit, for chains that have one (the test fakes do not)."""
    within = getattr(chain, 'within', None)
    return within(seconds) if within else nullcontext()


def _unmeasured_routes(chain: Chain, wallet: str, results: list[Measured | Skipped],
                       progress: Callable[[str, int, int], None],
                       clock: Callable[[], float]) -> dict[str, Route | str | None]:
    """Swaps through a service we cannot read are never read for their cost. If one went through Jupiter, Jupiter's own
    quote and check still replay its limit exactly, so the newest are read for that alone, until the time limit."""
    chosen = sorted((r for r in results if isinstance(r, Skipped) and r.reason == 'unsupported'),
                    key=lambda r: -(r.time or 0))[:ROUTE_LIMIT]
    found: dict[str, Route | str | None] = {}
    if not chosen:
        return found
    progress('routes', 0, len(chosen))
    deadline = clock() + ROUTE_SECONDS
    with _within(chain, ROUTE_SECONDS):  # Solana calls stop at the limit too, not just between transactions
        for count, skipped in enumerate(chosen, 1):
            if clock() > deadline:
                break
            try:
                tx = chain.transaction(skipped.tx)
            except OutOfTime:
                break
            except ChainError:
                tx = None
            if tx is not None:
                found[skipped.tx] = read_route(tx, wallet)
            progress('routes', count, len(chosen))
    return found


def _pools(gecko: Gecko, measured: list[Measured]) -> tuple[dict[str, Pool], dict[str, list[Pool]]]:
    """CoinGecko's view of the pools used, and of other pools for tokens whose swaps moved the price. This only
    adds advice, so if CoinGecko cannot answer, the report goes on without it."""
    try:
        used = gecko.pools({leg.pool for m in measured for leg in m.legs})
    except GeckoError:
        return {}, {}
    moved = [m for m in measured if len(m.fills) == 1 and m.parts.impact >= m.parts.expected * next_steps.SOME_IMPACT]
    tokens = [token for m in moved for token in (m.legs[0].paid, m.legs[0].received) if token not in MONEY]
    listed: dict[str, list[Pool]] = {}
    for token in list(dict.fromkeys(tokens))[:TOKEN_LIMIT]:
        try:
            listed[token] = gecko.token_pools(token)
        except GeckoError:
            break
    return used, listed


def _assemble(wallet: str, period: Period, start: int, end: int, results: list[Measured | Skipped],
              checks: dict[str, tuple[Decimal, int] | None], dollars: dict[str, list[tuple[int, Decimal]]],
              names: dict[str, Token], movements: dict[str, Movement | NoMovement] | None = None,
              pools: dict[str, Pool] | None = None, listed: dict[str, list[Pool]] | None = None) -> dict[str, Any]:
    movements, pools, listed = movements or {}, pools or {}, listed or {}
    rows, skipped = [], []
    sums: dict[str, Decimal] = defaultdict(Decimal)
    counts: Counter[str] = Counter()
    all_advice: list[tuple[str, next_steps.Advice]] = []
    moved = {'checked': 0, 'against': Decimal(0), 'favour': Decimal(0), 'big': 0, 'pushed': 0, 'pushed_usd': Decimal(0),
             'priced': 0}
    replays: dict[str, Any] = {'replayed': 0, 'identified': 0, 'jupiter': 0, 'unmeasured': 0, 'not': Counter(),
                               'settings': {setting: Counter() for setting in SETTINGS}}
    items: list[execution.Item] = []
    for result in sorted(results, key=lambda r: -(r.swap.time if isinstance(r, Measured) else r.time or 0)):
        if isinstance(result, Skipped):
            counts[result.reason] += 1
            skipped.append({'tx': result.tx, 'time': iso(result.time), 'reason': result.reason,
                            'message': REASONS[result.reason], 'detail': result.detail})
            if isinstance(result.route, Route):  # not measured, but its Jupiter limit is replayed exactly
                _add_replay(skipped[-1], RouteReplay(result.route), replays)
                replays['unmeasured'] += 1
            continue
        row = _row(result, checks.get(result.swap.signature), dollars)
        movement = movements.get(result.swap.signature)
        _add_movement(row, result, movement, moved)
        _add_replay(row, replay_swap(result.fills[0] if len(result.fills) == 1 else None, movement, result.route),
                    replays)
        found = _advise(row, result, movement, pools, listed)
        all_advice += [(result.swap.signature, item) for item in found]
        rows.append(row)
        parts = result.parts
        items.append(execution.Item(
            result.swap.signature, result.swap.time, result.swap.paid_mint, result.swap.received_mint, row['_value'],
            tuple(leg.pool for leg in result.legs), tuple(SERVICES[leg.dex] for leg in result.legs),
            {k: parts.share(getattr(parts, k)) for k in ('fees', 'impact', 'other', 'total')},
            movement.share if isinstance(movement, Movement) else None))
        if row['usd'] is None:
            counts['not_valued'] += 1
            continue
        for k, v in row['_exact'].items():
            sums[k] += v
        counts['fast'] += row['check']['fast']
    for row in rows:
        row.pop('_exact')
        row.pop('_value')
    summary: dict[str, Any] = {'transactions': len(results), 'measured': len(rows), 'skipped': len(skipped),
                               'not_valued': counts.pop('not_valued', 0), 'fast': counts.pop('fast', 0),
                               'reasons': dict(counts.most_common())}
    summary['movement'] = {'checked': moved['checked'], 'big': moved['big'], 'pushed': moved['pushed'],
                           'against': _usd(moved['against']) if moved['priced'] else None,
                           'favour': _usd(moved['favour']) if moved['priced'] else None,
                           'pushed_usd': _usd(moved['pushed_usd']) if moved['priced'] else None}
    summary['replay'] = {'replayed': replays['replayed'], 'identified': replays['identified'],
                         'jupiter': replays['jupiter'], 'unmeasured': replays['unmeasured'],
                         'settings': [{'limit': plain(setting * 100), **{k: counts[k] for k in RESULTS}}
                                      for setting, counts in replays['settings'].items()],
                         'not': dict(replays['not'].most_common())}
    summary['execution'] = execution.compare(items, pools, iso)
    summary['advice'] = [{**group, 'usd': _usd(group['usd']) if group['priced'] else None,
                          'share': plain(group['share'] * 100, 4)}
                         for group in next_steps.summary(all_advice)]
    for group in summary['advice']:
        group.pop('priced')
    if sums['value']:
        summary['usd'] = {'value': str(sums['value'].quantize(Decimal('0.01'), ROUND_HALF_UP)),
                          **together({k: sums[k] for k in ('fees', 'impact', 'other')}, 2)}
        summary['share'] = plain(sums['cost'] / sums['value'] * 100, 4)
        summary['extras_usd'] = {k: str(sums[k].quantize(Decimal('0.01'), ROUND_HALF_UP))
                                 for k in ('network_fee', 'tip', 'deposits', 'sent_apart')}
    mints = {m for row in rows for m in (row['paid']['mint'], row['received']['mint'])}
    chosen = {'first': period.first, 'last': period.last} if isinstance(period, Dates) else None
    return {'wallet': wallet, 'days': None if chosen else period, 'dates': chosen, 'from': iso(start), 'to': iso(end),
            'summary': summary,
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
        'limit': _limit(m),
        '_exact': exact or {},
        '_value': value if usd is not None else None,
    }


def _limit(m: Measured) -> dict[str, Any] | None:
    """How much worse the swap could have gone and still gone through, when we can see the limit that was checked:
    the pool's, for a direct call, or Jupiter's, for the whole route."""
    if isinstance(m.route, Route):
        room = _jupiter_room(m.route)
        return {'room': plain(room * 100, 4), 'setting': plain(Decimal(m.route.slippage_bps) / 100), 'by': 'jupiter'}
    if len(m.fills) != 1 or m.fills[0].room is None:
        return None
    return {'room': plain(m.fills[0].room * 100, 4)}


def _jupiter_room(route: Route) -> Decimal:
    with localcontext() as context:
        context.prec = 60
        return 1 - Decimal(route.quoted * (10_000 - route.slippage_bps) // 10_000) / route.delivered


def _usd(amount: Decimal) -> str:
    return str(amount.quantize(Decimal(1).scaleb(-places_for(amount)), ROUND_HALF_UP))


def _share_usd(value: Decimal | None, share: Decimal) -> str | None:
    """A share of what the trader paid, in dollars. A price that moved by `share` gave them that much less (or more)
    for their money. Never more than what they paid, even when a new token's price jumps several times over."""
    if value is None:
        return None
    return _usd(value * min(share, Decimal(1)))


def _add_movement(row: dict[str, Any], m: Measured, movement: Movement | NoMovement | None,
                  moved: dict[str, Any]) -> None:
    if isinstance(movement, Movement):
        value = row['_value']
        row['movement'] = {
            'share': plain(movement.share * 100, 4), 'usd': _share_usd(value, movement.share),
            'seconds': movement.seconds, 'others': movement.others, 'same_block': movement.same_block,
            'pushed': None if movement.pushed is None else plain(movement.pushed * 100, 4),
            'pushed_usd': None if not movement.pushed else _share_usd(value, movement.pushed),
            'traders': len(movement.pushers), 'pushers': list(movement.pushers[:5]), 'reference': movement.reference}
        moved['checked'] += 1
        moved['big'] += movement.share >= next_steps.MOVED
        moved['pushed'] += bool(movement.pushed and movement.pushed >= next_steps.PUSHED)
        if value is not None:
            moved['priced'] += 1
            amount = Decimal(row['movement']['usd'] or 0)
            moved['against' if amount > 0 else 'favour'] += abs(amount)
            if row['movement']['pushed_usd']:
                moved['pushed_usd'] += Decimal(row['movement']['pushed_usd'])
        return
    reason = movement.reason if isinstance(movement, NoMovement) else 'route' if len(m.fills) != 1 else 'not_checked'
    row['movement'] = {'reason': reason, 'message': MOVE_REASONS[reason]}


RESULTS = ('through', 'refused', 'depends', 'unknown')


def needed_text(needed: Decimal) -> str:
    """The smallest limit that lets a swap through, in percent, rounded up so that it always agrees with the
    results: a swap that needed 1.0001% shows 1.01%, and a 1% limit refused it."""
    if needed <= 0:
        return '0'
    return plain((needed * 100).quantize(Decimal('0.01'), ROUND_CEILING))


def _add_replay(row: dict[str, Any], found: Replay | RouteReplay | NoReplay, replays: dict[str, Any]) -> None:
    if isinstance(found, NoReplay):
        row['replay'] = {'reason': found.reason, 'message': found.message}
        replays['not'][found.reason] += 1
        return
    if isinstance(found, RouteReplay):
        route = found.route
        row['replay'] = {'used': 'jupiter', 'known': True, 'seconds': None, 'moments': [],
                         'route': {'instruction': route.name, 'limit': plain(Decimal(route.slippage_bps) / 100),
                                   'needed': needed_text(route.needed),
                                   # Jupiter may keep part of anything above its quote, so then we only say
                                   # that the route delivered at least the quote
                                   'better': (plain(-route.needed * 100, 4) if route.needed < 0
                                              and not route.positive_bps else None),
                                   'above': route.needed < 0 and bool(route.positive_bps),
                                   'trades': len(route.legs), 'split': route.split,
                                   'fee': plain(Decimal(route.fee_bps) / 100) if route.fee_charged else None},
                         'results': [{'limit': plain(s * 100), 'result': found.result(s), 'seen': found.seen(s)}
                                     for s in SETTINGS]}
        replays['replayed'] += 1
        replays['identified'] += 1
        replays['jupiter'] += 1
        for setting in SETTINGS:
            replays['settings'][setting][found.result(setting)] += 1
        return
    moments = []
    for moment in found.moments:
        setting = round_setting(moment.setting)
        moments.append({'name': moment.name, 'needed': needed_text(moment.needed),
                        'better': plain(-moment.needed * 100, 4) if moment.needed < 0 else None,
                        'setting': None if setting is None else plain(setting * 100)})
    row['replay'] = {'used': found.used, 'seconds': found.seconds, 'moments': moments,
                     'known': found.known,
                     'results': [{'limit': plain(s * 100), 'result': found.result(s), 'seen': found.seen(s)}
                                 for s in SETTINGS]}
    replays['replayed'] += 1
    replays['identified'] += found.used is not None
    for setting in SETTINGS:
        replays['settings'][setting][found.result(setting)] += 1


def _advise(row: dict[str, Any], m: Measured, movement: Movement | NoMovement | None, pools: dict[str, Pool],
            listed: dict[str, list[Pool]]) -> list[next_steps.Advice]:
    single = len(m.fills) == 1
    used = pools.get(m.legs[0].pool) if single else None
    deeper = None
    if single:
        for token in (m.legs[0].paid, m.legs[0].received):
            deeper = deeper or next_steps.deeper_pool(used, listed.get(token, []))
    found = next_steps.for_swap(fill=m.fills[0] if single else None, expected=m.parts.expected,
                                impact=m.parts.impact, other=m.parts.other, value=row['_value'], paid=m.swap.paid,
                                movement=movement if isinstance(movement, Movement) else None, deeper=deeper,
                                room=_jupiter_room(m.route) if isinstance(m.route, Route) else None)
    for pool in row['pools']:
        info = pools.get(pool['address'])
        pool['liquidity'] = None if info is None or info.liquidity is None else _usd(info.liquidity)
    row['advice'] = [_advice_row(item) for item in found]
    return found


def _advice_row(item: next_steps.Advice) -> dict[str, Any]:
    out: dict[str, Any] = {'kind': item.kind, 'share': plain(item.share * 100, 4),
                           'usd': None if item.usd is None else _usd(item.usd)}
    if item.keep_under is not None:
        out['keep_under'] = plain(item.keep_under, 6)
        out['keep_under_usd'] = None if item.keep_under_usd is None else _usd(item.keep_under_usd)
    if item.pool is not None:
        out['pool'] = {'address': item.pool.address, 'dex': dex_name(item.pool.dex), 'name': item.pool.name,
                       'liquidity': None if item.pool.liquidity is None else _usd(item.pool.liquidity)}
        out['times'] = None if item.times is None else plain(item.times, 3)
    if item.seconds is not None:
        out['seconds'] = item.seconds
    if item.others is not None:
        out['others'] = item.others
    return out


__all__ = ['DAYS', 'MAX_TRANSACTIONS', 'NAMES', 'REASONS', 'Measured', 'ReportError', 'Skipped', 'Stopped', 'build',
           'measure', 'route', 'together']
