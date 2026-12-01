"""Exact prices. A record that is fake, unclear or does not match Solana must never give a price."""
import base64
from decimal import Decimal as D

import pytest
from solders.pubkey import Pubkey

from swapcost.cost import NoPrice
from swapcost.exact import BUY, ORCA, PUMPSWAP, SELL, TRADED, exact_price, records
from swapcost.swaps import SOL


def key(number: int) -> str:
    return str(Pubkey.from_bytes(bytes([number]) * 32))


POOL, OTHER_POOL, FAKE, LOW, HIGH = key(7), key(8), key(9), key(1), key(250)
TOKEN = key(3)
# The pool holds 1,000,000 tokens and 80 SOL, and prices swaps as if it had 20 SOL more. One SOL buys 10,000 tokens.
TOKENS, HELD, EXTRA = 10 ** 12, 80 * 10 ** 9, 20 * 10 ** 9


def u(number: int, size: int = 8) -> bytes:
    return number.to_bytes(size, 'little')


def pump(kind=BUY, amount=10 ** 9, *, real=None, tokens=TOKENS, held=HELD, extra=EXTRA, pool=POOL, padding=100):
    total = held + extra
    if kind == BUY:
        real = tokens * amount // (total + amount) if real is None else real
        numbers = [0, real, 0, 0, 0, tokens, held, 0, 0, 0, 0, 0, 0, amount]
    else:
        real = total * amount // (tokens + amount) if real is None else real
        numbers = [0, amount, 0, 0, 0, tokens, held, real, 0, 0, 0, 0, 0, 0]
    body = kind + b''.join(u(n) for n in numbers)
    body = body[:120] + bytes(Pubkey.from_string(pool)) + bytes(padding)
    return body + u(extra) + bytes(49)


def orca(a_to_b=True, before=4, after=4, given=1_000_000, got=None, fee=0, pool=POOL, token_fee=0):
    """The prices are square roots: 4 means that one unit of the first token is worth 16 of the second."""
    if got is None:
        got = (given - fee) * before ** 2 if a_to_b else (given - fee) // before ** 2
    return (TRADED + bytes(Pubkey.from_string(pool)) + bytes([a_to_b]) + u(before << 64, 16) + u(after << 64, 16)
            + u(given) + u(got) + u(token_fee) + u(0) + u(fee) + u(0))


def log(program, *raws):
    return [f'Program {program} invoke [1]', 'Program log: Instruction: Swap',
            *[f'Program data: {base64.b64encode(raw).decode()}' for raw in raws],
            f'Program {program} consumed 5 of 10 compute units', f'Program {program} success']


def tx(logs, *, tokens=TOKENS, held=HELD, mints=(TOKEN, SOL), decimals=(6, 9), extra_rows=(), owner=POOL):
    rows = [{'accountIndex': i, 'mint': mint, 'owner': owner,
             'uiTokenAmount': {'amount': str(amount), 'decimals': dec}}
            for i, (mint, amount, dec) in enumerate(zip(mints, (tokens, held), decimals, strict=True))]
    return {'meta': {'err': None, 'logMessages': logs, 'preTokenBalances': [*rows, *extra_rows],
                     'postTokenBalances': rows}}


def refused(transaction, text, paid=SOL, received=TOKEN):
    with pytest.raises(NoPrice, match=text):
        exact_price(transaction, POOL, paid, received)


# ------------------------------------------------------------------------------------- PumpSwap
@pytest.mark.parametrize('amount', [10 ** 6, 10 ** 9, 50 * 10 ** 9])
def test_a_pumpswap_buy_uses_the_price_before_the_swap(amount):
    """The price must not depend on the size of the swap."""
    assert exact_price(tx(log(PUMPSWAP, pump(BUY, amount))), POOL, SOL, TOKEN) == 10_000


@pytest.mark.parametrize('amount', [10 ** 6, 10 ** 10, 5 * 10 ** 11])
def test_a_pumpswap_sell_uses_the_price_before_the_swap(amount):
    assert exact_price(tx(log(PUMPSWAP, pump(SELL, amount))), POOL, TOKEN, SOL) == D('0.0001')


@pytest.mark.parametrize('padding', [91, 100, 148])
def test_records_of_different_lengths_are_read_from_the_end(padding):
    assert exact_price(tx(log(PUMPSWAP, pump(padding=padding))), POOL, SOL, TOKEN) == 10_000


def test_a_pool_where_sol_comes_first_is_read_the_right_way_round():
    record = pump(BUY, 10 ** 6, tokens=100 * 10 ** 9, held=10 ** 12, extra=0)  # pay tokens and receive SOL
    result = exact_price(tx(log(PUMPSWAP, record), tokens=10 ** 12, held=100 * 10 ** 9), POOL, TOKEN, SOL)
    assert result == D('0.0001')


def test_the_extra_amount_matters():
    """Without it, the price would be 25% too high, and the amounts would not agree."""
    record = bytearray(pump())
    record[-57:-49] = u(0)
    refused(tx(log(PUMPSWAP, bytes(record))), 'amounts traded')


def test_pumpswap_amounts_must_agree():
    good = TOKENS * 10 ** 9 // (HELD + EXTRA + 10 ** 9)
    allowed = good // 100_000
    for real in (good, good + allowed - 1, good - allowed + 1):
        assert exact_price(tx(log(PUMPSWAP, pump(real=real))), POOL, SOL, TOKEN) == 10_000
    for real in (good + allowed + 2, good - allowed - 2, good * 2, 0):
        refused(tx(log(PUMPSWAP, pump(real=real))), 'amounts traded')
    refused(tx(log(PUMPSWAP, pump(amount=0, real=0))), 'amounts traded')


def test_pumpswap_balances_must_match_solana():
    record = pump()
    refused(tx(log(PUMPSWAP, record), tokens=TOKENS + 1), 'balances')
    refused(tx(log(PUMPSWAP, record), held=HELD - 1), 'balances')
    refused(tx(log(PUMPSWAP, record), owner=OTHER_POOL), 'balances')
    refused(tx(log(PUMPSWAP, record)), 'balances', paid=TOKEN, received=SOL)
    third = {'accountIndex': 5, 'mint': key(4), 'owner': POOL, 'uiTokenAmount': {'amount': '5', 'decimals': 6}}
    refused(tx(log(PUMPSWAP, record), extra_rows=[third]), 'balances')
    again = {'accountIndex': 5, 'mint': SOL, 'owner': POOL, 'uiTokenAmount': {'amount': str(HELD), 'decimals': 9}}
    refused(tx(log(PUMPSWAP, record), extra_rows=[again]), 'more than one account')


# ------------------------------------------------------------------------------------- Orca
def orca_tx(raw, program=ORCA):
    return tx(log(program, raw), mints=(LOW, HIGH), decimals=(9, 6))


def test_orca_prices_work_in_both_directions():
    assert exact_price(orca_tx(orca()), POOL, LOW, HIGH) == 16_000           # 16 units, with 9 and 6 decimals
    assert exact_price(orca_tx(orca(False)), POOL, HIGH, LOW) == D('0.0000625')


def test_orca_uses_the_price_before_the_swap_and_takes_off_the_fee():
    moved = orca(before=4, after=2, given=1_000_000, fee=3_000, got=8_000_000)
    assert exact_price(orca_tx(moved), POOL, LOW, HIGH) == 16_000
    refused(orca_tx(orca(before=4, after=4, given=1_000_000, fee=3_000, got=16_000_000)), 'amounts traded',
            LOW, HIGH)


@pytest.mark.parametrize('got', [1, 3_000_000, 17_000_000, 10 ** 15])
def test_orca_amounts_must_be_between_the_two_prices(got):
    refused(orca_tx(orca(before=4, after=2, got=got)), 'amounts traded', LOW, HIGH)


def test_orca_records_for_the_other_direction_are_refused():
    refused(orca_tx(orca(True)), 'other direction', HIGH, LOW)
    refused(orca_tx(orca(False)), 'other direction', LOW, HIGH)
    strange = bytearray(orca())
    strange[40] = 2
    refused(orca_tx(bytes(strange)), 'other direction', LOW, HIGH)


def test_orca_records_without_usable_numbers_are_refused():
    refused(orca_tx(orca(before=0, got=5)), 'no price', LOW, HIGH)
    refused(orca_tx(orca(given=0, got=5)), 'cannot be used', LOW, HIGH)
    refused(orca_tx(orca(got=0)), 'cannot be used', LOW, HIGH)
    refused(orca_tx(orca(given=10, fee=10, got=5)), 'cannot be used', LOW, HIGH)
    refused(orca_tx(orca(token_fee=1)), 'cannot be used', LOW, HIGH)


# ------------------------------------------------------------------------------------- who wrote the record
def test_a_fake_record_from_another_program_is_ignored():
    refused(tx(log(FAKE, pump())), 'exactly one')
    refused(orca_tx(orca(), FAKE), 'exactly one', LOW, HIGH)
    refused(orca_tx(orca(), PUMPSWAP), 'exactly one', LOW, HIGH)
    both = [*log(FAKE, pump(extra=10 ** 12)), *log(PUMPSWAP, pump())]
    assert exact_price(tx(both), POOL, SOL, TOKEN) == 10_000


def line(raw):
    return f'Program data: {base64.b64encode(raw).decode()}'


def test_a_fake_record_written_before_or_after_the_real_program_runs_is_ignored():
    fake, real = line(pump(extra=10 ** 12)), line(pump())
    start, end = f'Program {FAKE} invoke [1]', f'Program {FAKE} success'
    inside = [f'Program {PUMPSWAP} invoke [2]', f'Program {PUMPSWAP} success']
    refused(tx([start, fake, *inside, end]), 'exactly one')
    refused(tx([start, *inside, fake, end]), 'exactly one')
    refused(tx([start, inside[0], f'Program {FAKE} invoke [3]', fake, end, inside[1], end]), 'exactly one')
    good = [start, fake, inside[0], real, inside[1], fake, end]
    assert exact_price(tx(good), POOL, SOL, TOKEN) == 10_000


def test_text_that_only_looks_like_a_program_starting_is_ignored():
    """Programs can write any text, but Solana always puts "Program log: " in front of it."""
    logs = [f'Program {FAKE} invoke [1]', f'Program log: Program {PUMPSWAP} invoke [2]', line(pump()),
            f'Program {FAKE} success']
    refused(tx(logs), 'exactly one')


@pytest.mark.parametrize('logs', [
    [f'Program {PUMPSWAP} invoke [2]', line(pump()), f'Program {PUMPSWAP} success'],
    [f'Program {FAKE} invoke [1]', f'Program {PUMPSWAP} invoke [1]', line(pump())],
    [f'Program {PUMPSWAP} invoke [1]', line(pump()), f'Program {FAKE} success'],
    [f'Program {PUMPSWAP} success', *log(PUMPSWAP, pump())],
    [*log(PUMPSWAP, pump()), 'Log truncated']])
def test_incomplete_logs_are_refused(logs):
    refused(tx(logs), 'not complete')


def test_there_must_be_exactly_one_record_for_the_pool():
    refused(tx(log(PUMPSWAP, pump(), pump())), 'exactly one')
    refused(tx(log(PUMPSWAP, pump(pool=OTHER_POOL))), 'exactly one')
    refused(tx(log(PUMPSWAP, b'short', BUY + bytes(10))), 'exactly one')
    assert exact_price(tx(log(PUMPSWAP, pump(), pump(pool=OTHER_POOL))), POOL, SOL, TOKEN) == 10_000


def test_an_orca_record_for_another_pool_is_never_used():
    refused(orca_tx(orca(pool=OTHER_POOL)), 'exactly one', LOW, HIGH)
    both = tx(log(ORCA, orca(), orca(before=9, after=9, pool=OTHER_POOL)), mints=(LOW, HIGH), decimals=(9, 6))
    assert exact_price(both, POOL, LOW, HIGH) == 16_000


def test_records_that_cannot_be_read_are_skipped():
    logs = [f'Program {FAKE} invoke [1]', 'Program data: not base64!', line(b'ok'), f'Program {FAKE} success',
            line(b'nobody is running')]
    assert list(records(logs)) == [(FAKE, b'ok')]


def test_failed_transactions_and_missing_details_are_refused():
    good = tx(log(PUMPSWAP, pump()))
    refused({'meta': {**good['meta'], 'err': 'x'}}, 'log is missing')
    for logs in (None, []):
        refused({'meta': {**good['meta'], 'logMessages': logs}}, 'log is missing')
    refused({}, 'log is missing')
    refused(good, 'both tokens', paid=key(4))
    refused(good, 'both tokens', paid=SOL, received=SOL)
