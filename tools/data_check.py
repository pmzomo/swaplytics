"""Check that CoinGecko's Solana data is good enough, before we build anything that relies on it.

    python tools/data_check.py --quick    answers the main question in under a minute
    python tools/data_check.py            runs every check, which takes several minutes

The key is read from .env. The key, wallet addresses and transaction ids are never printed or saved.
The choices below (pools, sample sizes and limits) were fixed before anyone saw a result.
"""
import json
import statistics
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import requests
from chainkit.rpc import RpcError, SolanaRpc

from swapcost.cost import Candle, NoPrice, candle_before
from swapcost.swaps import SOL, Swap, read_swap

PROJECT = Path(__file__).parent.parent
ROOT = 'https://pro-api.coingecko.com/api/v3'
SOLANA = '/onchain/networks/solana'
POOL_PAGES = (1, 3, 6, 10)     # from busy pools to quieter ones
POOLS_PER_PAGE = 5
TRADES_PER_POOL = 5            # 4 pages x 5 pools x 5 trades = 100
MAX_AGE = 60                   # seconds
ENOUGH = 80                    # percent of the sample
WALLETS = 5
QUIET = 60                     # a wallet with more transactions than this in one day is not used
DAY = 86_400
KINDS = (('second', 1), ('second', 15), ('minute', 1))
AGES = (1, 7, 30, 60)         # days ago
OLD_SWAPS = 40                # for each age, with at most one from each wallet


def load_key(path: Path) -> str:
    if path.exists():
        for line in path.read_text(encoding='utf-8').splitlines():
            name, _, value = line.partition('=')
            if name.strip() == 'COINGECKO_API_KEY' and value.strip():
                return value.strip()
    raise SystemExit('No key is saved yet. Copy the key, then run save_coingecko_key.py.')


def timestamp(text: str) -> int:
    return int(datetime.fromisoformat(text.replace('Z', '+00:00')).timestamp())


class Api:
    def __init__(self, key: str, session: Any = None, sleep: Any = time.sleep):
        self.headers = {'x-cg-pro-api-key': key}
        self.session, self.sleep, self.calls = session or requests.Session(), sleep, 0

    def get(self, path: str, **params: Any) -> tuple[int, Any]:
        """(status, body). The status is 0 if CoinGecko could not be reached."""
        status, body = 0, None
        for attempt in range(4):
            self.sleep(0.25)
            self.calls += 1
            try:
                response = self.session.get(ROOT + path, params=params, headers=self.headers, timeout=25)
            except requests.RequestException:  # its message could include private details, so it is never shown
                status, body = 0, None
            else:
                status = response.status_code
                try:
                    body = response.json()
                except ValueError:
                    body = None
                if status != 429 and status < 500:
                    break
            self.sleep(2 ** attempt * 2)
        return status, body

    def rows(self, path: str, **params: Any) -> tuple[int, list[dict[str, Any]]]:
        status, body = self.get(path, **params)
        data = body.get('data') if isinstance(body, dict) else None
        return status, data if status == 200 and isinstance(data, list) else []


def key_works(api: Api) -> dict[str, Any]:
    status, body = api.get('/key')
    result: dict[str, Any] = {'status': status}
    if status == 200 and isinstance(body, dict):
        for name in ('plan', 'rate_limit_request_per_minute', 'monthly_call_credit', 'current_total_monthly_calls'):
            result[name] = body.get(name)
    return result


def choose_pools(api: Api, pages: tuple[int, ...] = POOL_PAGES) -> list[str]:
    pools = []
    for page in pages:
        _, rows = api.rows(f'{SOLANA}/pools', page=page)
        pools += [row['attributes']['address'] for row in rows[:POOLS_PER_PAGE]]
    return list(dict.fromkeys(pools))


def choose_trades(api: Api, pools: list[str]) -> list[tuple[str, dict[str, Any]]]:
    """The same number of trades from each pool, spread evenly over the trades it returned."""
    found = []
    for pool in pools:
        _, rows = api.rows(f'{SOLANA}/pools/{pool}/trades')
        step = max(len(rows) // TRADES_PER_POOL, 1)
        found += [(pool, row['attributes']) for row in rows[::step][:TRADES_PER_POOL]]
    return found


def wallet_trades_work(api: Api, trades: list[tuple[str, dict[str, Any]]], now: int) -> dict[str, Any]:
    """Does CoinGecko return this wallet's trades on Solana, including one we already know it made?

    It searches around the time of the trade. A busy wallet's trade can be missing from the newest 300, and CoinGecko
    refuses (400) a search that ends in the future. Both were found with real data.
    """
    result: dict[str, Any] = {'wallets_tried': 0, 'statuses': [], 'wallets_with_trades': 0, 'known_trade_found': 0}
    for _, trade in trades[:WALLETS]:
        when = timestamp(trade['block_timestamp'])
        status, rows = api.rows(f'{SOLANA}/wallets/{trade["tx_from_address"]}/trades', per_page=300,
                                include_anomalous='true', **{'from': when - 60, 'to': min(when + 60, now - 5)})
        result['wallets_tried'] += 1
        result['statuses'].append(status)
        result['wallets_with_trades'] += bool(rows)
        result['known_trade_found'] += any(row['attributes'].get('tx_hash') == trade['tx_hash'] for row in rows)
    result['works'] = result['known_trade_found'] > 0
    return result


def own_price_is_circular(trades: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """If the value paid always equals the value received, the trade's own prices come from the trade itself."""
    gaps = []
    for _, trade in trades:
        try:
            paid = Decimal(trade['from_token_amount']) * Decimal(trade['price_from_in_usd'])
            received = Decimal(trade['to_token_amount']) * Decimal(trade['price_to_in_usd'])
        except (ArithmeticError, KeyError, TypeError, ValueError):
            continue
        if paid.is_finite() and received.is_finite() and paid > 0:
            gaps.append(float(abs(paid - received) / paid * 100))
    return {'trades': len(gaps), 'middle_difference_percent': round(statistics.median(gaps), 6) if gaps else None,
            'largest_difference_percent': round(max(gaps), 6) if gaps else None}


def candles(api: Api, pool: str, frame: str, size: int, before: int | None = None,
            limit: int = 100) -> tuple[int, list[Candle]]:
    params: dict[str, Any] = {'aggregate': size, 'limit': limit, 'currency': 'usd'}
    if before is not None:
        params['before_timestamp'] = before
    status, body = api.get(f'{SOLANA}/pools/{pool}/ohlcv/{frame}', **params)
    try:
        rows = body['data']['attributes']['ohlcv_list'] if status == 200 else []
        length = size * {'second': 1, 'minute': 60}[frame]
        return status, [Candle(int(row[0]), length, Decimal(str(row[2])), Decimal(str(row[3])), Decimal(str(row[4])))
                        for row in rows]
    except (ArithmeticError, KeyError, IndexError, TypeError, ValueError):
        return status, []


def how_far_back(api: Api, pools: list[str], now: int) -> dict[str, Any]:
    """For each kind of candle, how many pools have one near this date? New pools may not have existed then."""
    result: dict[str, Any] = {}
    for frame, size in KINDS:
        for days in (0, 1, 7, 30, 60):
            good = 0
            for pool in pools:
                when = now - days * DAY
                _, rows = candles(api, pool, frame, size, when, 5)
                good += any(0 <= when - row.start <= DAY for row in rows)
            result[f'{frame}/{size}, {days} days ago'] = f'{good} of {len(pools)} pools'
    return result


def recent_prices(api: Api, trades: list[tuple[str, dict[str, Any]]],
                  kinds: tuple[tuple[str, int], ...] = KINDS) -> dict[str, Any]:
    """For how many trades is there a finished candle from the 60 seconds before?"""
    result: dict[str, Any] = {'trades': len(trades)}
    for frame, size in kinds:
        ages, problems = [], Counter()
        for pool, trade in trades:
            when = timestamp(trade['block_timestamp'])
            status, rows = candles(api, pool, frame, size, when, 20)
            try:
                ages.append(when - candle_before(rows, when, MAX_AGE).end)
            except NoPrice as exc:
                problems[str(exc) if status == 200 else f'CoinGecko answered {status}'] += 1
        percent = round(100 * len(ages) / len(trades), 1) if trades else 0
        result[f'{frame}/{size}'] = {'percent_with_a_price': percent, 'enough': percent >= ENOUGH,
                                     'middle_age_seconds': statistics.median(ages) if ages else None,
                                     'problems': dict(problems)}
    return result


def old_swaps_have_prices(api: Api, trades: list[tuple[str, dict[str, Any]]], now: int) -> dict[str, Any]:
    """For swaps that really happened days ago, did their own pool have a price from just before?

    This replaced how_far_back as the main test of older prices. That check used today's busiest pools, and some were
    too new to have older prices. Its first results are still kept. `trades` is only used to find wallets.
    """
    wallets = list(dict.fromkeys(trade['tx_from_address'] for _, trade in trades))
    result: dict[str, Any] = {}
    for days in AGES:
        found, asked, refused = [], 0, 0
        for wallet in wallets:
            if len(found) >= OLD_SWAPS:
                break
            asked += 1
            status, rows = api.rows(f'{SOLANA}/wallets/{wallet}/trades', per_page=1,
                                    **{'from': now - (days + 1) * DAY, 'to': now - days * DAY})
            refused += status != 200
            found += [(row['attributes']['pool_address'], row['attributes']) for row in rows[:1]]
        result[f'{days} days ago'] = {'wallets_asked': asked, 'refused': refused,
                                      **recent_prices(api, found, (('second', 1), ('minute', 1)))}
    return result


class Chain:
    def __init__(self, rpc: Any = None, sleep: Any = time.sleep):
        self.rpc, self.sleep = rpc or SolanaRpc(['https://api.mainnet-beta.solana.com']), sleep

    def call(self, func: Any) -> Any:
        for attempt in range(7):
            self.sleep(0.35)
            try:
                return func()
            except RpcError:
                self.sleep(min(2 ** attempt, 10))
        raise RuntimeError('Solana is busy')


def compare_with_solana(api: Api, chain: Chain, trades: list[tuple[str, dict[str, Any]]], now: int) -> dict[str, Any]:
    """Compare one day of swaps for quiet wallets. Only transactions that list the wallet itself are checked."""
    result: Counter[str] = Counter()
    start, end = now - DAY, now - 600  # give CoinGecko 10 minutes to add new trades
    reasons: Counter[str] = Counter()
    for wallet in dict.fromkeys(trade['tx_from_address'] for _, trade in trades):
        if result['wallets'] >= WALLETS:
            break
        try:
            listed = chain.call(lambda w=wallet: chain.rpc.signatures_for_address(w, limit=QUIET + 1))
            listed = [row for row in listed if row.get('blockTime') and row['blockTime'] >= start]
            if len(listed) > QUIET:
                continue
            window = [row for row in listed if row['blockTime'] <= end and row.get('err') is None]
            on_chain = {}
            for row in window:
                tx = chain.call(lambda s=row['signature']: chain.rpc.transaction(s))
                if tx is None:
                    raise RuntimeError('a listed transaction is missing')
                on_chain[row['signature']] = read_swap(tx, wallet)
        except RuntimeError:  # RpcError is also a RuntimeError
            result['wallets_not_readable'] += 1
            continue
        status, rows = api.rows(f'{SOLANA}/wallets/{wallet}/trades', per_page=300, include_anomalous='true',
                                **{'from': start, 'to': end})
        if status != 200:
            result['wallets_refused_by_coingecko'] += 1
            continue
        gecko = {row['attributes']['tx_hash'] for row in rows
                 if start <= timestamp(row['attributes']['block_timestamp']) <= end}
        ours = {signature for signature, swap in on_chain.items() if isinstance(swap, Swap)}
        result['wallets'] += 1
        result['in_both'] += len(gecko & ours)
        result['only_solana'] += len(ours - gecko)
        result['only_coingecko'] += len(gecko - ours)
        reasons.update(on_chain[s].reason if s in on_chain else 'not listed for this wallet' for s in gecko - ours)
    return {**result, 'why_only_coingecko': dict(reasons)}


def run(api: Api, chain: Chain, now: int, quick: bool, say: Any = print) -> dict[str, Any]:
    report: dict[str, Any] = {'when': datetime.fromtimestamp(now, UTC).isoformat(), 'quick': quick}

    def step(name: str, func: Any) -> Any:
        before = api.calls
        report[name] = func()
        say(f'{name} ({api.calls - before} calls): {json.dumps(report[name])}', flush=True)
        return report[name]

    if step('key', lambda: key_works(api))['status'] != 200:
        say('CoinGecko did not accept the key, or could not be reached. Nothing else was checked.')
        return report
    pools = choose_pools(api, POOL_PAGES[:1] if quick else POOL_PAGES)
    trades = choose_trades(api, pools)
    step('sample', lambda: {'pools': len(pools), 'trades': len(trades),
                            'with_sol': sum(SOL in (t.get('from_token_address'), t.get('to_token_address'))
                                            for _, t in trades)})
    if not trades:
        say('CoinGecko returned no Solana trades, so nothing else could be checked.')
        return report
    step('wallet_trades_on_solana', lambda: wallet_trades_work(api, trades, int(time.time())))
    step('do_trades_set_their_own_price', lambda: own_price_is_circular(trades))
    if not quick:
        step('recent_prices', lambda: recent_prices(api, trades))
        step('old_swaps_have_prices', lambda: old_swaps_have_prices(api, trades, now))
        step('how_far_back', lambda: how_far_back(api, pools[::POOLS_PER_PAGE], now))
        step('compared_with_solana', lambda: compare_with_solana(api, chain, trades, now))
    report['calls'] = api.calls
    return report


def main() -> None:
    quick = '--quick' in sys.argv[1:]
    key = load_key(PROJECT / '.env')
    now = int(time.time())
    report = json.dumps(run(Api(key), Chain(), now, quick), indent=1)
    if key in report:
        raise SystemExit('Stopped: the results contained the key, so they were not saved.')
    folder = PROJECT / 'var'
    folder.mkdir(exist_ok=True)
    path = folder / f'data-check-{datetime.fromtimestamp(now, UTC):%Y%m%d-%H%M%S}{"-quick" if quick else ""}.json'
    path.write_text(report, encoding='utf-8')
    print('Saved the results in', path)


if __name__ == '__main__':
    main()
