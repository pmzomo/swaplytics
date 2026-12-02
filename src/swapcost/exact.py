"""The exact price in a pool just before a swap, and where the money went, from the trading program's own record.

The price is from before this swap moved it, and before any fees. It never comes from how much the swap received: the
amounts are only used to check that the record was read correctly.

Any program can write a fake record, so a record is only used if:
- the transaction's log shows that PumpSwap or Orca wrote it
- it is the only record for this pool in the transaction
- it matches Solana: the pool's balances (PumpSwap) or the order of the tokens (Orca)
- the amounts traded agree with the price, to within the rounding of whole units

Sources for the layouts:
- PumpSwap: idl/pump_amm.json and the docs in github.com/pump-fun/pump-public-docs. Fields are read from the start,
  because new ones are added at the end. Prices use the "effective quote reserves": the quote vault plus
  `virtual_quote_reserves`, a signed 16 byte number that can be negative since 30 September 2026. A record shows the
  amount that its own trade was priced on.
- Orca: the `Traded` record in github.com/orca-so/whirlpools (programs/whirlpool/src/events.rs). Its two fees are
  separate amounts, both taken from what was paid.
- pump.fun's launch curve: the `TradeEvent` record in idl/pump.json in github.com/pump-fun/pump-public-docs, read from
  the start. The curve prices on virtual SOL and virtual token reserves, and the record shows them after the trade. The
  trader pays the protocol fee and the creator fee on top of the SOL amount. The buyback fee and holder rewards are
  parts of those two, not extra. Only curves priced in SOL are read.

Tested on 2 December 2026 with real trades: all 94 PumpSwap trades and all 96 Orca trades in our development sample
agreed with their amounts, and CoinGecko listed the same amounts for every one of them.
"""
import base64
import binascii
import hashlib
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from decimal import Decimal, localcontext
from functools import lru_cache
from typing import Any

from solders.pubkey import Pubkey

from .cost import NoPrice

PUMPSWAP = 'pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA'
ORCA = 'whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc'
PUMPFUN = '6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P'
NAMES = {PUMPSWAP: 'PumpSwap', ORCA: 'Orca', PUMPFUN: 'pump.fun'}
WSOL = 'So11111111111111111111111111111111111111112'
PRECISION = 60  # enough for Orca's 39 digit prices, and for several prices multiplied together


def _event(name: str) -> bytes:
    return hashlib.sha256(f'event:{name}'.encode()).digest()[:8]


BUY, SELL, TRADED = _event('BuyEvent'), _event('SellEvent'), _event('Traded')
TRADE = _event('TradeEvent')  # pump.fun's launch curve
# A pump.fun curve's token account always holds this many more tokens than the "real" reserves in its record: the part
# kept back for its move to PumpSwap. Checked on 2 December 2026 with 28 of 28 real records.
CURVE_HELD_BACK = 206_900_000 * 10 ** 6
PUMP_POOL = 120  # where the pool's address starts in a PumpSwap record
SLACK = 2        # whole units that rounding can move an amount by


@dataclass(frozen=True)
class Fill:
    """One pool's part of a swap. Amounts are in whole tokens."""
    program: str
    price: Decimal    # tokens received for one token paid, just before the swap and before fees
    after: Decimal    # the same, just after the swap
    given: Decimal    # what the trader handed over, including fees taken from it
    traded: Decimal   # the part of `given` that was actually swapped
    gross: Decimal    # what the pool gave for it, before fees taken from it
    out: Decimal      # what the trader was sent
    listed: tuple[Decimal, Decimal]  # the amounts CoinGecko should list: paid and received
    rounding: Decimal                # the most that rounding to whole units can change the cost, as a share
    state_before: tuple[int, ...]    # the pool's numbers that set the price, before and after this swap
    state_after: tuple[int, ...]


def records(logs: Iterable[str]) -> Iterator[tuple[str, bytes]]:
    """(the program that wrote it, the record), worked out from which programs were running at the time.

    Programs can only write lines that start with "Program log: " or "Program data: ", so they cannot fake the lines
    that show a program starting or ending.
    """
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


class _Cursor:
    def __init__(self, raw: bytes, start: int):
        self.raw, self.at = raw, start

    def take(self, size: int) -> bytes:
        if self.at + size > len(self.raw):
            raise NoPrice('The trade record is too short.')
        self.at += size
        return self.raw[self.at - size:self.at]

    def number(self, size: int = 8, signed: bool = False) -> int:
        return int.from_bytes(self.take(size), 'little', signed=signed)

    def text(self) -> None:
        size = self.number(4)
        if size > 64:
            raise NoPrice('The trade record cannot be read.')
        self.take(size)

    @property
    def left(self) -> int:
        return len(self.raw) - self.at


def _whole(units: int, decimals: int) -> Decimal:
    return Decimal(units).scaleb(-decimals)


def _pump_numbers(raw: bytes) -> tuple[bool, int, int, int, int, int, int, int, int, int, int]:
    """(buy, amount, base, vault, virtual, first, lp_bps, lp_fee, protocol_bps, with_lp, last) from a PumpSwap record.

    The protocol fee is read too, but only its rate is needed later."""
    buy = raw[:8] == BUY
    c = _Cursor(raw, 16)
    amount = c.number()            # tokens bought, or tokens sold
    c.take(24)                     # the trader's limit and the trader's balances
    base, vault = c.number(), c.number()
    first, lp_bps, lp_fee, protocol_bps, _protocol_fee, with_lp, last = (c.number() for _ in range(7))
    c.take(32 * 7 + 16)            # the pool and six other addresses, then the coin creator's fee rate and fee
    if buy:
        c.take(1 + 8 * 5)          # volume tracking (one flag and four numbers) and the trader's minimum
        c.text()                   # the name of the instruction
    virtual = 0
    for size in (8, 8, 8, 8):      # cashback and buyback fees, both added after the first version
        if c.left:
            c.take(size)
    if c.left:
        virtual = c.number(16, signed=True)
    return buy, amount, base, vault, virtual, first, lp_bps, lp_fee, protocol_bps, with_lp, last


def _pump(raw: bytes, held: dict[str, int], paid: str, received: str, decimals: dict[str, int]) -> Fill:
    buy, amount, base, vault, virtual, first, lp_bps, lp_fee, protocol_bps, with_lp, last = _pump_numbers(raw)
    base_mint, quote_mint = (received, paid) if buy else (paid, received)
    effective = vault + virtual
    if held != {base_mint: base, quote_mint: vault} or base <= 0 or effective <= 0 or amount <= 0:
        raise NoPrice('The trade record does not match the pool\'s balances.')
    if buy:
        # Which field holds the total paid depends on the instruction, so find it from the pool fee.
        cost_quote = with_lp - lp_fee
        if cost_quote not in (first, last) or cost_quote <= 0:
            raise NoPrice('The trade record\'s amounts cannot be used.')
        total = last if first == cost_quote else first
        if not total >= with_lp >= cost_quote:
            raise NoPrice('The trade record\'s amounts cannot be used.')

        def worked_out(quote: int) -> int:
            return base * quote // (effective + quote)
        if not worked_out(cost_quote - SLACK) - 1 <= amount <= worked_out(cost_quote + SLACK) + 1:
            raise NoPrice('The trade record does not agree with the amounts traded.')
        units = (total, cost_quote, amount, amount)
        listed = (with_lp, amount)
        price, after = Decimal(base) / effective, Decimal(base - amount) / (effective + with_lp)
        state_after = (base - amount, effective + with_lp)
    else:
        gross, out = first, last
        if with_lp != gross - lp_fee or not 0 < out <= with_lp:
            raise NoPrice('The trade record\'s amounts cannot be used.')

        def worked_out(tokens: int) -> int:
            return effective * tokens // (base + tokens)
        if not worked_out(amount - SLACK) - 1 <= gross <= worked_out(amount + SLACK) + 1:
            raise NoPrice('The trade record does not agree with the amounts traded.')
        units = (amount, amount, gross, out)
        listed = (amount, out)
        price, after = Decimal(effective) / base, Decimal(effective - with_lp) / (base + amount)
        state_after = (base + amount, effective - with_lp)
    if not 0 <= lp_bps <= 10_000 or not 0 <= protocol_bps <= 10_000:
        raise NoPrice('The trade record\'s fees cannot be used.')
    return _fill('PumpSwap', price, after, units, listed, paid, received, decimals, (base, effective), state_after)


@lru_cache(maxsize=4096)
def curve_address(mint: bytes) -> bytes:
    """The address of a token's pump.fun launch curve. Only pump.fun can create an account at this address."""
    return bytes(Pubkey.find_program_address([b'bonding-curve', mint], Pubkey.from_string(PUMPFUN))[0])


def _curve_numbers(raw: bytes) -> dict[str, Any]:
    """The parts of a pump.fun TradeEvent that we use. Newer records add fields at the end, so later ones may be
    missing, and fields after the last one we know are allowed."""
    c = _Cursor(raw, 8)
    found: dict[str, Any] = {'mint': c.take(32), 'sol': c.number(), 'tokens': c.number(), 'buy': c.number(1)}
    c.take(32 + 8)  # user, timestamp
    for name in ('vsol', 'vtok', 'rsol', 'rtok'):
        found[name] = c.number()
    c.take(32)  # fee recipient
    found['fee_bps'], found['fee'] = c.number(), c.number()
    c.take(32)  # creator
    found['creator_bps'], found['creator_fee'] = c.number(), c.number()
    c.take(1 + 8 * 4)  # volume tracking
    c.text()  # the instruction's name

    def later(size: int) -> int:
        return c.number(size) if c.left else 0

    later(1)  # mayhem mode
    later(8)  # cashback rate
    found['cashback'] = later(8)
    later(8)  # buyback rate
    later(8)  # buyback fee: part of the protocol fee
    if c.left:
        c.take(34 * c.number(4))  # shareholders
    found['quote'] = c.take(32) if c.left else bytes(32)
    for _ in range(6):  # quote amount, virtual and real quote reserves, holder rewards rate and amount, unclaimed fee
        later(8)
    found['quote_fee'], found['block0'] = later(8), later(8)
    return found


def _curve(raw: bytes, after: dict[str, int], paid: str, received: str, decimals: dict[str, int]) -> Fill:
    n = _curve_numbers(raw)
    mint = str(Pubkey.from_bytes(n['mint']))
    if n['quote'] not in (bytes(32), bytes(Pubkey.from_string(WSOL))):
        raise NoPrice('This pump.fun curve is priced in a token other than SOL, which we cannot read yet.')
    if n['cashback'] or n['quote_fee'] or n['block0']:
        raise NoPrice('The trade record has a fee or refund that we cannot read yet.')
    buy = n['buy']
    if buy > 1 or (paid, received) != ((WSOL, mint) if buy else (mint, WSOL)):
        raise NoPrice('The trade record is for a swap in the other direction.')
    sol, tokens, sol_after, tokens_after = n['sol'], n['tokens'], n['vsol'], n['vtok']
    if buy:
        sol_before, tokens_before = sol_after - sol, tokens_after + tokens
    else:
        sol_before, tokens_before = sol_after + sol, tokens_after - tokens
    if min(sol, tokens, sol_before, tokens_before, sol_after, tokens_after) <= 0:
        raise NoPrice('The trade record\'s amounts cannot be used.')
    if after.get(mint) != n['rtok'] + CURVE_HELD_BACK:
        raise NoPrice('The trade record does not match the pool\'s balances.')
    # The curve keeps virtual SOL x virtual tokens the same, apart from rounding to whole units.
    if abs(sol_after * tokens_after - sol_before * tokens_before) > SLACK * max(sol_after, tokens_after):
        raise NoPrice('The trade record does not agree with the amounts traded.')
    for bps, fee in ((n['fee_bps'], n['fee']), (n['creator_bps'], n['creator_fee'])):
        if not 0 <= bps <= 10_000 or abs(fee - -(-sol * bps // 10_000)) > 1:
            raise NoPrice('The trade record\'s fees cannot be used.')
    fees = n['fee'] + n['creator_fee']
    if buy:
        units, listed = (sol + fees, sol, tokens, tokens), (sol, tokens)
        price, later_price = Decimal(tokens_before) / sol_before, Decimal(tokens_after) / sol_after
    else:
        if sol <= fees:
            raise NoPrice('The trade record\'s amounts cannot be used.')
        units, listed = (tokens, tokens, sol, sol - fees), (tokens, sol)
        price, later_price = Decimal(sol_before) / tokens_before, Decimal(sol_after) / tokens_after
    return _fill('pump.fun', price, later_price, units, listed, paid, received, decimals,
                 (tokens_before, sol_before), (tokens_after, sol_after))


def _orca(raw: bytes, paid: str, received: str, decimals: dict[str, int]) -> Fill:
    c = _Cursor(raw, 40)
    direction = c.number(1)
    if direction > 1 or (direction == 1) != (bytes(Pubkey.from_string(paid)) < bytes(Pubkey.from_string(received))):
        raise NoPrice('The trade record is for a swap in the other direction.')
    before_root, after_root = c.number(16), c.number(16)
    given, got, fee_in, fee_out, lp_fee, protocol_fee = (c.number() for _ in range(6))
    if not before_root or not after_root:
        raise NoPrice('The trade record has no price.')
    traded = given - lp_fee - protocol_fee
    if traded <= 0 or got <= 0 or fee_in or fee_out:  # the last two are the tokens' own transfer fees
        raise NoPrice('The trade record\'s amounts cannot be used.')
    prices = []
    for root in (before_root, after_root):
        second_per_first = (Decimal(root) / 2 ** 64) ** 2
        prices.append(second_per_first if direction else 1 / second_per_first)
    before, after = prices
    # The average price must be between the prices before and after, apart from rounding to whole units.
    if not after * traded - SLACK <= got <= before * traded + SLACK:
        raise NoPrice('The trade record does not agree with the amounts traded.')
    return _fill('Orca', before, after, (given, traded, got, got), (given, got), paid, received, decimals,
                 (before_root,), (after_root,))


def _fill(program: str, price: Decimal, after: Decimal, units: tuple[int, int, int, int],
          listed: tuple[int, int], paid: str, received: str, decimals: dict[str, int],
          state_before: tuple[int, ...], state_after: tuple[int, ...]) -> Fill:
    """Turn smallest units into whole tokens."""
    given, traded, gross, out = units
    scale = decimals[paid] - decimals[received]
    return Fill(program, price.scaleb(scale), after.scaleb(scale),
                _whole(given, decimals[paid]), _whole(traded, decimals[paid]),
                _whole(gross, decimals[received]), _whole(out, decimals[received]),
                (_whole(listed[0], decimals[paid]), _whole(listed[1], decimals[received])),
                Decimal(SLACK) / traded + Decimal(SLACK) / gross, state_before, state_after)


def state_after(tx: dict[str, Any], pool: str) -> tuple[int, ...] | None:
    """The pool's numbers just after the last trade this transaction made in it, or None if it made none.

    Used by the final test, to check one transaction's "before" against the previous transaction's "after".
    """
    address = bytes(Pubkey.from_string(pool))
    last = None
    for program, raw in records((tx.get('meta') or {}).get('logMessages') or []):
        if program == PUMPSWAP and raw[:8] in (BUY, SELL) and raw[PUMP_POOL:PUMP_POOL + 32] == address:
            buy, amount, base, vault, virtual, *_, with_lp, _last = _pump_numbers(raw)
            effective = vault + virtual
            last = (base - amount, effective + with_lp) if buy else (base + amount, effective - with_lp)
        elif program == ORCA and raw[:8] == TRADED and raw[8:40] == address:
            last = (_Cursor(raw, 57).number(16),)
        elif program == PUMPFUN and raw[:8] == TRADE and curve_address(raw[8:40]) == address:
            numbers = _curve_numbers(raw)
            last = (numbers['vtok'], numbers['vsol'])
    return last


def read_fill(tx: dict[str, Any], pool: str, paid: str, received: str) -> Fill:
    """What happened in `pool` when this transaction swapped `paid` for `received`."""
    meta = tx.get('meta') or {}
    if meta.get('err') is not None or not meta.get('logMessages'):
        raise NoPrice('The transaction log is missing.')
    address = bytes(Pubkey.from_string(pool))
    found = []
    for program, raw in records(meta['logMessages']):
        pump = program == PUMPSWAP and raw[:8] in (BUY, SELL) and raw[PUMP_POOL:PUMP_POOL + 32] == address
        curve = program == PUMPFUN and raw[:8] == TRADE and len(raw) >= 40 and curve_address(raw[8:40]) == address
        if pump or curve or (program == ORCA and raw[:8] == TRADED and raw[8:40] == address):
            found.append((program, raw))
    if len(found) != 1:
        raise NoPrice('There is not exactly one trade record for this pool.')
    decimals: dict[str, int] = {WSOL: 9}  # a pump.fun curve holds plain SOL, so SOL may have no token account here
    held: dict[str, int] = {}
    after: dict[str, int] = {}
    for name, balances in (('preTokenBalances', held), ('postTokenBalances', after)):
        for row in meta.get(name) or []:
            decimals[row['mint']] = int(row['uiTokenAmount']['decimals'])
            if row.get('owner') == pool:
                if row['mint'] in balances:
                    raise NoPrice('The pool has more than one account for the same token.')
                balances[row['mint']] = int(row['uiTokenAmount']['amount'])
    if paid == received or paid not in decimals or received not in decimals:
        raise NoPrice('The transaction does not show both tokens.')
    program, raw = found[0]
    with localcontext() as context:
        context.prec = PRECISION
        if program == PUMPSWAP:
            return _pump(raw, held, paid, received, decimals)
        if program == PUMPFUN:
            return _curve(raw, after, paid, received, decimals)
        return _orca(raw, paid, received, decimals)


def exact_price(tx: dict[str, Any], pool: str, paid: str, received: str) -> Decimal:
    """Tokens received for one token paid, just before the swap and before fees."""
    return read_fill(tx, pool, paid, received).price
