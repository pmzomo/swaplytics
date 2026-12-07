"""Read finalized transactions and token settings from Solana mainnet."""
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from itertools import pairwise
from typing import Any

from chainkit.rpc import RpcError, SolanaRpc

from .cache import Cache
from .exact import PUMPFUN
from .jupiter import PROGRAM as JUPITER
from .pace import Pace
from .swaps import may_charge_transfer_fee

MAINNET = '5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d'
# Free public servers and how many calls a second to send each one. Measured on 2 December 2026: PublicNode answered 30
# of 30 at 8 a second, but only keeps about the last day of transactions and says older ones do not exist, so the
# other server is always asked as well. Solana's own server keeps them all, but refuses with "HTTP 429" and
# "Retry-After: 10" after 15 to 20 quick requests, so it gives about one old transaction a second. Every other free
# server we tried needs an API key. A server with an API key can be added in SOLANA_RPC_URLS.
SERVERS = (('https://solana-rpc.publicnode.com', 5.0), ('https://api.mainnet-beta.solana.com', 1.0))
LIMITED = 10  # seconds to leave a server alone after it says "too many requests", as Solana's own server asks
BATCH = 10  # PublicNode allows at most 10 accounts in one request
TRIES = 6
DAY = 86_400
# The only log lines that exact.py needs: programs starting and ending, their records, and a cut off log.
KEEP = re.compile(r'Program \w+ (?:invoke \[\d+\]|success$|failed)|Program data: |Log truncated$')


class ChainError(Exception):
    """The message is safe to show to people."""


class OutOfTime(ChainError):
    """A part of the report with a time limit ran out of time before Solana answered."""


def _step(item: dict[str, Any], main: bool = False) -> dict[str, Any]:
    step = {'programId': item.get('programId')}
    parsed = item.get('parsed')
    if isinstance(parsed, dict):
        step['parsed'] = {'type': parsed.get('type'), 'info': parsed.get('info')}
    if main and item.get('programId') == PUMPFUN and isinstance(item.get('data'), str):
        step['data'] = item['data']  # a direct pump.fun trade's limits are only in its instruction (see exact.py)
    if item.get('programId') == JUPITER and isinstance(item.get('data'), str):
        # a Jupiter route's quote and limit are only in its instruction, and its trades only in the records it sends
        # to itself (see jupiter.py)
        step['data'] = item['data']
        if main:
            step['accounts'] = list(item.get('accounts') or [])
    return step


def _rows(rows: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    if rows is None:
        return None
    return [{'accountIndex': r['accountIndex'], 'mint': r['mint'], 'owner': r.get('owner'),
             'programId': r.get('programId'), 'uiTokenAmount': {'amount': r['uiTokenAmount']['amount'],
                                                                'decimals': r['uiTokenAmount']['decimals']}}
            for r in rows]


def slim(tx: dict[str, Any]) -> dict[str, Any]:
    """Only the parts that swaps.py and exact.py read, in the same shape. A missing part stays missing."""
    message, meta = tx['transaction']['message'], tx.get('meta') or {}
    inner, logs = meta.get('innerInstructions'), meta.get('logMessages')
    return {
        'slot': tx.get('slot'), 'blockTime': tx.get('blockTime'), 'version': tx.get('version'),
        'transaction': {'signatures': tx['transaction']['signatures'][:1], 'message': {
            'accountKeys': [{'pubkey': k['pubkey'], 'signer': bool(k.get('signer'))} for k in message['accountKeys']],
            'instructions': [_step(item, main=True) for item in message['instructions']]}},
        'meta': {'err': meta.get('err'), 'fee': meta.get('fee'), 'preBalances': meta.get('preBalances'),
                 'postBalances': meta.get('postBalances'), 'preTokenBalances': _rows(meta.get('preTokenBalances')),
                 'postTokenBalances': _rows(meta.get('postTokenBalances')),
                 'innerInstructions': None if inner is None else [
                     {'index': group.get('index'), 'instructions': [_step(i) for i in group['instructions']]}
                     for group in inner],
                 'logMessages': None if logs is None else [line for line in logs if KEEP.match(line)]}}


class Chain:
    def __init__(self, servers: Iterable[tuple[str, float]], cache: Cache, *, rpcs: list[Any] | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        """`servers` are (address, calls a second). `rpcs` replaces the real servers in tests."""
        servers = list(servers)
        rpcs = rpcs or [SolanaRpc([url], timeout=20) for url, _ in servers]
        speeds = [speed for _, speed in servers] or [1.0] * len(rpcs)
        if not rpcs or len(rpcs) != len(speeds):
            raise ValueError('give at least one server, each with a speed')
        self.servers = [(rpc, Pace(speed, sleep, clock)) for rpc, speed in zip(rpcs, speeds, strict=True)]
        self.cache, self.sleep, self.clock = cache, sleep, clock
        self._checked = False
        self._limit = threading.local()  # each report's own time limit, for the thread that runs it

    @contextmanager
    def within(self, seconds: float) -> Iterator[None]:
        """Calls that this thread makes inside the block end by `seconds` from now. A call can retry several times, and
        each try can wait for its turn and then up to 20 seconds for an answer, so without this one slow transaction
        could take minutes. Inside the block, no try starts after the limit, no try waits for a turn that only comes
        after it, and each try's own timeout is cut to the time left. Then OutOfTime is raised."""
        before = getattr(self._limit, 'deadline', None)
        deadline = self.clock() + max(seconds, 0)
        self._limit.deadline = deadline if before is None else min(before, deadline)
        try:
            yield
        finally:
            self._limit.deadline = before

    def _in_time(self, rpc: Any, deadline: float | None) -> Any:
        """The server, with its timeout cut to the time left before `deadline`."""
        if deadline is None:
            return rpc
        left = deadline - self.clock()
        if left <= 0:
            raise OutOfTime('The time limit ran out.')
        if isinstance(rpc, SolanaRpc) and left < rpc.timeout:
            return SolanaRpc(rpc.urls, timeout=left, session=rpc.session)
        return rpc

    def _call(self, use: Callable[[Any], Any], avoid: Iterable[Any] = ()) -> tuple[Any, Any]:
        """Send the request to the server that is free first. Returns (the server, its answer)."""
        avoid, refused = list(avoid), []
        deadline = getattr(self._limit, 'deadline', None)
        for attempt in range(TRIES):
            choices = [s for s in self.servers if s[0] not in refused]
            # The servers not to avoid, the first free first (all of them, if every one is to be avoided). When a
            # server is free decides the order, but only the wait itself decides whether its turn comes in time:
            # another report can take a turn, or be told to rest, between looking and waiting. So a server whose turn
            # moved past the limit is passed over for the next one, and only when none can answer in time is it over.
            order = sorted([s for s in choices if s[0] not in avoid] or choices, key=lambda s: s[1].next_free())
            rpc, pace = next((s for s in order if s[1].wait(until=deadline)), (None, None))
            if rpc is None:
                raise OutOfTime('The time limit ran out.')
            try:
                return rpc, use(self._in_time(rpc, deadline))
            except RpcError as exc:
                busy = exc.transient or exc.code in {-32004, -32005, -32014, -32016, -32019, -32603} \
                    or 'try again' in str(exc).lower()
                if not busy:
                    # One server may not keep old history, or may limit a request, so ask the others first.
                    refused.append(rpc)
                    if len(refused) == len(self.servers):
                        raise ChainError('Solana refused this request.') from exc
                    continue
                pace.pause(LIMITED if 'HTTP 429' in str(exc) else min(2 ** attempt, 10))
        raise ChainError('Solana\'s public servers are busy. Please try again in a few minutes.')

    def check_network(self) -> None:
        if not self._checked:
            for rpc, _ in self.servers:
                if self._call(lambda r: r.genesis_hash(), avoid=[s for s, _ in self.servers if s is not rpc])[1] \
                        != MAINNET:
                    raise ChainError('This server is not connected to Solana mainnet.')
            self._checked = True

    def history(self, address: str, before: str, limit: int) -> list[dict[str, Any]]:
        """The finalized transactions that used `address` just before the transaction `before`, newest first:
        [{'signature', 'slot', 'time', 'failed'}]. Solana lists them in the order they ran. They never change, so they
        are kept for a long time."""
        key = f'history:1:{address}:{before}:{limit}'
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        _, rows = self._call(lambda r: r.signatures_for_address(address, limit=limit, before=before,
                                                                commitment='finalized'))
        if not isinstance(rows, list):
            raise ChainError('Solana sent an answer we could not read.')
        found = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('signature'), str) \
                    or not isinstance(row.get('slot'), int):
                raise ChainError('Solana sent an answer we could not read.')
            found.append({'signature': row['signature'], 'slot': row['slot'], 'time': row.get('blockTime'),
                          'failed': row.get('err') is not None})
        if any(later['slot'] > earlier['slot'] for earlier, later in pairwise(found)):
            raise ChainError('Solana sent the transactions out of order.')
        self.cache.put(key, found, 30 * DAY)
        return found

    def transaction(self, signature: str) -> dict[str, Any] | None:
        """A finalized transaction, or None if the server does not have it."""
        key = f'tx:3:{signature}'  # 3: keeps Jupiter's instructions
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        asked: list[Any] = []
        tx = None
        while tx is None and len(asked) < len(self.servers):  # one server may not have it, so ask the others too
            rpc, tx = self._call(lambda r: r.transaction(signature, commitment='finalized'), avoid=asked)
            asked.append(rpc)
        if tx is None:
            return None
        small = slim(tx)
        if small['transaction']['signatures'][0] != signature:
            raise ChainError('Solana sent the wrong transaction.')
        self.cache.put(key, small, 30 * DAY)
        return small

    def may_charge_fee(self, mints: Iterable[str]) -> dict[str, bool]:
        """For Token-2022 mints: whether each one has a transfer fee setting. Unknown counts as yes."""
        result: dict[str, bool] = {}
        missing = []
        for mint in dict.fromkeys(mints):
            cached = self.cache.get(f'fee:1:{mint}')
            if cached is None:
                missing.append(mint)
            else:
                result[mint] = cached
        for start in range(0, len(missing), BATCH):
            batch = missing[start:start + BATCH]
            _, answer = self._call(lambda r, b=batch: r.call('getMultipleAccounts', [
                b, {'encoding': 'jsonParsed', 'commitment': 'finalized'}]))
            accounts = (answer or {}).get('value') or []
            if len(accounts) != len(batch):
                raise ChainError('Solana sent an incomplete answer.')
            for mint, account in zip(batch, accounts, strict=True):
                result[mint] = may_charge_transfer_fee(account)
                # A mint can never add the setting later, so "no" is kept for a long time.
                self.cache.put(f'fee:1:{mint}', result[mint], DAY if result[mint] else 365 * DAY)
        return result
