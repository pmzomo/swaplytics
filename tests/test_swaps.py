"""Worked examples. Every expected amount was worked out by hand, not by running the code."""
from decimal import Decimal as D

import pytest

from swapcost.swaps import (
    FAILED,
    NOT_A_SWAP,
    REASONS,
    SOL,
    SYSTEM_PROGRAM,
    TIP_ACCOUNTS,
    NotMeasured,
    Swap,
    may_charge_transfer_fee,
    read_swap,
)

ME, POOL, VAULT, FRIEND, SPONSOR = 'me', 'pool', 'vault', 'friend', 'sponsor'
USDC, MEME, T22 = 'usdc-mint', 'meme-mint', 'token-2022-mint'
CLASSIC = 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA'
NEW_PROGRAM = 'TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb'
RENT = 2_039_280      # the deposit for a token account
FEE = 5_000
TIP = sorted(TIP_ACCOUNTS)[0]


class Tx:
    def __init__(self, payer=ME, signers=(ME,), fee=FEE, err=None):
        self.keys, self.before, self.after = [], [], []
        self.pre, self.post, self.main, self.inner = [], [], [], []
        self.signers, self.fee, self.err = {payer, *signers}, fee, err
        self.account(payer, 10 ** 12, 10 ** 12)
        if payer != ME:
            self.account(ME, 10 ** 12, 10 ** 12)

    def account(self, key, before, after):
        if key not in self.keys:
            self.keys.append(key)
            self.before.append(0)
            self.after.append(0)
        i = self.keys.index(key)
        self.before[i], self.after[i] = before, after
        return self

    def lamports(self, key, change):
        if key not in self.keys:
            self.account(key, 10 ** 12, 10 ** 12)
        self.after[self.keys.index(key)] += change
        return self

    def token(self, owner, mint, before, after, *, decimals=6, program=CLASSIC, new_owner=None, rent=(RENT, RENT)):
        """`before` or `after` is None if the account does not exist then."""
        native = mint == SOL
        self.account(f'{owner}:{mint}', rent[0] * (before is not None) + (before or 0) * native,
                     rent[1] * (after is not None) + (after or 0) * native)
        for rows, amount, who in ((self.pre, before, owner), (self.post, after, new_owner or owner)):
            if amount is not None:
                rows.append({'accountIndex': len(self.keys) - 1, 'mint': mint, 'owner': who, 'programId': program,
                             'uiTokenAmount': {'amount': str(amount), 'decimals': 9 if native else decimals}})
        return self

    def transfer(self, source, destination, lamports, main=True):
        (self.main if main else self.inner).append({'programId': SYSTEM_PROGRAM, 'program': 'system', 'parsed': {
            'type': 'transfer', 'info': {'source': source, 'destination': destination, 'lamports': lamports}}})
        return self

    def open(self, payer, account, lamports=RENT):
        self.inner.append({'programId': SYSTEM_PROGRAM, 'parsed': {'type': 'createAccount', 'info': {
            'source': payer, 'newAccount': account, 'lamports': lamports}}})
        return self

    def close(self, account, destination):
        return self.step('closeAccount', account=account, destination=destination)

    def send_token(self, source, destination, main=True, **info):
        (self.main if main else self.inner).append({'programId': CLASSIC, 'parsed': {
            'type': 'transferChecked', 'info': {'source': source, 'destination': destination, **info}}})
        return self

    def step(self, kind, **info):
        self.inner.append({'programId': CLASSIC, 'parsed': {'type': kind, 'info': info}})
        return self

    def build(self):
        after = list(self.after)
        after[0] -= self.fee
        return {'slot': 7, 'blockTime': 1_790_000_000, 'transaction': {'signatures': ['sig'], 'message': {
            'accountKeys': [{'pubkey': k, 'signer': k in self.signers} for k in self.keys],
            'instructions': [{'programId': 'memo', 'parsed': 'a memo is plain text'}, {'programId': 'dex', 'data': 'x'},
                             *self.main]}},
            'meta': {'err': self.err, 'fee': self.fee, 'preBalances': self.before, 'postBalances': after,
                     'preTokenBalances': self.pre, 'postTokenBalances': self.post,
                     'innerInstructions': [{'index': 1, 'instructions': self.inner}]}}


def swap(tx) -> Swap:
    result = read_swap(tx.build(), ME)
    assert isinstance(result, Swap), result
    return result


def reason(tx) -> str:
    result = read_swap(tx.build(), ME)
    assert isinstance(result, NotMeasured), result
    assert result.message == REASONS[result.reason]
    return result.reason


def sides(result):
    return result.paid_mint, result.paid, result.received_mint, result.received


# ------------------------------------------------------------------------------------- the plan's worked examples
def test_1_paying_sol_does_not_count_the_network_fee():
    tx = Tx().lamports(ME, -2 * 10 ** 9).lamports(VAULT, 2 * 10 ** 9).token(ME, USDC, 0, 300_000_000)
    result = swap(tx)
    assert sides(result) == (SOL, D(2), USDC, D(300))
    assert (result.network_fee, result.tip, result.sent_apart) == (D('0.000005'), 0, 0)
    assert (result.signature, result.slot, result.time) == ('sig', 7, 1_790_000_000)


def test_2_receiving_sol_does_not_take_off_the_network_fee():
    tx = Tx().lamports(ME, 2 * 10 ** 9).lamports(VAULT, -2 * 10 ** 9).token(ME, USDC, 300_000_000, 0)
    assert sides(swap(tx)) == (USDC, D(300), SOL, D(2))


def test_3_wrapped_sol_in_an_account_that_stays_open():
    tx = Tx().token(ME, SOL, 5 * 10 ** 9, 3 * 10 ** 9).token(ME, USDC, 0, 300_000_000)
    assert sides(swap(tx)) == (SOL, D(2), USDC, D(300))


def test_3b_wrapping_sol_and_swapping_part_of_it():
    tx = Tx().lamports(ME, -5 * 10 ** 9 - RENT).token(ME, SOL, None, 3 * 10 ** 9).token(ME, USDC, 0, 300_000_000)
    tx.transfer(ME, f'{ME}:{SOL}', 5 * 10 ** 9)
    assert sides(swap(tx)) == (SOL, D(2), USDC, D(300))


def test_3c_a_temporary_wrapped_sol_account_is_not_money_sent_to_someone():
    """Some apps open a wrapped SOL account, use it and close it in the same transaction."""
    tx = Tx().lamports(ME, -2 * 10 ** 9).lamports(VAULT, 2 * 10 ** 9).token(ME, USDC, 0, 300_000_000)
    tx.account('temporary', 0, 0).transfer(ME, 'temporary', 2 * 10 ** 9)
    result = swap(tx)
    assert sides(result) == (SOL, D(2), USDC, D(300)) and result.sent_apart == 0


def test_4_a_route_through_several_pools_is_counted_once():
    tx = Tx().token(ME, MEME, 500, 0).token(POOL, MEME, 0, 500).token(POOL, SOL, 900, 100).token('pool2', SOL, 0, 800)
    tx.token('pool2', USDC, 900, 100).token(ME, USDC, 0, 800)
    assert sides(swap(tx)) == (MEME, D('0.0005'), USDC, D('0.0008'))


def test_4b_a_token_that_only_passes_through_the_wallet_does_not_count():
    tx = Tx().token(ME, MEME, 500, 0).token(ME, T22, 40, 40, program=NEW_PROGRAM).token(ME, USDC, 0, 800)
    result = swap(tx)
    assert sides(result) == (MEME, D('0.0005'), USDC, D('0.0008')) and result.mints_2022 == ()


def test_5_token_2022_is_marked_for_a_transfer_fee_check():
    tx = Tx().token(ME, T22, 7_000, 0, decimals=3, program=NEW_PROGRAM).token(ME, USDC, 0, 800)
    result = swap(tx)
    assert sides(result) == (T22, D(7), USDC, D('0.0008')) and result.mints_2022 == (T22,)


def test_6_a_network_fee_paid_by_someone_else():
    tx = Tx(payer=SPONSOR).lamports(ME, -2 * 10 ** 9).lamports(VAULT, 2 * 10 ** 9).token(ME, USDC, 0, 300_000_000)
    result = swap(tx)
    assert sides(result) == (SOL, D(2), USDC, D(300)) and result.network_fee == 0


@pytest.mark.parametrize('main', [True, False])
def test_7_a_tip_is_shown_separately(main):
    tx = Tx().lamports(ME, -2 * 10 ** 9 - 1_000_000).lamports(VAULT, 2 * 10 ** 9).lamports(TIP, 1_000_000)
    tx.token(ME, USDC, 0, 300_000_000).transfer(ME, TIP, 1_000_000, main)
    result = swap(tx)
    assert sides(result) == (SOL, D(2), USDC, D(300)) and result.tip == D('0.001')


def test_7b_someone_elses_tip_is_not_this_wallets_cost():
    tx = Tx(payer=SPONSOR).lamports(ME, -2 * 10 ** 9).lamports(VAULT, 2 * 10 ** 9)
    tx.lamports(SPONSOR, -1_000_000).lamports(TIP, 1_000_000)
    tx.token(ME, USDC, 0, 300_000_000).transfer(SPONSOR, TIP, 1_000_000)
    result = swap(tx)
    assert sides(result) == (SOL, D(2), USDC, D(300)) and result.tip == 0


def test_8_the_deposit_for_a_new_account_is_not_a_cost():
    tx = Tx().lamports(ME, -2 * 10 ** 9 - RENT).lamports(VAULT, 2 * 10 ** 9).token(ME, USDC, None, 300_000_000)
    assert sides(swap(tx)) == (SOL, D(2), USDC, D(300))


def test_8b_getting_a_deposit_back_is_not_part_of_the_swap():
    tx = Tx().lamports(ME, 2 * 10 ** 9 + RENT).lamports(VAULT, -2 * 10 ** 9).token(ME, USDC, 300_000_000, None)
    assert sides(swap(tx)) == (USDC, D(300), SOL, D(2))


def test_8c_a_deposit_does_not_hide_a_swap_between_two_tokens():
    tx = Tx().lamports(ME, -RENT).token(ME, MEME, 500, 0).token(ME, USDC, None, 800)
    assert sides(swap(tx)) == (MEME, D('0.0005'), USDC, D('0.0008'))


def test_9_a_failed_transaction_only_shows_its_fee():
    result = read_swap(Tx(err={'InstructionError': [0, 'x']}).token(ME, USDC, 0, 5).build(), ME)
    assert (result.reason, result.network_fee) == (FAILED, D('0.000005'))
    assert read_swap(Tx(payer=SPONSOR, err='x').build(), ME).network_fee == 0


def test_11_plain_payments_and_new_accounts_are_not_swaps():
    assert reason(Tx()) == NOT_A_SWAP
    assert reason(Tx().lamports(ME, -5).lamports(FRIEND, 5).transfer(ME, FRIEND, 5)) == NOT_A_SWAP
    assert reason(Tx().token(ME, USDC, 0, 5).token(FRIEND, USDC, 5, 0)) == NOT_A_SWAP
    assert reason(Tx().lamports(ME, -RENT).token(ME, USDC, None, 0)) == NOT_A_SWAP
    assert reason(Tx().lamports(ME, RENT).token(ME, USDC, 0, None)) == NOT_A_SWAP


def test_11b_wrapping_or_unwrapping_sol_is_not_a_swap():
    assert reason(Tx().lamports(ME, -5 * 10 ** 9 - RENT).token(ME, SOL, None, 5 * 10 ** 9)) == NOT_A_SWAP
    assert reason(Tx().lamports(ME, 5 * 10 ** 9 + RENT).token(ME, SOL, 5 * 10 ** 9, None)) == NOT_A_SWAP


# ------------------------------------------------------------------------------------- money sent outside the swap
def test_sol_sent_to_someone_else_is_shown_separately():
    tx = Tx().lamports(ME, -2 * 10 ** 9 - 20_000_000).lamports(VAULT, 2 * 10 ** 9).lamports(FRIEND, 20_000_000)
    tx.token(ME, USDC, 0, 300_000_000).transfer(ME, FRIEND, 20_000_000)
    result = swap(tx)
    assert sides(result) == (SOL, D(2), USDC, D(300)) and result.sent_apart == D('0.02')


def test_sol_sent_to_a_brand_new_account_is_still_shown_separately():
    tx = Tx().lamports(ME, -2 * 10 ** 9 - 20_000_000).lamports(VAULT, 2 * 10 ** 9).account(FRIEND, 0, 20_000_000)
    tx.token(ME, USDC, 0, 300_000_000).transfer(ME, FRIEND, 20_000_000)
    assert (swap(tx).paid, swap(tx).sent_apart) == (D(2), D('0.02'))


def test_two_transfers_to_the_same_account_are_both_counted():
    tx = Tx().lamports(ME, -2 * 10 ** 9 - 30).lamports(VAULT, 2 * 10 ** 9).lamports(FRIEND, 30)
    tx.token(ME, USDC, 0, 300_000_000).transfer(ME, FRIEND, 10).transfer(ME, FRIEND, 20)
    assert (swap(tx).paid, swap(tx).sent_apart) == (D(2), D('0.00000003'))


def test_sol_a_program_sends_during_the_swap_is_part_of_the_swap():
    """Some pools hold SOL directly, so the swap itself sends it there."""
    tx = Tx().lamports(ME, -2 * 10 ** 9).lamports(POOL, 2 * 10 ** 9).token(ME, MEME, 0, 900)
    result = swap(tx.transfer(ME, POOL, 2 * 10 ** 9, main=False))
    assert (result.paid, result.sent_apart) == (D(2), 0)


def test_sent_sol_that_was_only_partly_kept_is_not_measured():
    tx = Tx().lamports(ME, -2 * 10 ** 9).lamports(VAULT, 2 * 10 ** 9 - 5).lamports('odd', 5)
    tx.token(ME, USDC, 0, 300_000_000).transfer(ME, 'odd', 100)
    assert reason(tx) == 'account_opened_or_closed'


# ------------------------------------------------------------------------------------- deposits paid by or for others
def test_paying_someone_elses_deposit_is_not_a_swap():
    """Found in real data. The wallet paid another user's costs, and was repaid in USDC by a separate transfer."""
    tx = Tx(signers=(ME, FRIEND)).lamports(ME, -1_488_440 - 10_000).lamports(FRIEND, 1_488_440).lamports('shop', 10_000)
    tx.token(ME, USDC, 0, 224_861).token(FRIEND, USDC, 18_000_000, 0).account('temporary', 0, 0)
    tx.open(ME, 'temporary', 1_488_440).close('temporary', FRIEND).transfer(ME, 'shop', 10_000)
    assert reason(tx) == 'deposit_moved'
    assert reason(tx.send_token(f'{FRIEND}:{USDC}', f'{ME}:{USDC}')) in {'deposit_moved', 'separate_transfer'}


def test_a_temporary_account_this_wallet_opened_and_closed_is_fine():
    tx = Tx().lamports(ME, -2 * 10 ** 9).lamports(VAULT, 2 * 10 ** 9).token(ME, USDC, 0, 300_000_000)
    tx.account('temporary', 0, 0).open(ME, 'temporary').close('temporary', ME)
    assert sides(swap(tx)) == (SOL, D(2), USDC, D(300))


def test_a_deposit_for_an_account_that_stays_open_is_shown_separately():
    """Found in real data. Some trading programs make the first trader pay for accounts that the program keeps."""
    tx = Tx().lamports(ME, -2 * 10 ** 9 - 1_500_000).lamports(POOL, 2 * 10 ** 9).token(ME, MEME, 0, 900)
    tx.account('kept-1', 0, 1_000_000).account('kept-2', 0, 500_000)
    result = swap(tx.open(ME, 'kept-1', 1_000_000).open(ME, 'kept-2', 500_000))
    assert (result.paid, result.received, result.deposits) == (D(2), D('0.0009'), D('0.0015'))


def test_the_same_deposit_when_selling_for_sol():
    tx = Tx().lamports(ME, 2 * 10 ** 9 - 1_000_000).lamports(POOL, -2 * 10 ** 9).token(ME, MEME, 900, 0)
    result = swap(tx.account('kept', 0, 1_000_000).open(ME, 'kept', 1_000_000))
    assert (result.paid, result.received, result.deposits) == (D('0.0009'), D(2), D('0.001'))


def test_a_deposit_does_not_look_like_sol_in_a_swap_between_two_tokens():
    tx = Tx().lamports(ME, -1_000_000).token(ME, MEME, 500, 0).token(ME, USDC, 0, 800)
    result = swap(tx.account('kept', 0, 1_000_000).open(ME, 'kept', 1_000_000))
    assert sides(result) == (MEME, D('0.0005'), USDC, D('0.0008')) and result.deposits == D('0.001')


def test_only_a_deposit_and_a_token_is_not_a_swap():
    tx = Tx().lamports(ME, -1_000_000).token(ME, USDC, 0, 800).account('kept', 0, 1_000_000)
    assert reason(tx.open(ME, 'kept', 1_000_000)) == NOT_A_SWAP


@pytest.mark.parametrize('left', [999_999, 1_000_001, 5_000_000])
def test_a_new_account_that_holds_anything_else_is_not_measured(left):
    """It may also hold money from the swap, so we cannot be sure."""
    tx = Tx().lamports(ME, -2 * 10 ** 9 - 1_000_000).lamports(POOL, 2 * 10 ** 9).token(ME, MEME, 0, 900)
    assert reason(tx.account('kept', 0, left).open(ME, 'kept', 1_000_000)) == 'deposit_moved'


def test_a_deposit_added_to_an_account_that_already_had_money_is_not_measured():
    tx = Tx().lamports(ME, -2 * 10 ** 9 - 1_000_000).lamports(POOL, 2 * 10 ** 9).token(ME, MEME, 0, 900)
    assert reason(tx.account('kept', 5, 1_000_000).open(ME, 'kept', 1_000_000)) == 'deposit_moved'


def test_your_own_new_token_account_is_not_listed_as_a_deposit_for_others():
    tx = Tx().lamports(ME, -2 * 10 ** 9 - RENT).lamports(VAULT, 2 * 10 ** 9).token(ME, USDC, None, 300_000_000)
    result = swap(tx.open(ME, f'{ME}:{USDC}'))
    assert (result.paid, result.deposits) == (D(2), 0)


def test_getting_someone_elses_deposit_is_not_counted_as_received():
    tx = Tx(payer=SPONSOR).lamports(ME, 2 * 10 ** 9 + RENT).lamports(VAULT, -2 * 10 ** 9).lamports(SPONSOR, -RENT)
    tx.token(ME, USDC, 300_000_000, 0).account('temporary', 0, 0).open(SPONSOR, 'temporary').close('temporary', ME)
    assert reason(tx) == 'deposit_moved'


def test_an_app_that_opens_and_closes_its_own_temporary_account_is_fine():
    tx = Tx(payer=SPONSOR).lamports(ME, -2 * 10 ** 9).lamports(VAULT, 2 * 10 ** 9).token(ME, USDC, 0, 300_000_000)
    tx.account('temporary', 0, 0).open(SPONSOR, 'temporary').close('temporary', SPONSOR)
    assert sides(swap(tx)) == (SOL, D(2), USDC, D(300))


def test_a_deposit_an_app_pays_for_this_wallet_is_not_income():
    tx = Tx(payer=SPONSOR).lamports(ME, -2 * 10 ** 9).lamports(VAULT, 2 * 10 ** 9).lamports(SPONSOR, -RENT)
    tx.token(ME, USDC, None, 300_000_000).open(SPONSOR, f'{ME}:{USDC}')
    assert reason(tx) == 'deposit_moved'


def test_a_free_deposit_alone_does_not_turn_a_sale_into_a_swap():
    tx = Tx(payer=SPONSOR).lamports(SPONSOR, -RENT).token(ME, MEME, 500, 0).token(ME, USDC, None, 0)
    assert reason(tx.open(SPONSOR, f'{ME}:{USDC}')) == 'deposit_moved'


def test_a_closed_accounts_deposit_going_to_someone_else_is_not_a_cost():
    tx = Tx(payer=SPONSOR).lamports(ME, 2 * 10 ** 9).lamports(VAULT, -2 * 10 ** 9).lamports(SPONSOR, RENT)
    tx.token(ME, USDC, 300_000_000, None).close(f'{ME}:{USDC}', SPONSOR)
    assert reason(tx) == 'deposit_moved'


def test_someone_elses_closed_account_paying_this_wallet_is_not_income():
    tx = Tx().lamports(ME, 2 * 10 ** 9 + RENT).lamports(VAULT, -2 * 10 ** 9).token(ME, USDC, 300_000_000, 0)
    tx.token(FRIEND, MEME, 0, None).close(f'{FRIEND}:{MEME}', ME)
    assert reason(tx) in {'deposit_moved', 'account_opened_or_closed'}


def test_moved_deposits_do_not_matter_when_the_sol_total_is_unchanged():
    tx = Tx(payer=SPONSOR).token(ME, MEME, 500, 0).token(ME, USDC, 0, 800).account('temporary', 0, 0)
    assert sides(swap(tx.open(SPONSOR, 'temporary').close('temporary', SPONSOR))) == (
        MEME, D('0.0005'), USDC, D('0.0008'))


def test_sol_sent_to_this_wallet_separately_is_not_part_of_the_swap():
    tx = Tx(signers=(ME, FRIEND)).lamports(ME, 2 * 10 ** 9 + 50).lamports(VAULT, -2 * 10 ** 9).lamports(FRIEND, -50)
    tx.token(ME, USDC, 300_000_000, 0).transfer(FRIEND, ME, 50)
    assert reason(tx) == 'separate_transfer'


def test_sol_a_program_sends_to_this_wallet_is_part_of_the_swap():
    tx = Tx().lamports(ME, 2 * 10 ** 9).lamports(VAULT, -2 * 10 ** 9).token(ME, USDC, 300_000_000, 0)
    assert swap(tx.transfer(VAULT, ME, 2 * 10 ** 9, main=False)).received == 2


@pytest.mark.parametrize('source, destination', [(f'{ME}:{USDC}', f'{FRIEND}:{USDC}'),
                                                 (f'{FRIEND}:{USDC}', f'{ME}:{USDC}')])
def test_tokens_sent_separately_are_not_part_of_the_swap(source, destination):
    def tx():
        return Tx().lamports(ME, -2 * 10 ** 9).lamports(VAULT, 2 * 10 ** 9).token(ME, USDC, 0, 300_000_000)
    assert reason(tx().send_token(source, destination)) == 'separate_transfer'
    assert swap(tx().send_token(source, destination, main=False)).received == 300     # this is the swap itself
    assert swap(tx().send_token('someone', 'someone-else')).received == 300           # this is not our money


def test_moving_tokens_between_your_own_accounts_does_not_matter():
    tx = Tx().lamports(ME, -2 * 10 ** 9).lamports(VAULT, 2 * 10 ** 9).token(ME, USDC, 0, 300_000_000)
    tx.token(ME, MEME, 5, 5).send_token(f'{ME}:{MEME}', f'{ME}:{USDC}')
    assert swap(tx).received == 300


# ------------------------------------------------------------------------------------- when we refuse to measure
def test_orders_filled_by_someone_else_are_not_measured():
    tx = Tx(payer=SPONSOR, signers=()).token(ME, MEME, 500, 0).token(ME, USDC, 0, 800)
    assert reason(tx) == 'not_signed'


def test_more_than_two_assets_are_not_measured():
    assert reason(Tx().token(ME, MEME, 5, 0).token(ME, T22, 5, 0).token(ME, USDC, 0, 8)) == 'many_assets'
    assert reason(Tx().token(ME, MEME, 5, 0).token(ME, T22, 0, 5).token(ME, USDC, 0, 8)) == 'many_assets'


@pytest.mark.parametrize('lamports', [-7, 7])
def test_unexplained_sol_in_a_swap_between_two_tokens_is_not_measured(lamports):
    tx = Tx().lamports(ME, lamports).lamports(FRIEND, -lamports).token(ME, MEME, 5, 0).token(ME, USDC, 0, 8)
    assert reason(tx) == 'sol_too'


def test_buying_an_nft_is_not_measured():
    tx = Tx().lamports(ME, -2 * 10 ** 9).lamports(FRIEND, 2 * 10 ** 9).token(ME, 'nft', 0, 1, decimals=0)
    assert reason(tx) == 'not_divisible'


@pytest.mark.parametrize('kind', ['mintTo', 'mintToChecked', 'burn', 'burnChecked'])
@pytest.mark.parametrize('mint', [MEME, None])
def test_staking_and_adding_money_to_a_pool_are_not_measured(kind, mint):
    tx = Tx().lamports(ME, -2 * 10 ** 9).lamports(POOL, 2 * 10 ** 9).token(ME, MEME, 0, 900)
    info = {'mint': mint} if mint else {}
    assert reason(tx.step(kind, **info)) == 'made_or_destroyed'


def test_creating_an_unrelated_token_does_not_matter():
    tx = Tx().lamports(ME, -2 * 10 ** 9).lamports(POOL, 2 * 10 ** 9).token(ME, MEME, 0, 900)
    assert swap(tx.step('mintTo', mint='points')).paid == 2


def test_tokens_that_charge_a_transfer_fee_are_not_measured():
    tx = Tx().token(ME, T22, 500, 0, program=NEW_PROGRAM).token(ME, USDC, 0, 800)
    assert reason(tx.step('transferCheckedWithFee', mint=T22)) == 'token_fee'


@pytest.mark.parametrize('before, after', [(0, RENT), (RENT, 0)])
def test_other_accounts_opened_or_closed_make_the_sol_amount_unclear(before, after):
    tx = Tx().lamports(ME, -2 * 10 ** 9).lamports(POOL, 2 * 10 ** 9).token(ME, MEME, 0, 900)
    assert reason(tx.account('someone-elses', before, after)) == 'account_opened_or_closed'
    tokens_only = Tx().token(ME, USDC, 900, 0).token(ME, MEME, 0, 900).account('someone-elses', before, after)
    assert swap(tokens_only).received_mint == MEME                           # SOL is not part of this swap


def test_a_token_account_that_changes_owner_is_not_measured():
    tx = Tx().token(ME, MEME, 500, 500, new_owner=FRIEND).token(ME, USDC, 0, 800)
    assert reason(tx) == 'owner_changed'


@pytest.mark.parametrize('field', ['fee', 'innerInstructions', 'preTokenBalances', 'postTokenBalances', 'preBalances'])
def test_missing_details_are_not_measured(field):
    tx = Tx().lamports(ME, -2 * 10 ** 9).lamports(POOL, 2 * 10 ** 9).token(ME, MEME, 0, 900).build()
    tx['meta'][field] = None
    assert read_swap(tx, ME).reason == 'incomplete'


def test_a_missing_owner_or_time_is_not_measured():
    tx = Tx().token(ME, MEME, 500, 0).token(ME, USDC, 0, 800).build()
    assert read_swap({**tx, 'blockTime': None}, ME).reason == 'incomplete'
    del tx['meta']['preTokenBalances'][0]['owner']
    assert read_swap(tx, ME).reason == 'incomplete'


# ------------------------------------------------------------------------------------- transfer fees
def mint(*extensions):
    return {'data': {'parsed': {'info': {'extensions': list(extensions)}}}}


def fee_config(older, newer):
    return {'extension': 'transferFeeConfig', 'state': {'olderTransferFee': {'transferFeeBasisPoints': older},
                                                       'newerTransferFee': {'transferFeeBasisPoints': newer}}}


def test_any_transfer_fee_setting_counts_because_the_fee_may_have_changed():
    assert not may_charge_transfer_fee(mint()) and not may_charge_transfer_fee(mint({'extension': 'metadataPointer'}))
    for setting in (fee_config(0, 0), fee_config(50, 0), fee_config(0, 50)):
        assert may_charge_transfer_fee(mint({'extension': 'metadataPointer'}, setting))
    for unknown in (None, {}, {'data': ['base64', 'x']}, mint({}), {'data': {'parsed': {'info': None}}}):
        assert may_charge_transfer_fee(unknown)
