"""CoinGecko: which trades a wallet made, the last price before a swap, token names and dollar prices.

Everything CoinGecko sends is checked before it is used. A trade that cannot be read is never left out quietly: the
report lists it as not measured.
"""
import json
import time
import unicodedata
from bisect import bisect_left
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import requests
from solders.pubkey import Pubkey
from solders.signature import Signature

from .cache import Cache
from .cost import Candle, NoPrice, candle_before
from .pace import Pace

ROOT = 'https://pro-api.coingecko.com/api/v3'
SOLANA = '/onchain/networks/solana'
SPEED = 6.0         # calls a second. The hackathon's Analyst key allows 500 a minute
MAX_LEGS = 3000     # one wallet's trades in one report, counting each pool separately
CANDLE_AGE = 60     # seconds: an older price is not compared
PRICE_GAP = 90 * 60  # seconds: a dollar price further than this from the swap is not used
DAY = 86_400


class GeckoError(Exception):
    """The message is safe to show to people."""


class GeckoBusy(GeckoError):
    pass


class TooMany(GeckoError):
    pass


@dataclass(frozen=True)
class Leg:
    """One pool in a swap, as CoinGecko lists it. Amounts are in whole tokens."""
    tx: str
    time: int
    pool: str
    dex: str
    paid: str
    received: str
    paid_amount: Decimal
    received_amount: Decimal


@dataclass(frozen=True)
class Token:
    symbol: str
    name: str


@dataclass(frozen=True)
class Pool:
    """A pool as CoinGecko lists it today. `liquidity` is the US dollar value of everything in it, if known."""
    address: str
    dex: str                   # CoinGecko's name for the trading service, such as "raydium"
    name: str                  # such as "BONK / SOL"
    tokens: tuple[str, str]    # its two tokens
    liquidity: Decimal | None
    at: int | None = None      # when CoinGecko gave these numbers (Unix seconds)


# CoinGecko's names for trading services, as people know them. Anything else is shown with its own name.
DEX_NAMES = {'pumpswap': 'PumpSwap', 'pump-fun': 'pump.fun', 'orca': 'Orca', 'raydium': 'Raydium',
             'raydium-clmm': 'Raydium', 'raydium-cp': 'Raydium', 'raydium-launchlab': 'Raydium LaunchLab',
             'meteora': 'Meteora', 'meteora-damm-v2': 'Meteora', 'meteora-dbc': 'Meteora', 'lifinity-v2': 'Lifinity',
             'phoenix': 'Phoenix', 'fluxbeam': 'FluxBeam'}


def dex_name(dex: str) -> str:
    return DEX_NAMES.get(dex) or ' '.join(part.capitalize() for part in dex.split('-') if part)[:40]


def _token_id(value: Any) -> str:
    """CoinGecko names a token "solana_<address>"."""
    if not isinstance(value, str) or not value.startswith('solana_'):
        raise ValueError('not a Solana token')
    return _address(value[7:])


def parse_pool(row: Any) -> Pool:
    """Raises ValueError if anything we need is missing or does not make sense."""
    try:
        a, links = row['attributes'], row['relationships']
        tokens = (_token_id(links['base_token']['data']['id']), _token_id(links['quote_token']['data']['id']))
        dex = links['dex']['data']['id']
        reserve = a.get('reserve_in_usd')
        liquidity = None
        if isinstance(reserve, str | Decimal) and len(str(reserve)) <= 80:
            value = Decimal(str(reserve))
            liquidity = value if value.is_finite() and value >= 0 else None
        return Pool(_address(a['address']), clean(dex, 40), clean(a.get('name'), 80), tokens, liquidity)
    except (KeyError, TypeError, InvalidOperation) as exc:
        raise ValueError('missing') from exc


def _address(value: Any) -> str:
    if not isinstance(value, str) or str(Pubkey.from_string(value)) != value:
        raise ValueError('not an address')
    return value


def _signature(value: Any) -> str:
    if not isinstance(value, str) or str(Signature.from_string(value)) != value:
        raise ValueError('not a transaction id')
    return value


def _amount(value: Any) -> Decimal:
    if not isinstance(value, str) or len(value) > 80:
        raise ValueError('not an amount')
    amount = Decimal(value)
    if not amount.is_finite() or amount <= 0:
        raise ValueError('not an amount')
    return amount


def clean(value: Any, limit: int) -> str:
    """Text from CoinGecko, which anyone can influence by naming a token. Only ordinary visible characters are kept."""
    if not isinstance(value, str):
        return ''
    text = ' '.join(unicodedata.normalize('NFC', value).split())  # tabs and new lines become single spaces
    return ''.join(c for c in text if c.isprintable() and c not in '<>"\'`')[:limit]


def parse_leg(row: Any) -> Leg:
    """Raises ValueError if anything we need is missing or does not make sense."""
    try:
        a = row['attributes']
        when = int(datetime.strptime(a['block_timestamp'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=UTC).timestamp())
        if not isinstance(a['pool_dex'], str):
            raise ValueError('missing')
        leg = Leg(_signature(a['tx_hash']), when, _address(a['pool_address']), clean(a['pool_dex'], 40),
                  _address(a['from_token_address']), _address(a['to_token_address']),
                  _amount(a['from_token_amount']), _amount(a['to_token_amount']))
    except (KeyError, TypeError, InvalidOperation) as exc:
        raise ValueError('missing') from exc
    if leg.paid == leg.received or not leg.dex:
        raise ValueError('not a trade')
    return leg


def unreadable_tx(row: Any) -> str | None:
    try:
        return _signature(row['attributes']['tx_hash'])
    except (KeyError, TypeError, ValueError):
        return None


class Gecko:
    def __init__(self, key: str, cache: Cache, session: Any = None, *, per_second: float = SPEED,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        if not key:
            raise ValueError('A CoinGecko API key is needed. Save it in .env (see README).')
        self.cache, self.sleep = cache, sleep
        self.session = session or requests.Session()
        self.headers = {'accept': 'application/json', 'x-cg-pro-api-key': key}
        self.pace = Pace(per_second, sleep, clock)

    def _get(self, path: str, params: dict[str, Any]) -> Any:
        for attempt in range(4):
            self.pace.wait()
            try:
                response = self.session.get(ROOT + path, params=params, headers=self.headers, timeout=25)
            except requests.RequestException:  # never shown: it could include private details
                self.pace.pause(2 ** attempt)
                continue
            if response.status_code == 429 or response.status_code >= 500:
                after = response.headers.get('Retry-After', '')
                self.pace.pause(min(int(after), 30) if after.isdigit() else 3 * (attempt + 1))
                continue
            if response.status_code in (401, 403):
                raise GeckoError('CoinGecko refused our API key.')
            if response.status_code != 200:
                raise GeckoError('CoinGecko could not answer this request.')
            try:
                return json.loads(response.text, parse_float=Decimal)
            except ValueError:
                self.pace.pause(2 ** attempt)
        raise GeckoBusy('CoinGecko is busy. Please try again in a few minutes.')

    def trades(self, wallet: str, start: int, end: int, most: int = 200) -> tuple[list[Leg], set[str]]:
        """Every trade CoinGecko lists for this wallet, and the transactions whose trades could not be read.

        Stops as soon as there are more than `most` transactions, because the report would refuse them anyway.
        """
        key = f'trades:1:{wallet}:{start}:{end}'
        cached = self.cache.get(key)
        if cached is not None:
            return [Leg(**{**r, 'paid_amount': Decimal(r['paid_amount']),
                           'received_amount': Decimal(r['received_amount'])}) for r in cached[0]], set(cached[1])
        legs: list[Leg] = []
        unreadable: set[str] = set()
        cursor, seen = None, set()
        while True:
            params: dict[str, Any] = {'per_page': 300, 'include_anomalous': 'true', 'from': start, 'to': end}
            if cursor:
                params['cursor'] = cursor
            body = self._get(f'{SOLANA}/wallets/{wallet}/trades', params)
            rows = body.get('data') if isinstance(body, dict) else None
            if not isinstance(rows, list):
                raise GeckoError('CoinGecko sent an answer we could not read.')
            for row in rows:
                try:
                    leg = parse_leg(row)
                except ValueError:
                    tx = unreadable_tx(row)
                    if tx is None:
                        raise GeckoError('CoinGecko listed a trade we could not read.') from None
                    unreadable.add(tx)
                    continue
                if not start - 5 <= leg.time <= end + 5:
                    raise GeckoError('CoinGecko listed a trade from outside the period.')
                legs.append(leg)
            meta = body.get('meta') if isinstance(body.get('meta'), dict) else {}
            cursor = meta.get('next_cursor')
            if not cursor:
                break
            if not isinstance(cursor, str) or cursor in seen:
                raise GeckoError('CoinGecko sent an answer we could not read.')
            seen.add(cursor)
            if len(legs) > MAX_LEGS or len({leg.tx for leg in legs} | unreadable) > most:
                raise TooMany(f'This wallet made more than {most} swaps in this period. Choose a shorter one.')
        saved = [{**asdict(leg), 'paid_amount': str(leg.paid_amount), 'received_amount': str(leg.received_amount)}
                 for leg in legs]
        self.cache.put(key, [saved, sorted(unreadable)], 120)
        return legs, unreadable

    def last_price(self, pool: str, paid: str, when: int) -> tuple[Decimal, int] | None:
        """CoinGecko's last price in this pool before a swap (tokens received for one paid), and its age in seconds."""
        key = f'candle:1:{pool}:{paid}:{when}'
        cached = self.cache.get(key)
        if cached is not None:
            return (Decimal(cached[0]), cached[1]) if cached else None
        body = self._get(f'{SOLANA}/pools/{pool}/ohlcv/second', {
            'aggregate': 1, 'limit': 5, 'currency': 'token', 'token': paid, 'before_timestamp': when})
        try:
            rows = body['data']['attributes']['ohlcv_list']
            candles = [Candle(int(r[0]), 1, Decimal(str(r[2])), Decimal(str(r[3])), Decimal(str(r[4]))) for r in rows]
            candle = candle_before(candles, when, CANDLE_AGE)
            found = (str(candle.close), when - candle.end)
        except (KeyError, TypeError, IndexError, ValueError, InvalidOperation, NoPrice):
            found = None
        self.cache.put(key, found or [], 30 * DAY)
        return (Decimal(found[0]), found[1]) if found else None

    def tokens(self, mints: Iterable[str]) -> dict[str, Token]:
        """Names and symbols, for display only. A token CoinGecko does not know is left out."""
        found: dict[str, Token] = {}
        missing = []
        for mint in dict.fromkeys(mints):
            cached = self.cache.get(f'token:1:{mint}')
            if cached is None:
                missing.append(mint)
            elif cached:
                found[mint] = Token(*cached)
        for start in range(0, len(missing), 50):
            batch = missing[start:start + 50]
            body = self._get(f'{SOLANA}/tokens/multi/{",".join(batch)}', {})
            rows = body.get('data') if isinstance(body, dict) else None
            named = {}
            for row in rows if isinstance(rows, list) else []:
                try:
                    a = row['attributes']
                    named[a['address']] = Token(clean(a.get('symbol'), 16), clean(a.get('name'), 48))
                except (KeyError, TypeError):
                    continue
            for mint in batch:
                token = named.get(mint)
                if token and token.symbol:
                    found[mint] = token
                self.cache.put(f'token:1:{mint}', [token.symbol, token.name] if token and token.symbol else [], DAY)
        return found

    def pools(self, addresses: Iterable[str]) -> dict[str, Pool]:
        """What CoinGecko knows about these pools today. A pool it does not list is left out."""
        found: dict[str, Pool] = {}
        missing = []
        for address in dict.fromkeys(addresses):
            cached = self.cache.get(f'pool:1:{address}')
            if cached is None:
                missing.append(address)
            elif cached:
                found[address] = _pool_from(cached)
        for start in range(0, len(missing), 30):
            batch = missing[start:start + 30]
            body = self._get(f'{SOLANA}/pools/multi/{",".join(batch)}', {})
            listed = {}
            for row in body.get('data') or [] if isinstance(body, dict) else []:
                try:
                    pool = parse_pool(row)
                except ValueError:
                    continue
                listed[pool.address] = pool
            for address in batch:
                pool = listed.get(address)
                if pool:
                    found[address] = pool = replace(pool, at=int(time.time()))
                self.cache.put(f'pool:1:{address}', _pool_to(pool) if pool else [], 1800)
        return found

    def token_pools(self, token: str) -> list[Pool]:
        """The pools CoinGecko lists for a token today, the most traded first (at most 20)."""
        key = f'token-pools:1:{token}'
        cached = self.cache.get(key)
        if cached is not None:
            return [_pool_from(row) for row in cached]
        body = self._get(f'{SOLANA}/tokens/{token}/pools', {'page': 1})
        found = []
        for row in body.get('data') or [] if isinstance(body, dict) else []:
            try:
                found.append(parse_pool(row))
            except ValueError:
                continue
        self.cache.put(key, [_pool_to(pool) for pool in found], 1800)
        return found

    def dollar_prices(self, coin_id: str, start: int, end: int) -> list[tuple[int, Decimal]]:
        """CoinGecko's price history in US dollars, usually hourly, from a little before `start` to `end`."""
        start, end = start - 7200, end + 7200
        key = f'usd:1:{coin_id}:{start // 3600}:{end // 3600}'
        cached = self.cache.get(key)
        if cached is None:
            body = self._get(f'/coins/{coin_id}/market_chart/range', {
                'vs_currency': 'usd', 'from': start, 'to': end, 'precision': 'full'})
            rows = body.get('prices') if isinstance(body, dict) else None
            cached = sorted([int(r[0]) // 1000, str(r[1])] for r in rows or []
                            if isinstance(r, list) and len(r) == 2 and isinstance(r[1], Decimal)
                            and r[1].is_finite() and r[1] > 0)
            self.cache.put(key, cached, 600)
        return [(t, Decimal(p)) for t, p in cached]


def _pool_to(pool: Pool) -> list[Any]:
    liquidity = None if pool.liquidity is None else str(pool.liquidity)
    return [pool.address, pool.dex, pool.name, list(pool.tokens), liquidity, pool.at]


def _pool_from(saved: list[Any]) -> Pool:
    address, dex, name, tokens, liquidity, *at = saved
    return Pool(address, dex, name, (tokens[0], tokens[1]), None if liquidity is None else Decimal(liquidity),
                at[0] if at else None)


def price_near(history: list[tuple[int, Decimal]], when: int) -> Decimal | None:
    """The recorded price nearest to `when`, if it is close enough."""
    if not history:
        return None
    index = bisect_left(history, when, key=lambda point: point[0])
    near = history[max(index - 1, 0):index + 1]
    at, price = min(near, key=lambda point: abs(point[0] - when))
    return price if abs(at - when) <= PRICE_GAP else None
