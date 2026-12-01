"""The exact price in a pool just before a swap, from the record that the trading program itself wrote.

It is the price before this swap moved it and before any fees. It never comes from how much the swap received. The
amounts are only used to check that we read the record correctly.

Any program can write a fake record, so a price is only used if:
- the transaction's log shows that PumpSwap or Orca wrote the record
- there is exactly one record for this pool
- the record matches Solana: the pool's balances (PumpSwap) or the order of the tokens (Orca)
- the amounts traded agree with the price

Tested on 2 December 2026. PumpSwap adds an extra amount of the second token (usually SOL) when it sets prices. It is
stored 57 bytes from the end of the record. With it, 37 of 37 sells were exact and 49 of 57 buys were within 0.001%. The
other 8 buys use different instructions, so they get no price. All 96 Orca records agreed with their amounts.
"""
import base64
import binascii
import hashlib
import re
from collections.abc import Iterable, Iterator
from decimal import Decimal, localcontext
from typing import Any

from solders.pubkey import Pubkey

from .cost import NoPrice

PUMPSWAP = 'pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA'
ORCA = 'whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc'
PRECISION = 50  # Orca's numbers are up to 39 digits long


def _event(name: str) -> bytes:
    return hashlib.sha256(f'event:{name}'.encode()).digest()[:8]


BUY, SELL, TRADED = _event('BuyEvent'), _event('SellEvent'), _event('Traded')
PUMP_POOL, PUMP_EXTRA = 120, 57  # the pool's place from the start, and the extra amount's place from the end
PUMP_SMALLEST = 300
ORCA_SIZE = 121


def records(logs: Iterable[str]) -> Iterator[tuple[str, bytes]]:
    """(the program that wrote it, the record), worked out from which programs were running at the time."""
    running: list[str] = []
    for line in logs:
        started = re.fullmatch(r'Program (\w+) invoke \[(\d+)\]', line)
        if started:
            if int(started[2]) != len(running) + 1:
                raise NoPrice('The transaction log is not complete.')
            running.append(started[1])
        elif ended := re.match(r'Program (\w+) (?:success$|failed)', line):
            if not running or running.pop() != ended[1]:
                raise NoPrice('The transaction log is not complete.')
        elif line.startswith('Program data: ') and running:
            try:
                yield running[-1], base64.b64decode(line[14:], validate=True)
            except binascii.Error:  # a record in several parts, or not a record at all
                continue
        elif line == 'Log truncated':
            raise NoPrice('The transaction log is not complete.')


def _number(raw: bytes, start: int, size: int = 8) -> int:
    return int.from_bytes(raw[start:start + size], 'little')


def _pump(raw: bytes, held: dict[str, int], paid: str, received: str) -> Decimal:
    """Smallest units received for each one paid."""
    base_held, quote_held = _number(raw, 48), _number(raw, 56)
    base = received if raw[:8] == BUY else paid
    quote = paid if raw[:8] == BUY else received
    if held != {base: base_held, quote: quote_held} or not base_held or not quote_held:
        raise NoPrice('The trade record does not match the pool\'s balances.')
    quote_total = quote_held + _number(raw, len(raw) - PUMP_EXTRA)
    if raw[:8] == BUY:
        amount, real = _number(raw, 112), _number(raw, 16)
        worked_out = base_held * amount // (quote_total + amount)
    else:
        amount, real = _number(raw, 16), _number(raw, 64)
        worked_out = quote_total * amount // (base_held + amount)
    if not amount or not real or abs(worked_out - real) * 100_000 > max(real, 100_000):
        raise NoPrice('The trade record does not agree with the amounts traded.')
    before = Decimal(base_held) / Decimal(quote_total)
    return before if raw[:8] == BUY else 1 / before


def _orca(raw: bytes, paid: str, received: str) -> Decimal:
    """Smallest units received for each one paid."""
    first_to_second = raw[40] == 1
    if raw[40] > 1 or first_to_second != (bytes(Pubkey.from_string(paid)) < bytes(Pubkey.from_string(received))):
        raise NoPrice('The trade record is for a swap in the other direction.')
    prices = []
    for start in (41, 57):
        root = Decimal(_number(raw, start, 16)) / 2 ** 64
        if not root:
            raise NoPrice('The trade record has no price.')
        prices.append(root ** 2 if first_to_second else 1 / root ** 2)
    before, after = prices
    given, got = _number(raw, 73), _number(raw, 81)
    net = given - _number(raw, 105) - _number(raw, 113)
    if net <= 0 or got <= 0 or _number(raw, 89) or _number(raw, 97):  # the last two are the tokens' own transfer fees
        raise NoPrice('The trade record\'s amounts cannot be used.')
    # The average price must be between the prices before and after. Allow for rounding to whole units.
    if not after * net * Decimal('0.99999') - 2 <= got <= before * (net + 2) * Decimal('1.00001'):
        raise NoPrice('The trade record does not agree with the amounts traded.')
    return before


def exact_price(tx: dict[str, Any], pool: str, paid: str, received: str) -> Decimal:
    """How much `received` the pool would give for one `paid`, just before this swap and before fees."""
    meta = tx.get('meta') or {}
    if meta.get('err') is not None or not meta.get('logMessages'):
        raise NoPrice('The transaction log is missing.')
    address = bytes(Pubkey.from_string(pool))
    found = []
    for program, raw in records(meta['logMessages']):
        if program == PUMPSWAP and raw[:8] in (BUY, SELL) and len(raw) >= PUMP_SMALLEST:
            if raw[PUMP_POOL:PUMP_POOL + 32] == address:
                found.append((program, raw))
        elif program == ORCA and raw[:8] == TRADED and len(raw) == ORCA_SIZE and raw[8:40] == address:
            found.append((program, raw))
    if len(found) != 1:
        raise NoPrice('There is not exactly one trade record for this pool.')
    decimals: dict[str, int] = {}
    held: dict[str, int] = {}
    for name in ('preTokenBalances', 'postTokenBalances'):
        for row in meta.get(name) or []:
            decimals[row['mint']] = int(row['uiTokenAmount']['decimals'])
            if name == 'preTokenBalances' and row.get('owner') == pool:
                if row['mint'] in held:
                    raise NoPrice('The pool has more than one account for the same token.')
                held[row['mint']] = int(row['uiTokenAmount']['amount'])
    if paid == received or paid not in decimals or received not in decimals:
        raise NoPrice('The transaction does not show both tokens.')
    program, raw = found[0]
    with localcontext() as context:
        context.prec = PRECISION
        price = _pump(raw, held, paid, received) if program == PUMPSWAP else _orca(raw, paid, received)
        return price.scaleb(decimals[paid] - decimals[received])
