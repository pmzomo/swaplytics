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

The trader's limit (how much worse the price could get before the swap fails) is only used when the wallet's own
transaction called the pool's program. A router, such as Jupiter, checks its own limit and usually passes the pool one
that says nothing about the trader's: in the final test's sample, 151 of the 185 PumpSwap trades made through another
program had a limit of 98% or more, or exactly the amount traded. Of the 375 that called PumpSwap directly, 276 had a
real limit, such as 2% or 5%, and 98 had a limit of 98% or more: almost no protection. Every limit in the sample was
kept, which shows that these fields are read correctly.
"""
import base64
import binascii
import hashlib
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from decimal import Decimal, localcontext
from functools import lru_cache
from typing import Any, NamedTuple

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
PUMP_POOL = 120  # where the pool's address starts in a PumpSwap record. The trader's address follows it
SLACK = 2        # whole units that rounding can move an amount by
SAME = Decimal('1e-12')  # prices this close count as the same: rounding to whole units, never a trade

# pump.fun's trading instructions (idl/pump.json): the first 8 bytes name one, then come two numbers. What they mean:
#   max: (tokens wanted, most SOL to pay)          min: (SOL to spend, fewest tokens to get)
#   sell: (tokens sold, least SOL to get)
CURVE_LIMITS = {
    bytes([102, 6, 61, 18, 1, 218, 235, 234]): ('buy', 'max'),
    bytes([184, 23, 238, 97, 103, 197, 211, 61]): ('buy_v2', 'max'),
    bytes([7, 5, 29, 196, 245, 23, 101, 80]): ('buy_v3', 'max'),
    bytes([56, 252, 116, 8, 158, 223, 205, 95]): ('buy_exact_sol_in', 'min'),
    bytes([194, 171, 28, 70, 104, 77, 91, 47]): ('buy_exact_quote_in_v2', 'min'),
    bytes([225, 247, 80, 30, 213, 179, 132, 136]): ('buy_exact_quote_in_v3', 'min'),
    bytes([51, 230, 133, 164, 1, 127, 131, 173]): ('sell', 'sell'),
    bytes([93, 246, 130, 60, 231, 233, 64, 178]): ('sell_v2', 'sell'),
    bytes([28, 146, 222, 119, 38, 196, 105, 213]): ('sell_v3', 'sell'),
}
PUMP_MAX_IN = {'buy', 'buy_v2'}                                     # PumpSwap: tokens wanted, most to pay
PUMP_MIN_OUT = {'buy_exact_quote_in', 'buy_exact_quote_in_v2'}      # PumpSwap: amount to spend, fewest tokens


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
    # PumpSwap and pump.fun: True for buying the pool's token with its other one (usually SOL). Orca: True for paying
    # the pool's first token. It says how the pool's numbers turn into a price for this trader (see price_ratio).
    forward: bool = True
    # How much worse the swap could have gone and still gone through, as a share of what was paid (a buy with a most
    # to pay) or received. None unless the wallet called the pool's program itself, which then checked this limit.
    room: Decimal | None = None
    # What the trader fixed, for replaying other limits (see replay.py), in the pool's smallest units and before fees:
    # ('most', tokens wanted) for a buy with a most to pay, or ('least', the amount swapped) for an amount to spend or
    # to sell, with a least to receive. None whenever `room` is None.
    fixed: tuple[str, int] | None = None
    direct: bool = False  # the wallet's own transaction called the pool's program


@dataclass(frozen=True)
class Trade:
    """One trade in a pool, as its program recorded it: the pool's numbers before and after, and who traded."""
    program: str
    forward: bool
    before: tuple[int, ...]
    after: tuple[int, ...]
    trader: str | None  # PumpSwap and pump.fun records name the trader. Orca's do not


def _records(logs: Iterable[str]) -> Iterator[tuple[str, bytes, int]]:
    """(the program that wrote it, the record, how deep that program was running: 1 when the transaction called it).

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
                yield running[-1], base64.b64decode(line[14:], validate=True), len(running)
            except binascii.Error:  # a record in several parts, or not a record at all
                continue
        elif line == 'Log truncated':
            raise NoPrice('The transaction log is not complete.')


def records(logs: Iterable[str]) -> Iterator[tuple[str, bytes]]:
    """(the program that wrote it, the record), worked out from which programs were running at the time."""
    for program, raw, _depth in _records(logs):
        yield program, raw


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

    def text(self) -> str:
        size = self.number(4)
        if size > 64:
            raise NoPrice('The trade record cannot be read.')
        return self.take(size).decode('ascii', 'replace')

    @property
    def left(self) -> int:
        return len(self.raw) - self.at


def _whole(units: int, decimals: int) -> Decimal:
    return Decimal(units).scaleb(-decimals)


def _address(raw: bytes) -> str:
    return str(Pubkey.from_bytes(raw))


class _Pump(NamedTuple):
    """The parts of a PumpSwap record that we use. The protocol fee is read too, but only its rate is needed later."""
    buy: bool
    amount: int     # tokens bought, or tokens sold
    limit: int      # a buy's most to pay (or, for an amount to spend, that amount); a sale's least to receive
    base: int
    vault: int
    virtual: int
    first: int
    lp_bps: int
    lp_fee: int
    protocol_bps: int
    with_lp: int
    last: int
    trader: str
    minimum: int    # a buy's fewest tokens to receive
    name: str       # the instruction that was called. Sales do not record it

    @property
    def effective(self) -> int:
        return self.vault + self.virtual

    def states(self) -> tuple[tuple[int, int], tuple[int, int]]:
        """The pool's (tokens, quote) before and after this trade, as its price saw them."""
        before = (self.base, self.effective)
        if self.buy:
            return before, (self.base - self.amount, self.effective + self.with_lp)
        return before, (self.base + self.amount, self.effective - self.with_lp)


def _pump_numbers(raw: bytes) -> _Pump:
    buy = raw[:8] == BUY
    c = _Cursor(raw, 16)
    amount, limit = c.number(), c.number()
    c.take(16)                     # the trader's balances
    base, vault = c.number(), c.number()
    first, lp_bps, lp_fee, protocol_bps, _protocol_fee, with_lp, last = (c.number() for _ in range(7))
    c.take(32)                     # the pool
    trader = _address(c.take(32))
    c.take(32 * 5 + 16)            # five more addresses, then the coin creator's fee rate and fee
    minimum, name = 0, 'sell'
    if buy:
        c.take(1 + 8 * 4)          # volume tracking: one flag and four numbers
        minimum = c.number()
        name = c.text()
    virtual = 0
    for size in (8, 8, 8, 8):      # cashback and buyback fees, both added after the first version
        if c.left:
            c.take(size)
    if c.left:
        virtual = c.number(16, signed=True)
    return _Pump(buy, amount, limit, base, vault, virtual, first, lp_bps, lp_fee, protocol_bps, with_lp, last, trader,
                 minimum, name)


def _share_left(limit: int, actual: int, most: bool) -> Decimal | None:
    """How much worse an amount could have been before the limit stopped the swap, as a share of the actual amount.

    `most`: the limit is the most the trader would pay. Otherwise it is the least they would receive. A limit that was
    not kept means the record was not read the way we think, so there is no answer."""
    if actual <= 0 or limit < 0:
        return None
    room = Decimal(limit) / actual - 1 if most else 1 - Decimal(limit) / actual
    return room if room >= 0 else None


def _pump(r: _Pump, held: dict[str, int], paid: str, received: str, decimals: dict[str, int], direct: bool) -> Fill:
    base_mint, quote_mint = (received, paid) if r.buy else (paid, received)
    base, effective, amount = r.base, r.effective, r.amount
    if held != {base_mint: base, quote_mint: r.vault} or base <= 0 or effective <= 0 or amount <= 0:
        raise NoPrice('The trade record does not match the pool\'s balances.')
    room: Decimal | None = None
    fixed: tuple[str, int] | None = None
    if r.buy:
        # Which field holds the total paid depends on the instruction, so find it from the pool fee.
        cost_quote = r.with_lp - r.lp_fee
        if cost_quote not in (r.first, r.last) or cost_quote <= 0:
            raise NoPrice('The trade record\'s amounts cannot be used.')
        total = r.last if r.first == cost_quote else r.first
        if not total >= r.with_lp >= cost_quote:
            raise NoPrice('The trade record\'s amounts cannot be used.')

        def worked_out(quote: int) -> int:
            return base * quote // (effective + quote)
        if not worked_out(cost_quote - SLACK) - 1 <= amount <= worked_out(cost_quote + SLACK) + 1:
            raise NoPrice('The trade record does not agree with the amounts traded.')
        units = (total, cost_quote, amount, amount)
        listed = (r.with_lp, amount)
        price, after = Decimal(base) / effective, Decimal(base - amount) / (effective + r.with_lp)
        if direct and r.name in PUMP_MAX_IN:
            room, fixed = _share_left(r.limit, total, most=True), ('most', amount)
        elif direct and r.name in PUMP_MIN_OUT:
            room, fixed = _share_left(r.minimum, amount, most=False), ('least', cost_quote)
    else:
        gross, out = r.first, r.last
        if r.with_lp != gross - r.lp_fee or not 0 < out <= r.with_lp:
            raise NoPrice('The trade record\'s amounts cannot be used.')

        def worked_out(tokens: int) -> int:
            return effective * tokens // (base + tokens)
        if not worked_out(amount - SLACK) - 1 <= gross <= worked_out(amount + SLACK) + 1:
            raise NoPrice('The trade record does not agree with the amounts traded.')
        units = (amount, amount, gross, out)
        listed = (amount, out)
        price, after = Decimal(effective) / base, Decimal(effective - r.with_lp) / (base + amount)
        if direct:
            room, fixed = _share_left(r.limit, out, most=False), ('least', amount)
    if not 0 <= r.lp_bps <= 10_000 or not 0 <= r.protocol_bps <= 10_000:
        raise NoPrice('The trade record\'s fees cannot be used.')
    before_state, after_state = r.states()
    return _fill('PumpSwap', price, after, units, listed, paid, received, decimals, before_state, after_state,
                 forward=r.buy, room=room, fixed=fixed, direct=direct)


@lru_cache(maxsize=4096)
def curve_address(mint: bytes) -> bytes:
    """The address of a token's pump.fun launch curve. Only pump.fun can create an account at this address."""
    return bytes(Pubkey.find_program_address([b'bonding-curve', mint], Pubkey.from_string(PUMPFUN))[0])


def _curve_numbers(raw: bytes) -> dict[str, Any]:
    """The parts of a pump.fun TradeEvent that we use. Newer records add fields at the end, so later ones may be
    missing, and fields after the last one we know are allowed."""
    c = _Cursor(raw, 8)
    found: dict[str, Any] = {'mint': c.take(32), 'sol': c.number(), 'tokens': c.number(), 'buy': c.number(1)}
    found['trader'] = _address(c.take(32))
    c.take(8)  # timestamp
    for name in ('vsol', 'vtok', 'rsol', 'rtok'):
        found[name] = c.number()
    c.take(32)  # fee recipient
    found['fee_bps'], found['fee'] = c.number(), c.number()
    c.take(32)  # creator
    found['creator_bps'], found['creator_fee'] = c.number(), c.number()
    c.take(1 + 8 * 4)  # volume tracking
    found['name'] = c.text()  # the instruction's name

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


def _curve_states(n: dict[str, Any]) -> tuple[tuple[int, int], tuple[int, int]]:
    """The curve's virtual (tokens, SOL) before and after the trade. The record gives them after it."""
    sol, tokens, sol_after, tokens_after = n['sol'], n['tokens'], n['vsol'], n['vtok']
    if n['buy']:
        return (tokens_after + tokens, sol_after - sol), (tokens_after, sol_after)
    return (tokens_after - tokens, sol_after + sol), (tokens_after, sol_after)


ALPHABET = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'


def base58(text: str) -> bytes:
    """Solana's text form of bytes, turned back into bytes."""
    if not isinstance(text, str) or len(text) > 2000 or any(c not in ALPHABET for c in text):
        raise NoPrice('An instruction cannot be read.')
    number = 0
    for character in text:
        number = number * 58 + ALPHABET.index(character)
    body = number.to_bytes((number.bit_length() + 7) // 8, 'big') if number else b''
    return bytes(len(text) - len(text.lstrip('1'))) + body


def _curve_limit(tx: dict[str, Any]) -> tuple[str, str, int, int] | None:
    """The one pump.fun trading instruction that the transaction itself called: (name, kind, first, second)."""
    found = []
    for item in tx['transaction']['message']['instructions']:
        if item.get('programId') != PUMPFUN or not isinstance(item.get('data'), str):
            continue
        data = base58(item['data'])
        if data[:8] in CURVE_LIMITS and len(data) >= 24:
            name, kind = CURVE_LIMITS[data[:8]]
            found.append((name, kind, int.from_bytes(data[8:16], 'little'), int.from_bytes(data[16:24], 'little')))
    return found[0] if len(found) == 1 else None


def _curve(raw: bytes, after: dict[str, int], paid: str, received: str, decimals: dict[str, int],
           limit: tuple[str, str, int, int] | None, direct: bool = False) -> Fill:
    n = _curve_numbers(raw)
    mint = str(Pubkey.from_bytes(n['mint']))
    if n['quote'] not in (bytes(32), bytes(Pubkey.from_string(WSOL))):
        raise NoPrice('This pump.fun curve is priced in a token other than SOL, which we cannot read yet.')
    if n['cashback'] or n['quote_fee'] or n['block0']:
        raise NoPrice('The trade record has a fee or refund that we cannot read yet.')
    buy = n['buy']
    if buy > 1 or (paid, received) != ((WSOL, mint) if buy else (mint, WSOL)):
        raise NoPrice('The trade record is for a swap in the other direction.')
    sol, tokens = n['sol'], n['tokens']
    (tokens_before, sol_before), (tokens_after, sol_after) = _curve_states(n)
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
    room: Decimal | None = None
    fixed: tuple[str, int] | None = None
    if limit is not None and limit[0] == n['name']:  # the instruction must be the one this record came from
        _name, kind, first, second = limit
        if kind == 'max' and buy and first == tokens:
            room, fixed = _share_left(second, sol + fees, most=True), ('most', tokens)
        elif kind == 'min' and buy and first == sol + fees:
            room, fixed = _share_left(second, tokens, most=False), ('least', sol)
        elif kind == 'sell' and not buy and first == tokens:
            room, fixed = _share_left(second, sol - fees, most=False), ('least', tokens)
    return _fill('pump.fun', price, later_price, units, listed, paid, received, decimals,
                 (tokens_before, sol_before), (tokens_after, sol_after), forward=bool(buy), room=room, fixed=fixed,
                 direct=direct)


def _orca(raw: bytes, paid: str, received: str, decimals: dict[str, int], direct: bool = False) -> Fill:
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
                 (before_root,), (after_root,), forward=direction == 1, direct=direct)


def _fill(program: str, price: Decimal, after: Decimal, units: tuple[int, int, int, int],
          listed: tuple[int, int], paid: str, received: str, decimals: dict[str, int],
          state_before: tuple[int, ...], state_after: tuple[int, ...], *, forward: bool,
          room: Decimal | None = None, fixed: tuple[str, int] | None = None, direct: bool = False) -> Fill:
    """Turn smallest units into whole tokens."""
    given, traded, gross, out = units
    scale = decimals[paid] - decimals[received]
    return Fill(program, price.scaleb(scale), after.scaleb(scale),
                _whole(given, decimals[paid]), _whole(traded, decimals[paid]),
                _whole(gross, decimals[received]), _whole(out, decimals[received]),
                (_whole(listed[0], decimals[paid]), _whole(listed[1], decimals[received])),
                Decimal(SLACK) / traded + Decimal(SLACK) / gross, state_before, state_after, forward, room,
                fixed if room is not None else None, direct)


def trades_in(tx: dict[str, Any], pool: str) -> list[Trade]:
    """Every trade this transaction made in `pool`, in order, as the pool's programs recorded them."""
    meta = tx.get('meta') or {}
    if meta.get('err') is not None:
        return []  # a failed transaction changes nothing
    logs = meta.get('logMessages')
    if logs is None:
        raise NoPrice('The transaction log is missing.')
    address = bytes(Pubkey.from_string(pool))
    found = []
    for program, raw, _depth in _records(logs):
        if program == PUMPSWAP and raw[:8] in (BUY, SELL) and raw[PUMP_POOL:PUMP_POOL + 32] == address:
            r = _pump_numbers(raw)
            found.append(Trade('PumpSwap', r.buy, *r.states(), r.trader))
        elif program == ORCA and raw[:8] == TRADED and raw[8:40] == address:
            c = _Cursor(raw, 40)
            direction = c.number(1)
            found.append(Trade('Orca', direction == 1, (c.number(16),), (c.number(16),), None))
        elif program == PUMPFUN and raw[:8] == TRADE and len(raw) >= 40 and curve_address(raw[8:40]) == address:
            n = _curve_numbers(raw)
            found.append(Trade('pump.fun', n['buy'] == 1, *_curve_states(n), n['trader']))
    return found


def price_ratio(program: str, forward: bool, a: tuple[int, ...], b: tuple[int, ...]) -> Decimal:
    """The price at pool state `a` divided by the price at state `b`, for a trader going `forward`.

    The price is what the trader gets for each token paid, so above 1 means `a` was better for them. PumpSwap and
    pump.fun states are (tokens, quote); Orca's is the square root of its price, of the second token in the first."""
    with localcontext() as context:
        context.prec = PRECISION
        orca = (Decimal(a[0]) / b[0]) ** 2 if program == 'Orca' else None
        ratio = orca if orca is not None else (Decimal(a[0]) * b[1]) / (Decimal(a[1]) * b[0])
        return ratio if forward else 1 / ratio


def state_after(tx: dict[str, Any], pool: str) -> tuple[int, ...] | None:
    """The pool's numbers just after the last trade this transaction made in it, or None if it made none.

    Used by the final test, to check one transaction's "before" against the previous transaction's "after". A
    transaction without a log counts as making no trade here, as it always has for that test.
    """
    if (tx.get('meta') or {}).get('logMessages') is None:
        return None
    found = trades_in(tx, pool)
    return found[-1].after if found else None


def read_fill(tx: dict[str, Any], pool: str, paid: str, received: str) -> Fill:
    """What happened in `pool` when this transaction swapped `paid` for `received`."""
    meta = tx.get('meta') or {}
    if meta.get('err') is not None or not meta.get('logMessages'):
        raise NoPrice('The transaction log is missing.')
    address = bytes(Pubkey.from_string(pool))
    found = []
    for program, raw, depth in _records(meta['logMessages']):
        pump = program == PUMPSWAP and raw[:8] in (BUY, SELL) and raw[PUMP_POOL:PUMP_POOL + 32] == address
        curve = program == PUMPFUN and raw[:8] == TRADE and len(raw) >= 40 and curve_address(raw[8:40]) == address
        if pump or curve or (program == ORCA and raw[:8] == TRADED and raw[8:40] == address):
            found.append((program, raw, depth))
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
    program, raw, depth = found[0]
    direct = depth == 1  # the wallet's transaction called the pool's program itself, so that program checked its limit
    with localcontext() as context:
        context.prec = PRECISION
        if program == PUMPSWAP:
            return _pump(_pump_numbers(raw), held, paid, received, decimals, direct)
        if program == PUMPFUN:
            limit = _curve_limit(tx) if direct and 'transaction' in tx else None
            return _curve(raw, after, paid, received, decimals, limit, direct)
        return _orca(raw, paid, received, decimals, direct)


def exact_price(tx: dict[str, Any], pool: str, paid: str, received: str) -> Decimal:
    """Tokens received for one token paid, just before the swap and before fees."""
    return read_fill(tx, pool, paid, received).price
