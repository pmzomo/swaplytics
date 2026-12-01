"""Work out what a wallet really paid and received in one transaction.

Amounts are the change over the whole transaction, so a route through several pools is never counted twice.

SOL is the hard part. A swap can also pay a network fee and a tip, lock a deposit in a new token account, or use a
wrapped SOL account that exists only during the transaction. We add up the SOL in the wallet and in every token account
it owns. Its own deposits and wrapped SOL then stay inside that total. Only the fee, tips, separate transfers and
deposits for other accounts need adding back. If anything else could change the SOL amount, we do not measure the swap.

This finds transactions that look like swaps. A private sale can look the same, so another source must confirm that each
one really was a trade.
"""
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from chainkit.constants import TOKEN_PROGRAM

SOL = 'So11111111111111111111111111111111111111112'  # SOL and wrapped SOL count as the same asset
SOL_DECIMALS = 9
SYSTEM_PROGRAM = '11111111111111111111111111111111'

# From https://docs.jito.wtf/lowlatencytxnsend/ (all eight were also found on Solana on 1 December 2026).
TIP_ACCOUNTS = frozenset({
    '3AVi9Tg9Uo68tJfuvoKvqKNWKkC5wPdSSdeBnizKZ6jT', '96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5',
    'ADaUMid9yfUytqMBgopwjb2DTLSokTSzL1zt6iGPaS49', 'ADuUkR4vqLUMWXxW9gh6D6L8pMSawimctcNZ5pGwDcEt',
    'Cw8CFyM9FkoMi7K7Crf6HNQqf4uEMzpKw6QNghXLvLkY', 'DfXygSm4jCyNCybVYYK6DwvWqjKee8pbDmJGcLWNDXjh',
    'DttWaMuVvTiduZRnguLF7jNxTgiMBZ1hyAumKUiL2KRL', 'HFqU5x63VTqvQss8hp11i4wVV8bD44PvwucfZ2bU7gRe'})

TOKEN_TRANSFERS = {'transfer', 'transferChecked', 'transferCheckedWithFee'}
MADE_OR_DESTROYED = {'mintTo', 'mintToChecked', 'burn', 'burnChecked'}

FAILED = 'failed'
NOT_A_SWAP = 'not_a_swap'
REASONS = {
    FAILED: 'This transaction failed, so nothing was swapped. The network fee was still charged.',
    NOT_A_SWAP: 'This is not a swap.',
    'incomplete': 'Solana did not send all the details we need.',
    'not_signed': 'This wallet did not sign the transaction. It may be a scheduled or limit order.',
    'many_assets': 'More than two assets changed, so we cannot read it as one swap.',
    'sol_too': 'Two tokens were swapped, but SOL moved as well, so we cannot tell what was part of the swap.',
    'not_divisible': 'One side cannot be divided, so it may be an NFT.',
    'made_or_destroyed': 'Tokens were created or destroyed, so this may be staking or adding money to a pool.',
    'token_fee': 'One of the tokens charged its own transfer fee.',
    'account_opened_or_closed': 'Another account was opened or closed, so we cannot tell how much SOL was swapped.',
    'owner_changed': 'A token account changed owner.',
    'deposit_moved': 'An account deposit was paid by one wallet and returned to another, so we cannot tell how '
                     'much SOL was swapped.',
    'separate_transfer': 'Money was also sent to or from this wallet separately, so we cannot tell what was part '
                         'of the swap.',
}


@dataclass(frozen=True)
class Swap:
    signature: str
    slot: int
    time: int
    paid_mint: str
    paid: Decimal
    received_mint: str
    received: Decimal
    network_fee: Decimal   # in SOL, including any priority fee. Zero if someone else paid it
    tip: Decimal           # in SOL, sent by this wallet to one of Jito's tip accounts
    deposits: Decimal      # in SOL, for new accounts that stay open but are not this wallet's. It may not come back
    sent_apart: Decimal    # in SOL, sent to others outside the swap. It may be an app's fee, but we cannot be sure
    mints_2022: tuple[str, ...]  # check these for a transfer fee before measuring the cost


@dataclass(frozen=True)
class NotMeasured:
    signature: str
    time: int | None
    reason: str
    network_fee: Decimal

    @property
    def message(self) -> str:
        return REASONS[self.reason]


def instructions(tx: dict[str, Any]) -> Iterator[tuple[dict[str, Any], bool]]:
    """Every instruction, and whether it is a main one (True) or was run by another program (False)."""
    for item in tx['transaction']['message']['instructions']:
        yield item, True
    for group in tx['meta']['innerInstructions']:
        for item in group['instructions']:
            yield item, False


def _parsed(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    parsed = item.get('parsed')
    if not isinstance(parsed, dict) or not isinstance(parsed.get('info'), dict):
        return '', {}
    return str(parsed.get('type', '')), parsed['info']


def read_swap(tx: dict[str, Any], wallet: str) -> Swap | NotMeasured:
    """`tx` is a finalized transaction from getTransaction, in the jsonParsed format."""
    meta = tx.get('meta') or {}
    message = tx['transaction']['message']
    signature = tx['transaction']['signatures'][0]
    keys = [key['pubkey'] for key in message['accountKeys']]
    signers = {key['pubkey'] for key in message['accountKeys'] if key.get('signer')}
    before, after = meta.get('preBalances') or [], meta.get('postBalances') or []
    fee = int(meta.get('fee') or 0) if keys and keys[0] == wallet else 0

    def no(reason: str) -> NotMeasured:
        return NotMeasured(signature, tx.get('blockTime'), reason, Decimal(fee).scaleb(-SOL_DECIMALS))

    if meta.get('err') is not None:
        return no(FAILED)
    if not tx.get('blockTime') or not keys or not len(keys) == len(before) == len(after) or any(
            meta.get(name) is None for name in ('fee', 'innerInstructions', 'preTokenBalances', 'postTokenBalances')):
        return no('incomplete')

    # Tokens, apart from wrapped SOL, which is already part of the SOL total below.
    owners: dict[int, dict[str, str | None]] = defaultdict(dict)
    change: dict[str, int] = defaultdict(int)
    decimals, programs, mints = {SOL: SOL_DECIMALS}, {}, {}
    for name, sign in (('preTokenBalances', -1), ('postTokenBalances', 1)):
        for row in meta[name]:
            owners[row['accountIndex']][name] = row.get('owner')
            if row.get('owner') is None:
                return no('incomplete')
            mints[keys[row['accountIndex']]] = row['mint']
            if row['owner'] == wallet and row['mint'] != SOL:
                change[row['mint']] += sign * int(row['uiTokenAmount']['amount'])
                decimals[row['mint']] = int(row['uiTokenAmount']['decimals'])
                programs[row['mint']] = row.get('programId')
    if any(len(set(seen.values())) > 1 and wallet in seen.values() for seen in owners.values()):
        return no('owner_changed')

    # SOL, in the wallet and in all of its token accounts.
    mine = {keys.index(wallet)} if wallet in keys else set()
    mine |= {index for index, seen in owners.items() if wallet in seen.values()}
    my_accounts = {keys[index] for index in mine}
    lamports = {key: int(after[i]) - int(before[i]) for i, key in enumerate(keys)}
    tip, sent, apart = 0, defaultdict(int), 0
    made_or_destroyed, token_fee, separate = set(), False, False
    paid_to_open: dict[str, int] = {}
    opened: dict[str, bool] = {}  # {account: whether this wallet paid the deposit}
    closed: dict[str, bool] = {}  # {account: whether this wallet got the deposit}
    for item, main in instructions(tx):
        kind, info = _parsed(item)
        from_me, to_me = info.get('source') in my_accounts, info.get('destination') in my_accounts
        if item.get('programId') == SYSTEM_PROGRAM:
            if kind in {'createAccount', 'createAccountWithSeed'}:
                opened[info['newAccount']] = from_me
                if from_me and info['newAccount'] not in my_accounts:
                    paid_to_open[info['newAccount']] = int(info['lamports'])
            elif kind in {'transfer', 'transferWithSeed'} and from_me and not to_me:
                if info['destination'] in TIP_ACCOUNTS:
                    tip += int(info['lamports'])
                elif main:
                    sent[info['destination']] += int(info['lamports'])
            elif kind in {'transfer', 'transferWithSeed'} and to_me and not from_me:
                separate = separate or main
            continue
        if kind in TOKEN_TRANSFERS:
            separate = separate or (main and from_me != to_me)
            token_fee = token_fee or (kind == 'transferCheckedWithFee' and info.get('mint') in change)
        elif kind in MADE_OR_DESTROYED:
            made_or_destroyed.add(info.get('mint'))
        elif kind == 'closeAccount':
            closed[info['account']] = to_me
    for account, amount in sent.items():
        # A temporary wrapped SOL account is empty again at the end, so that money was not sent to anyone.
        if lamports.get(account, 0) >= amount:
            apart += amount
        elif lamports.get(account, 0) != 0 and int(after[keys.index(account)]) != 0:
            return no('account_opened_or_closed')
    # A deposit for an account that stays open. The account must be new and hold exactly that deposit.
    kept = {account: amount for account, amount in paid_to_open.items() if account in lamports
            and int(before[keys.index(account)]) == 0 and int(after[keys.index(account)]) == amount > 0}
    deposits = sum(kept.values())
    change[SOL] = sum(int(after[i]) - int(before[i]) for i in mine) + fee + tip + apart + deposits

    paid = {mint: -amount for mint, amount in change.items() if amount < 0}
    received = {mint: amount for mint, amount in change.items() if amount > 0}
    if not paid or not received:
        return no(NOT_A_SWAP)
    # Whoever paid a deposit must also be the one who keeps it, or gets it back.
    for account in {*opened, *closed} - set(kept) if change[SOL] else ():
        owned = account in my_accounts
        payer = opened.get(account, owned)
        keeper = closed.get(account, owned) if account in lamports and int(after[keys.index(account)]) == 0 else owned
        if payer != keeper:
            return no('deposit_moved')
    if wallet not in signers:
        return no('not_signed')
    if len(paid) != 1 or len(received) != 1:
        tokens = [mint for mint in (*paid, *received) if mint != SOL]
        one_each = len(set(paid) - {SOL}) == len(set(received) - {SOL}) == 1
        return no('sol_too' if SOL in {**paid, **received} and one_each and len(tokens) == 2 else 'many_assets')
    [(paid_mint, paid_amount)], [(received_mint, received_amount)] = paid.items(), received.items()
    if 0 in (decimals[paid_mint], decimals[received_mint]):
        return no('not_divisible')
    if made_or_destroyed & {paid_mint, received_mint, None}:
        return no('made_or_destroyed')
    if token_fee:
        return no('token_fee')
    if separate:
        return no('separate_transfer')
    if SOL in (paid_mint, received_mint) and any(
            (int(before[i]) == 0) != (int(after[i]) == 0) and i not in mine and key not in kept
            and lamports[key] != sent.get(key)
            for i, key in enumerate(keys)):
        return no('account_opened_or_closed')

    def sol(amount: int) -> Decimal:
        return Decimal(amount).scaleb(-SOL_DECIMALS)

    return Swap(signature, int(tx['slot']), int(tx['blockTime']),
                paid_mint, Decimal(paid_amount).scaleb(-decimals[paid_mint]),
                received_mint, Decimal(received_amount).scaleb(-decimals[received_mint]),
                sol(fee), sol(tip), sol(deposits), sol(apart),
                tuple(sorted(mint for mint in (paid_mint, received_mint)
                             if mint != SOL and programs.get(mint) != TOKEN_PROGRAM)))


def charges_transfer_fee(mint_account: dict[str, Any] | None) -> bool:
    """Whether a Token-2022 mint charges a transfer fee. If we cannot tell, the answer is yes, so it is not measured."""
    try:
        extensions = mint_account['data']['parsed']['info'].get('extensions') or []  # type: ignore[index]
        for item in extensions:
            if item['extension'] == 'transferFeeConfig':
                fees = item['state']['olderTransferFee'], item['state']['newerTransferFee']
                return any(int(fee['transferFeeBasisPoints']) > 0 for fee in fees)
    except (KeyError, TypeError, ValueError, AttributeError):
        return True
    return False
