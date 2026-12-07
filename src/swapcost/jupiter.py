"""Jupiter routes: the limit a routed swap really had, and what the route really delivered, from Solana alone.

A swap through Jupiter calls Jupiter's program once. That instruction carries Jupiter's own quote for the whole route
(quoted_out_amount) and the trader's limit (slippage_bps). Jupiter runs every pool in the route, then checks one thing:
that the route delivered at least the quote less the limit. If not, it fails with error 6001, "Slippage tolerance
exceeded", and nothing is traded.

So a tighter limit would not have changed what the route did, only that last check. Replaying a routed swap needs no
guess about when the app checked the price, and no pool math: the quote is in the instruction, and what the route
delivered is in Jupiter's own records of each trade (SwapEvent or SwapsEvent). This works for any route Jupiter took,
split or not, through any pools. It does not say that Jupiter would have chosen the same route with another limit, or
that another route would have been cheaper.

The layouts come from Jupiter v6's IDL, which its program publishes on Solana (docs/idl/jupiter.json has the parts we
use). The older instructions put the amounts last, the newer "v2" ones first, so the route plan in between never needs
to be read. What we found on 90 real routed swaps, before writing this module:
- Jupiter's events add up to what the destination account received in every swap where nothing else touched that
  account, except when Jupiter took its platform fee: then the account got the events' total less the fee, rounded down.
- An app can set a platform fee without Jupiter charging it (no fee account). When it is charged, Jupiter's
  instruction transfers exactly that amount from the account that collected the route's output to the fee account
  (FEE_PAID), so we look for that transfer between those two accounts. A transfer of the same size between other
  accounts is not the fee.
- Every swap delivered at least the quote less its limit, with the fee taken off when it was charged.
Exact-out routes (a fixed amount to receive) and transactions that call Jupiter more than once are not replayed yet.
"""
import base64
import binascii
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from solders.pubkey import Pubkey

from .exact import base58

PROGRAM = 'JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4'
EVENT_CPI = bytes.fromhex('e445a52e51cb9a1d')  # Anchor's prefix for an event that a program sends to itself
SWAP_EVENT = bytes([64, 198, 205, 232, 38, 8, 113, 226])
SWAPS_EVENT = bytes([152, 47, 78, 235, 192, 96, 110, 106])

# discriminator: (name, where the amounts are). 'last' = amounts, then slippage (u16) and platform fee (u8), at the
# end; 'ledger' = the same without the amount in; 'first' = amount in, quote, slippage, fee and positive slippage
# (u16 each) right after the discriminator; 'first_id' = the same after a one byte id.
ROUTES = {
    bytes([229, 23, 203, 151, 122, 227, 173, 42]): ('route', 'last'),
    bytes([193, 32, 155, 51, 65, 214, 156, 129]): ('shared_accounts_route', 'last'),
    bytes([150, 86, 71, 116, 167, 93, 14, 104]): ('route_with_token_ledger', 'ledger'),
    bytes([230, 121, 143, 80, 119, 159, 106, 170]): ('shared_accounts_route_with_token_ledger', 'ledger'),
    bytes([187, 100, 250, 204, 49, 196, 175, 20]): ('route_v2', 'first'),
    bytes([209, 152, 83, 147, 124, 254, 216, 233]): ('shared_accounts_route_v2', 'first_id'),
    bytes([160, 117, 44, 52, 220, 77, 81, 64]): ('route_with_attestation', 'first'),
    bytes([37, 46, 249, 126, 201, 162, 56, 202]): ('shared_accounts_route_with_attestation', 'first_id'),
}
EXACT_OUT = {
    bytes([208, 51, 239, 151, 123, 43, 237, 92]), bytes([176, 209, 105, 168, 154, 125, 69, 62]),
    bytes([157, 138, 184, 82, 21, 244, 243, 36]), bytes([53, 96, 229, 202, 216, 187, 250, 24]),
}
# Where each instruction names its accounts (from the IDL): the trader, and the token received.
AUTHORITY = {'route': 1, 'route_with_token_ledger': 1, 'shared_accounts_route': 2,
             'shared_accounts_route_with_token_ledger': 2, 'route_v2': 0, 'route_with_attestation': 0,
             'shared_accounts_route_v2': 1, 'shared_accounts_route_with_attestation': 1}
DESTINATION_MINT = {'route': 5, 'route_with_token_ledger': 5, 'shared_accounts_route': 8,
                    'shared_accounts_route_with_token_ledger': 8, 'route_v2': 4, 'route_with_attestation': 4,
                    'shared_accounts_route_v2': 7, 'shared_accounts_route_with_attestation': 7}
# The platform fee: (where the fee account is, where the fee is paid from). The newer "v2" instructions pass the fee
# account right after their named accounts, and pay the fee from the account that collected the route's output: the
# trader's own (route_v2) or Jupiter's (the shared accounts ones). All 33 real swaps in our sample that paid a fee did
# exactly this, and none of the 38 that set a fee without paying it had such a transfer. The older instructions name a
# platform_fee_account, but no swap in our sample paid one, so a fee set in one of them is not replayed.
FEE_PAID = {'route_v2': (10, 2), 'route_with_attestation': (10, 2),
            'shared_accounts_route_v2': (12, 4), 'shared_accounts_route_with_attestation': (12, 4)}

REASONS = {
    'jupiter_several': 'This transaction called Jupiter more than once, so we cannot tell which limit was checked.',
    'jupiter_not_yours': 'Another wallet or program ran this Jupiter route, so its limit may not be yours.',
    'jupiter_exact_out': 'Your swap asked Jupiter for an exact amount to receive. We do not replay those yet.',
    'jupiter_unknown': 'Your swap used a Jupiter instruction we cannot read yet.',
    'jupiter_no_events': 'Jupiter\'s records of the route\'s trades were not in the transaction.',
    'jupiter_mismatch': 'What the route delivered and Jupiter\'s limit did not fit together, so we do not replay it.',
    'jupiter_other_tokens': 'The Jupiter route in this transaction traded other tokens than this swap, so its limit is '
                            'not this swap\'s.',
    'jupiter_fee_unchecked': "Your swap's Jupiter instruction sets a platform fee in a way we cannot check yet, so we "
                             'do not know exactly what Jupiter compared with its quote.',
}


@dataclass(frozen=True)
class Leg:
    amm: str            # the trading program Jupiter called for this part of the route
    paid: str
    paid_amount: int
    received: str
    received_amount: int


@dataclass(frozen=True)
class Route:
    name: str               # the Jupiter instruction
    quoted: int             # Jupiter's quote for the whole route, in the token received's smallest units
    delivered: int          # what the route delivered, as Jupiter checks it: less its platform fee, if charged
    slippage_bps: int       # the trader's limit, in hundredths of a percent
    fee_bps: int
    fee_charged: bool
    legs: tuple[Leg, ...]
    received: str = ''      # the token the route ends in, as its instruction names it
    positive_bps: int = 0   # the share of anything above the quote that Jupiter may keep (newer instructions only)

    @property
    def split(self) -> bool:
        """Whether the route split the amount between pools, rather than going through them one after another."""
        starts = [leg.paid for leg in self.legs]
        return len(set(starts)) != len(starts)

    @property
    def needed(self) -> Decimal:
        """The smallest limit that lets this swap through: how far below the quote it delivered. Below 0: above."""
        return 1 - Decimal(self.delivered) / Decimal(self.quoted)

    def passes(self, bps: int) -> bool:
        """Jupiter's own check, with a limit of `bps` hundredths of a percent."""
        return self.delivered >= self.quoted * (10_000 - bps) // 10_000


def _u64(data: bytes, at: int) -> int:
    return int.from_bytes(data[at:at + 8], 'little')


def _u16(data: bytes, at: int) -> int:
    return int.from_bytes(data[at:at + 2], 'little')


def _amounts(data: bytes, layout: str) -> tuple[int, int, int, int]:
    """(quote, slippage in bps, platform fee in bps, positive slippage in bps)."""
    if layout in ('first', 'first_id'):
        at = 9 if layout == 'first_id' else 8
        if len(data) < at + 22:
            raise ValueError('too short')
        return _u64(data, at + 8), _u16(data, at + 16), _u16(data, at + 18), _u16(data, at + 20)
    if len(data) < 8 + (19 if layout == 'last' else 11):
        raise ValueError('too short')
    return _u64(data, len(data) - 11), _u16(data, len(data) - 3), data[-1], 0


def _key(raw: bytes) -> str:
    return str(Pubkey.from_bytes(raw))


def _legs(tx: dict[str, Any], index: int, only_route: bool) -> list[Leg]:
    """Jupiter's records of each trade in the route: sent to itself (newer) or written to the log (older)."""
    raw = []
    for group in (tx.get('meta') or {}).get('innerInstructions') or []:
        if group.get('index') != index:
            continue
        for inner in group.get('instructions') or []:
            if inner.get('programId') == PROGRAM and isinstance(inner.get('data'), str):
                data = base58(inner['data'])
                if data[:8] == EVENT_CPI:
                    raw.append(data[8:])
    if not raw and only_route:
        for line in (tx.get('meta') or {}).get('logMessages') or []:
            if line.startswith('Program data: '):
                try:
                    raw.append(base64.b64decode(line[14:], validate=True))
                except (binascii.Error, ValueError):
                    continue  # another program's record that is not base64: not one of Jupiter's
    legs = []
    for event in raw:
        body = event[8:]
        if event[:8] == SWAP_EVENT and len(body) >= 112:
            legs.append(Leg(_key(body[:32]), _key(body[32:64]), _u64(body, 64), _key(body[72:104]), _u64(body, 104)))
        elif event[:8] == SWAPS_EVENT and len(body) >= 4:
            count = int.from_bytes(body[:4], 'little')
            if len(body) < 4 + 112 * count:
                raise ValueError('short event')
            for k in range(count):
                item = body[4 + 112 * k:4 + 112 * (k + 1)]
                legs.append(Leg(_key(item[80:112]), _key(item[:32]), _u64(item, 32), _key(item[40:72]),
                                _u64(item, 72)))
    return legs


def _fee_charged(tx: dict[str, Any], index: int, amount: int, mint: str, fee_account: str,
                 paid_from: str) -> bool | None:
    """Whether Jupiter's instruction paid exactly this platform fee: a transfer of `amount`, in the token received,
    from the account that collected the route's output to the fee account. A transfer of the same size between other
    accounts is not the fee. None: those two accounts exchanged another amount, so we cannot tell."""
    other = False
    for group in (tx.get('meta') or {}).get('innerInstructions') or []:
        if group.get('index') != index:
            continue
        for inner in group.get('instructions') or []:
            parsed = inner.get('parsed')
            if not isinstance(parsed, dict) or parsed.get('type') not in ('transfer', 'transferChecked'):
                continue
            info = parsed.get('info') or {}
            if info.get('source') != paid_from or info.get('destination') != fee_account:
                continue
            value = info.get('amount') or (info.get('tokenAmount') or {}).get('amount')
            if value is not None and str(value).isdigit() and int(value) == amount and info.get('mint', mint) == mint:
                return True
            other = True
    return None if other else False


def read_route(tx: dict[str, Any], wallet: str) -> Route | str | None:
    """The Jupiter route that the wallet's own transaction called. None: it did not call Jupiter itself. A string:
    the reason it cannot be replayed (a key of REASONS)."""
    instructions = tx['transaction']['message']['instructions']
    calls = [(i, item) for i, item in enumerate(instructions) if item.get('programId') == PROGRAM]
    routes = []
    for i, item in calls:
        if not isinstance(item.get('data'), str):
            return 'jupiter_unknown'
        data = base58(item['data'])
        if data[:8] in EXACT_OUT:
            return 'jupiter_exact_out'
        if data[:8] in ROUTES:
            routes.append((i, item, data))
    if not calls:
        return None
    if len(routes) != 1:
        return 'jupiter_several' if len(routes) > 1 else 'jupiter_unknown'
    index, item, data = routes[0]
    name, layout = ROUTES[data[:8]]
    accounts = item.get('accounts') or []
    try:
        quoted, slippage, fee, positive = _amounts(data, layout)
        trader, out_mint = accounts[AUTHORITY[name]], accounts[DESTINATION_MINT[name]]
    except (ValueError, IndexError):
        return 'jupiter_unknown'
    if trader != wallet:
        return 'jupiter_not_yours'
    try:
        legs = _legs(tx, index, only_route=len(calls) == 1)
    except ValueError:
        return 'jupiter_no_events'
    delivered = sum(leg.received_amount for leg in legs if leg.received == out_mint and leg.paid != out_mint)
    if not legs or not delivered or not quoted or slippage > 10_000:
        return 'jupiter_no_events' if not legs or not delivered else 'jupiter_unknown'
    charged = False
    cut = delivered * fee // 10_000
    if cut:
        if name not in FEE_PAID:
            return 'jupiter_fee_unchecked'
        slot, source = FEE_PAID[name]
        if len(accounts) > slot:  # with no fee account, no fee can be paid
            found = _fee_charged(tx, index, cut, out_mint, accounts[slot], accounts[source])
            if found is None:
                return 'jupiter_fee_unchecked'
            charged = found
        delivered -= cut if charged else 0
    route = Route(name, quoted, delivered, slippage, fee, charged, tuple(legs), out_mint, positive)
    if not route.passes(slippage):
        return 'jupiter_mismatch'  # the swap went through, so it must have passed its own limit: we misread it
    return route


__all__ = ['PROGRAM', 'REASONS', 'Leg', 'Route', 'read_route']
