"""Exact prices. A record that is fake, unclear or does not match Solana must never give a price.

PumpSwap test records are built field by field from the public layout (idl/pump_amm.json in pump-fun/pump-public-docs),
separately from the code that reads them.
"""
import base64
from decimal import Decimal as D
from decimal import localcontext

import pytest
from solders.pubkey import Pubkey

from swapcost.cost import NoPrice
from swapcost.exact import (
    BUY,
    CURVE_HELD_BACK,
    ORCA,
    PUMPFUN,
    PUMPSWAP,
    SELL,
    TRADE,
    TRADED,
    curve_address,
    exact_price,
    read_fill,
    records,
    state_after,
)
from swapcost.swaps import SOL


def key(number: int) -> str:
    return str(Pubkey.from_bytes(bytes([number]) * 32))


POOL, OTHER_POOL, FAKE, LOW, HIGH = key(7), key(8), key(9), key(1), key(250)
TOKEN = key(3)
# The pool holds 1,000,000 tokens (6 decimals) and 80 SOL, and prices as if it held 100 SOL. 1 SOL buys 10,000 tokens.
TOKENS, VAULT, VIRTUAL = 10 ** 12, 80 * 10 ** 9, 20 * 10 ** 9
EFFECTIVE = VAULT + VIRTUAL


def u(number: int, size: int = 8, signed: bool = False) -> bytes:
    return number.to_bytes(size, 'little', signed=signed)


def ceil(amount: int, bps: int) -> int:
    return -(-amount * bps // 10_000)


def pump_record(kind, *, amount, first, lp_fee, protocol_fee, with_lp, last, tokens=TOKENS, vault=VAULT,
                virtual=VIRTUAL, pool=POOL, name='buy_exact_quote_in', lp_bps=20, protocol_bps=5, appended=8,
                stop_after=None, limit=0, minimum=1, trader=None):
    """Every field in the public layout, in order. `stop_after` makes an older, shorter record."""
    trader = bytes(32) if trader is None else bytes(Pubkey.from_string(trader))
    fields = [('timestamp', u(1_790_000_000)), ('amount', u(amount)), ('limit', u(limit)), ('user base', u(0)),
              ('user quote', u(0)), ('pool base', u(tokens)), ('pool quote', u(vault)), ('first', u(first)),
              ('lp bps', u(lp_bps)), ('lp fee', u(lp_fee)), ('protocol bps', u(protocol_bps)),
              ('protocol fee', u(protocol_fee)), ('with lp', u(with_lp)), ('last', u(last)),
              ('pool', bytes(Pubkey.from_string(pool))), ('trader', trader), ('five addresses', bytes(32 * 5)),
              ('creator fee', u(95) + u(ceil(with_lp, 95)))]
    if kind == BUY:
        fields += [('volume', bytes(1 + 8 * 4)), ('minimum', u(minimum)), ('name', u(len(name), 4) + name.encode())]
    fields += [('cashback', u(0) + u(0)), ('buyback', u(0) + u(0)), ('virtual', u(virtual, 16, signed=True)),
               ('the rest', bytes(1 + 8 * 4)), ('appended', bytes(appended))]
    out = bytearray(kind)
    for label, data in fields:
        out += data
        if label == stop_after:
            break
    return bytes(out)


def buy(cost_quote=10 ** 9, *, vault=VAULT, virtual=VIRTUAL, tokens=TOKENS, out=None, name='buy_exact_quote_in',
        **changes):
    effective = vault + virtual
    out = tokens * cost_quote // (effective + cost_quote) if out is None else out
    lp_fee, protocol_fee = ceil(cost_quote, 20), ceil(cost_quote, 5)
    with_lp = cost_quote + lp_fee
    total = with_lp + protocol_fee + ceil(cost_quote, 95)
    first, last = (total, cost_quote) if 'exact_quote_in' in name else (cost_quote, total)
    fields = dict(amount=out, first=first, lp_fee=lp_fee, protocol_fee=protocol_fee, with_lp=with_lp, last=last,
                  tokens=tokens, vault=vault, virtual=virtual, name=name)
    return pump_record(BUY, **{**fields, **changes})


def sell(tokens_in=10 ** 10, *, vault=VAULT, virtual=VIRTUAL, tokens=TOKENS, gross=None, **changes):
    effective = vault + virtual
    gross = effective * tokens_in // (tokens + tokens_in) if gross is None else gross
    lp_fee, protocol_fee, creator_fee = ceil(gross, 20), ceil(gross, 5), ceil(gross, 95)
    fields = dict(amount=tokens_in, first=gross, lp_fee=lp_fee, protocol_fee=protocol_fee, with_lp=gross - lp_fee,
                  last=gross - lp_fee - protocol_fee - creator_fee, tokens=tokens, vault=vault, virtual=virtual)
    return pump_record(SELL, **{**fields, **changes})


def orca(a_to_b=True, before=4, after=4, given=1_000_000, got=None, lp_fee=0, protocol_fee=0, pool=POOL, fee_in=0,
         fee_out=0, appended=0):
    """The prices are square roots: 4 means that one unit of the first token is worth 16 of the second."""
    traded = given - lp_fee - protocol_fee
    if got is None:
        got = traded * before ** 2 if a_to_b else traded // before ** 2
    return (TRADED + bytes(Pubkey.from_string(pool)) + bytes([a_to_b]) + u(before << 64, 16) + u(after << 64, 16)
            + u(given) + u(got) + u(fee_in) + u(fee_out) + u(lp_fee) + u(protocol_fee) + bytes(appended))


def log(program, *raws):
    return [f'Program {program} invoke [1]', 'Program log: Instruction: Swap',
            *[f'Program data: {base64.b64encode(raw).decode()}' for raw in raws],
            f'Program {program} consumed 5 of 10 compute units', f'Program {program} success']


def tx(logs, *, tokens=TOKENS, vault=VAULT, mints=(TOKEN, SOL), decimals=(6, 9), extra_rows=(), owner=POOL):
    rows = [{'accountIndex': i, 'mint': mint, 'owner': owner,
             'uiTokenAmount': {'amount': str(amount), 'decimals': dec}}
            for i, (mint, amount, dec) in enumerate(zip(mints, (tokens, vault), decimals, strict=True))]
    return {'meta': {'err': None, 'logMessages': logs, 'preTokenBalances': [*rows, *extra_rows],
                     'postTokenBalances': rows}}


def pump_tx(raw, **changes):
    return tx(log(PUMPSWAP, raw), **changes)


def orca_tx(raw, program=ORCA):
    return tx(log(program, raw), mints=(LOW, HIGH), decimals=(9, 6))


def refused(transaction, text, paid=SOL, received=TOKEN):
    with pytest.raises(NoPrice, match=text):
        read_fill(transaction, POOL, paid, received)


# ------------------------------------------------------------------------------------- PumpSwap buys
@pytest.mark.parametrize('cost_quote', [10 ** 6, 10 ** 9, 50 * 10 ** 9])
def test_a_pumpswap_buy_uses_the_price_before_the_swap(cost_quote):
    """The price must not depend on the size of the swap."""
    assert exact_price(pump_tx(buy(cost_quote)), POOL, SOL, TOKEN) == 10_000


@pytest.mark.parametrize('name', ['buy', 'buy_v2', 'buy_exact_quote_in', 'buy_exact_quote_in_v2', 'multi_hop_swap'])
def test_every_buy_instruction_shows_what_was_paid_and_what_was_swapped(name):
    """Which field holds the total paid depends on the instruction. The pool fee shows which one it is."""
    fill = read_fill(pump_tx(buy(name=name)), POOL, SOL, TOKEN)
    assert (fill.given, fill.traded) == (D('1.012'), D(1))                    # 1 SOL swapped, and 1.2% in fees
    assert fill.gross == fill.out == D('9900.990099')
    assert fill.listed == (D('1.002'), D('9900.990099'))                      # CoinGecko lists the pool fee too
    assert fill.program == 'PumpSwap'


def test_the_price_after_a_buy_and_the_pools_numbers():
    fill = read_fill(pump_tx(buy()), POOL, SOL, TOKEN)
    out = TOKENS * 10 ** 9 // (100 * 10 ** 9 + 10 ** 9)
    assert fill.state_before == (TOKENS, 100 * 10 ** 9)
    assert fill.state_after == (TOKENS - out, 100 * 10 ** 9 + 1_002_000_000)  # the pool fee stays in the pool
    with localcontext() as context:
        context.prec = 60
        assert fill.after == D(TOKENS - out) / D(101_002_000_000) * 1000
        assert fill.rounding == D(2) / 10 ** 9 + D(2) / out


def test_a_negative_virtual_amount_is_read_with_its_sign():
    """Since 30 September 2026, fees waiting in the pool make it negative (pump-public-docs)."""
    raw = buy(vault=120 * 10 ** 9, virtual=-20 * 10 ** 9)
    assert exact_price(pump_tx(raw, vault=120 * 10 ** 9), POOL, SOL, TOKEN) == 10_000


def test_the_virtual_amount_matters():
    """Without it, the price would be 25% too high, and the amounts would not agree."""
    refused(pump_tx(buy(virtual=0, out=TOKENS * 10 ** 9 // (101 * 10 ** 9))), 'amounts traded')


@pytest.mark.parametrize('appended', [0, 8, 40])
def test_longer_records_are_read_from_the_start(appended):
    assert exact_price(pump_tx(buy(appended=appended)), POOL, SOL, TOKEN) == 10_000
    assert exact_price(pump_tx(sell(appended=appended)), POOL, TOKEN, SOL) == D('0.0001')


@pytest.mark.parametrize('stop_after', ['name', 'cashback', 'buyback'])
def test_older_records_without_the_virtual_amount_count_it_as_zero(stop_after):
    raw = buy(vault=100 * 10 ** 9, virtual=0, stop_after=stop_after)
    assert exact_price(pump_tx(raw, vault=100 * 10 ** 9), POOL, SOL, TOKEN) == 10_000


@pytest.mark.parametrize('cut', [1, 7, 15])
def test_a_record_cut_off_in_the_middle_of_a_field_is_refused(cut):
    refused(pump_tx(buy(appended=0)[:-33 - cut]), 'too short')
    refused(pump_tx(buy(appended=0)[:200]), 'too short')


def test_an_instruction_name_that_is_too_long_is_refused():
    refused(pump_tx(buy(name='x' * 65)), 'cannot be read')


def test_buy_amounts_must_agree():
    good = TOKENS * 10 ** 9 // (100 * 10 ** 9 + 10 ** 9)
    slack = TOKENS * 2 * 10 ** 9 // (101 * 10 ** 9) // 10 ** 9                 # about two units paid
    for out in (good, good + slack, good - slack):
        assert exact_price(pump_tx(buy(out=out)), POOL, SOL, TOKEN) == 10_000
    for out in (good + 2 * slack + 5, good - 2 * slack - 5, good * 2, 0):
        refused(pump_tx(buy(out=out)), 'amounts traded|balances')


def test_buy_fees_must_fit_together():
    refused(pump_tx(buy(lp_fee=12_345)), 'cannot be used')                    # the pool fee does not match
    refused(pump_tx(buy(first=10 ** 9 + 2, last=10 ** 9 + 3)), 'cannot be used')
    refused(pump_tx(buy(first=1_001_000_000)), 'cannot be used')             # paid less than was swapped with fees
    refused(pump_tx(buy(lp_bps=10_001)), 'fees cannot be used')


# ------------------------------------------------------------------------------------- PumpSwap sells
@pytest.mark.parametrize('tokens_in', [10 ** 6, 10 ** 10, 5 * 10 ** 11])
def test_a_pumpswap_sell_uses_the_price_before_the_swap(tokens_in):
    assert exact_price(pump_tx(sell(tokens_in)), POOL, TOKEN, SOL) == D('0.0001')


def test_a_sell_shows_what_the_pool_gave_and_what_the_trader_got():
    fill = read_fill(pump_tx(sell()), POOL, TOKEN, SOL)
    gross = 100 * 10 ** 9 * 10 ** 10 // (TOKENS + 10 ** 10)
    lp_fee = ceil(gross, 20)
    out = gross - lp_fee - ceil(gross, 5) - ceil(gross, 95)
    assert (fill.given, fill.traded) == (D(10_000), D(10_000))
    assert (fill.gross, fill.out) == (D(gross).scaleb(-9), D(out).scaleb(-9))
    assert fill.listed == (D(10_000), D(out).scaleb(-9))
    assert fill.state_after == (TOKENS + 10 ** 10, 100 * 10 ** 9 - (gross - lp_fee))


def test_sell_amounts_must_agree():
    good = 100 * 10 ** 9 * 10 ** 10 // (TOKENS + 10 ** 10)
    refused(pump_tx(sell(gross=good + 1000)), 'amounts traded', TOKEN, SOL)
    refused(pump_tx(sell(gross=good - 1000)), 'amounts traded', TOKEN, SOL)
    refused(pump_tx(sell(with_lp=good)), 'cannot be used', TOKEN, SOL)          # the pool fee is missing
    refused(pump_tx(sell(last=good)), 'cannot be used', TOKEN, SOL)             # more than the pool paid out
    refused(pump_tx(sell(last=0)), 'cannot be used', TOKEN, SOL)


def test_pumpswap_balances_must_match_solana():
    refused(pump_tx(buy(), tokens=TOKENS + 1), 'balances')
    refused(pump_tx(buy(), vault=VAULT - 1), 'balances')
    refused(pump_tx(buy(), owner=OTHER_POOL), 'balances')
    refused(pump_tx(buy()), 'balances', paid=TOKEN, received=SOL)            # a buy record, read as a sell
    third = {'accountIndex': 5, 'mint': key(4), 'owner': POOL, 'uiTokenAmount': {'amount': '5', 'decimals': 6}}
    refused(pump_tx(buy(), extra_rows=[third]), 'balances')
    again = {'accountIndex': 5, 'mint': SOL, 'owner': POOL, 'uiTokenAmount': {'amount': str(VAULT), 'decimals': 9}}
    refused(pump_tx(buy(), extra_rows=[again]), 'more than one account')
    refused(pump_tx(buy(vault=10, virtual=-10), vault=10), 'balances')       # nothing left to price with


def test_a_pool_that_holds_sol_as_its_base_token_is_read_the_right_way_round():
    raw = buy(10 ** 6, tokens=100 * 10 ** 9, vault=10 ** 12, virtual=0)     # pay tokens and receive SOL
    fill = read_fill(pump_tx(raw, tokens=10 ** 12, vault=100 * 10 ** 9), POOL, TOKEN, SOL)
    assert fill.price == D('0.0001')


# ------------------------------------------------------------------------------------- Orca
def test_orca_prices_work_in_both_directions():
    assert exact_price(orca_tx(orca()), POOL, LOW, HIGH) == 16_000           # 16 units, with 9 and 6 decimals
    assert exact_price(orca_tx(orca(False)), POOL, HIGH, LOW) == D('0.0000625')


def test_orca_shows_the_fees_and_the_price_before_and_after():
    raw = orca(before=4, after=2, given=1_000_000, lp_fee=2_600, protocol_fee=400, got=8_000_000)
    fill = read_fill(orca_tx(raw), POOL, LOW, HIGH)
    assert (fill.price, fill.after) == (16_000, 4_000)
    assert (fill.given, fill.traded, fill.gross, fill.out) == (D('0.001'), D('0.000997'), D(8), D(8))
    assert fill.listed == (D('0.001'), D(8)) and fill.program == 'Orca'
    assert (fill.state_before, fill.state_after) == ((4 << 64,), (2 << 64,))
    refused(orca_tx(orca(before=4, after=4, given=1_000_000, lp_fee=3_000, got=16_000_000)), 'amounts traded',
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
    refused(orca_tx(orca(given=10, lp_fee=10, got=5)), 'cannot be used', LOW, HIGH)
    refused(orca_tx(orca(fee_in=1)), 'cannot be used', LOW, HIGH)
    refused(orca_tx(orca(fee_out=1)), 'cannot be used', LOW, HIGH)
    refused(orca_tx(orca()[:100]), 'too short', LOW, HIGH)


def test_longer_orca_records_still_work():
    assert exact_price(orca_tx(orca(appended=16)), POOL, LOW, HIGH) == 16_000


def test_an_orca_record_for_another_pool_is_never_used():
    refused(orca_tx(orca(pool=OTHER_POOL)), 'exactly one', LOW, HIGH)
    both = tx(log(ORCA, orca(), orca(before=9, after=9, pool=OTHER_POOL)), mints=(LOW, HIGH), decimals=(9, 6))
    assert exact_price(both, POOL, LOW, HIGH) == 16_000


# ------------------------------------------------------------------------------------- who wrote the record
def test_a_fake_record_from_another_program_is_ignored():
    refused(tx(log(FAKE, buy())), 'exactly one')
    refused(orca_tx(orca(), FAKE), 'exactly one', LOW, HIGH)
    refused(orca_tx(orca(), PUMPSWAP), 'exactly one', LOW, HIGH)
    both = [*log(FAKE, buy(virtual=10 ** 12)), *log(PUMPSWAP, buy())]
    assert exact_price(tx(both), POOL, SOL, TOKEN) == 10_000


def line(raw):
    return f'Program data: {base64.b64encode(raw).decode()}'


def test_a_fake_record_written_before_or_after_the_real_program_runs_is_ignored():
    fake, real = line(buy(virtual=10 ** 12)), line(buy())
    start, end = f'Program {FAKE} invoke [1]', f'Program {FAKE} success'
    inside = [f'Program {PUMPSWAP} invoke [2]', f'Program {PUMPSWAP} success']
    refused(tx([start, fake, *inside, end]), 'exactly one')
    refused(tx([start, *inside, fake, end]), 'exactly one')
    refused(tx([start, inside[0], f'Program {FAKE} invoke [3]', fake, end, inside[1], end]), 'exactly one')
    good = [start, fake, inside[0], real, inside[1], fake, end]
    assert exact_price(tx(good), POOL, SOL, TOKEN) == 10_000


def test_text_that_only_looks_like_a_program_starting_is_ignored():
    """Programs can write any text, but Solana always puts "Program log: " in front of it."""
    logs = [f'Program {FAKE} invoke [1]', f'Program log: Program {PUMPSWAP} invoke [2]', line(buy()),
            f'Program {FAKE} success']
    refused(tx(logs), 'exactly one')


@pytest.mark.parametrize('logs', [
    [f'Program {PUMPSWAP} invoke [2]', line(buy()), f'Program {PUMPSWAP} success'],
    [f'Program {FAKE} invoke [1]', f'Program {PUMPSWAP} invoke [1]', line(buy())],
    [f'Program {PUMPSWAP} invoke [1]', line(buy()), f'Program {FAKE} success'],
    [f'Program {PUMPSWAP} success', *log(PUMPSWAP, buy())],
    [*log(PUMPSWAP, buy()), 'Log truncated']])
def test_incomplete_logs_are_refused(logs):
    refused(tx(logs), 'not complete')


def test_there_must_be_exactly_one_record_for_the_pool():
    refused(tx(log(PUMPSWAP, buy(), buy())), 'exactly one')
    refused(tx(log(PUMPSWAP, buy(pool=OTHER_POOL))), 'exactly one')
    refused(tx(log(PUMPSWAP, b'short', BUY + bytes(10))), 'exactly one')
    assert exact_price(tx(log(PUMPSWAP, buy(), buy(pool=OTHER_POOL))), POOL, SOL, TOKEN) == 10_000


def test_records_that_cannot_be_read_are_skipped():
    logs = [f'Program {FAKE} invoke [1]', 'Program data: not base64!', line(b'ok'), f'Program {FAKE} success',
            line(b'nobody is running')]
    assert list(records(logs)) == [(FAKE, b'ok')]


def test_failed_transactions_and_missing_details_are_refused():
    good = pump_tx(buy())
    refused({'meta': {**good['meta'], 'err': 'x'}}, 'log is missing')
    for logs in (None, []):
        refused({'meta': {**good['meta'], 'logMessages': logs}}, 'log is missing')
    refused({}, 'log is missing')
    refused(good, 'both tokens', paid=key(4))
    refused(good, 'both tokens', paid=SOL, received=SOL)


# ------------------------------------------------------------------------------------- the pool after a trade
def test_the_numbers_after_a_trade_match_the_next_trades_numbers_before():
    """What the final test compares: a buy, then a sell priced on the pool the buy left behind."""
    first = read_fill(pump_tx(buy()), POOL, SOL, TOKEN)
    base, effective = first.state_after
    vault = effective - VIRTUAL
    second = read_fill(pump_tx(sell(tokens=base, vault=vault), tokens=base, vault=vault), POOL, TOKEN, SOL)
    assert second.state_before == first.state_after
    assert state_after(pump_tx(buy()), POOL) == first.state_after
    assert state_after(pump_tx(sell()), POOL) == read_fill(pump_tx(sell()), POOL, TOKEN, SOL).state_after


def test_the_last_record_counts_when_a_transaction_traded_twice():
    twice = tx(log(PUMPSWAP, buy(), sell()))
    assert state_after(twice, POOL) == read_fill(pump_tx(sell()), POOL, TOKEN, SOL).state_after
    assert state_after(orca_tx(orca(before=4, after=3)), POOL) == (3 << 64,)


def test_no_record_for_the_pool_means_no_numbers():
    assert state_after(tx(log(PUMPSWAP, buy(pool=OTHER_POOL))), POOL) is None
    assert state_after(tx(log(FAKE, buy())), POOL) is None
    assert state_after({'meta': {}}, POOL) is None


# ------------------------------------------------------------------------------------- pump.fun's launch curve
# Built field by field from the public layout (idl/pump.json in pump-fun/pump-public-docs), separately from the reader.
CURVE = str(Pubkey.from_bytes(curve_address(bytes(Pubkey.from_string(TOKEN)))))
# The curve prices as if it held 30 SOL and 1,073,000,000 tokens (6 decimals), as a new pump.fun curve does.
VSOL, VTOK, RTOK = 30 * 10 ** 9, 1_073_000_000 * 10 ** 6, 793_100_000 * 10 ** 6


def at_60_digits(work):
    """The reader works to 60 significant digits, so expected prices are worked out the same way."""
    with localcontext() as context:
        context.prec = 60
        return work()


START = at_60_digits(lambda: D(VTOK) / VSOL * 1000)  # tokens for 1 SOL before any buy


def curve_record(*, sol, tokens, buy, vsol, vtok, rtok, mint=TOKEN, fee_bps=95, fee=None, creator_bps=30,
                 creator_fee=None, name='buy', cashback=0, shareholders=0, quote=None, quote_fee=0, block0=0,
                 appended=0, stop_after=None, trader=None):
    """Every field in the public layout, in order. `stop_after` makes an older, shorter record."""
    fee = ceil(sol, fee_bps) if fee is None else fee
    creator_fee = ceil(sol, creator_bps) if creator_fee is None else creator_fee
    fields = [('mint', bytes(Pubkey.from_string(mint))), ('sol', u(sol)), ('tokens', u(tokens)), ('buy', bytes([buy])),
              ('user', bytes(32) if trader is None else bytes(Pubkey.from_string(trader))),
              ('timestamp', u(1_790_000_000)), ('virtual sol', u(vsol)),
              ('virtual tokens', u(vtok)), ('real sol', u(vsol - VSOL if vsol > VSOL else 0)), ('real tokens', u(rtok)),
              ('fee recipient', bytes(32)), ('fee bps', u(fee_bps)), ('fee', u(fee)), ('creator', bytes(32)),
              ('creator bps', u(creator_bps)), ('creator fee', u(creator_fee)), ('volume', bytes(1 + 8 * 4)),
              ('name', u(len(name), 4) + name.encode()), ('mayhem', bytes(1)), ('cashback', u(0) + u(cashback)),
              ('buyback', u(5000) + u(fee // 2)), ('shareholders', u(shareholders, 4) + bytes(34 * shareholders)),
              ('quote mint', bytes(32) if quote is None else bytes(Pubkey.from_string(quote))),
              ('quote numbers', u(sol) + u(vsol) + u(0) + u(0) + u(0) + u(0)), ('quote fee', u(quote_fee)),
              ('block0', u(block0)), ('appended', bytes(appended))]
    out = bytearray(TRADE)
    for label, data in fields:
        out += data
        if label == stop_after:
            break
    return bytes(out)


def curve_buy(sol=10 ** 9, *, vsol=VSOL, vtok=VTOK, rtok=RTOK, tokens=None, **changes):
    tokens = vtok * sol // (vsol + sol) if tokens is None else tokens
    fields = dict(sol=sol, tokens=tokens, buy=1, vsol=vsol + sol, vtok=vtok - tokens, rtok=rtok - tokens)
    return curve_record(**{**fields, **changes})


def curve_sell(tokens=10 ** 13, *, vsol=VSOL + 10 ** 9, vtok=VTOK, rtok=RTOK, sol=None, **changes):
    sol = vsol * tokens // (vtok + tokens) if sol is None else sol
    fields = dict(sol=sol, tokens=tokens, buy=0, vsol=vsol - sol, vtok=vtok + tokens, rtok=rtok + tokens, name='sell')
    return curve_record(**{**fields, **changes})


def curve_tx(raw, *, held_back=CURVE_HELD_BACK, program=PUMPFUN, owner=None, extra_rows=()):
    """The curve's token account after the trade, as Solana shows it. The curve holds plain SOL, so SOL has none."""
    rtok = int.from_bytes(raw[8 + 32 + 8 + 8 + 1 + 32 + 8 + 8 + 8 + 8:][:8], 'little')
    row = {'accountIndex': 1, 'mint': TOKEN, 'owner': CURVE if owner is None else owner,
           'uiTokenAmount': {'amount': str(rtok + held_back), 'decimals': 6}}
    return {'meta': {'err': None, 'logMessages': log(program, raw), 'preTokenBalances': [],
                     'postTokenBalances': [row, *extra_rows]}}


def curve_refused(transaction, text, paid=SOL, received=TOKEN):
    with pytest.raises(NoPrice, match=text):
        read_fill(transaction, CURVE, paid, received)


@pytest.mark.parametrize('sol', [10 ** 6, 10 ** 9, 50 * 10 ** 9])
def test_a_pumpfun_buy_uses_the_price_before_the_swap(sol):
    """The price must not depend on the size of the swap: 1 SOL is worth 35,766,666.67 tokens before any buy."""
    assert exact_price(curve_tx(curve_buy(sol)), CURVE, SOL, TOKEN) == START


def test_a_pumpfun_buy_pays_both_fees_on_top_of_the_sol_swapped():
    fill = read_fill(curve_tx(curve_buy()), CURVE, SOL, TOKEN)
    tokens = VTOK * 10 ** 9 // (VSOL + 10 ** 9)
    assert (fill.given, fill.traded) == (D('1.0125'), D(1))      # 0.95% protocol fee and 0.30% creator fee
    assert fill.gross == fill.out == D(tokens).scaleb(-6)
    assert fill.listed == (D(1), D(tokens).scaleb(-6))           # CoinGecko lists the amounts before fees
    assert fill.program == 'pump.fun'
    assert fill.state_before == (VTOK, VSOL) and fill.state_after == (VTOK - tokens, VSOL + 10 ** 9)
    with localcontext() as context:
        context.prec = 60
        assert fill.after == D(VTOK - tokens) / (VSOL + 10 ** 9) * 1000 < fill.price


def test_a_pumpfun_sell_takes_both_fees_from_the_sol_out():
    vsol = VSOL + 10 ** 9
    fill = read_fill(curve_tx(curve_sell()), CURVE, TOKEN, SOL)
    sol = vsol * 10 ** 13 // (VTOK + 10 ** 13)
    assert fill.given == fill.traded == D(10_000_000)
    assert fill.gross == D(sol).scaleb(-9) and fill.out == D(sol - ceil(sol, 95) - ceil(sol, 30)).scaleb(-9)
    assert fill.listed == (D(10_000_000), D(sol).scaleb(-9))
    assert fill.price == at_60_digits(lambda: D(vsol) / VTOK / 1000)
    assert fill.state_before == (VTOK, vsol) and fill.state_after == (VTOK + 10 ** 13, vsol - sol)


@pytest.mark.parametrize('stop_after', ['name', 'buyback', 'shareholders', 'quote mint', 'block0', None])
def test_older_and_newer_pumpfun_records_are_read_from_the_start(stop_after):
    raw = curve_buy(stop_after=stop_after, appended=0 if stop_after else 16)
    assert exact_price(curve_tx(raw), CURVE, SOL, TOKEN) == START


def test_shareholders_are_skipped_so_the_fields_after_them_are_read_right():
    assert exact_price(curve_tx(curve_buy(shareholders=2)), CURVE, SOL, TOKEN) == START
    curve_refused(curve_tx(curve_buy(shareholders=2, quote=key(11))), 'priced in a token other than SOL')


@pytest.mark.parametrize('cut', [1, 9, 30])
def test_a_pumpfun_record_cut_in_the_middle_of_a_field_is_refused(cut):
    raw = curve_buy(stop_after='quote mint')
    curve_refused(curve_tx(raw[:-cut]), 'too short')


def test_a_curve_priced_in_another_token_is_refused_but_wrapped_sol_is_fine():
    curve_refused(curve_tx(curve_buy(quote=key(11))), 'priced in a token other than SOL')
    assert exact_price(curve_tx(curve_buy(quote=SOL)), CURVE, SOL, TOKEN) == START


@pytest.mark.parametrize('change', [dict(cashback=1), dict(quote_fee=1), dict(block0=1)])
def test_fees_or_refunds_we_cannot_read_yet_are_refused(change):
    curve_refused(curve_tx(curve_buy(**change)), 'fee or refund')


def test_the_curves_token_account_must_match_the_record():
    curve_refused(curve_tx(curve_buy(), held_back=CURVE_HELD_BACK + 1), 'does not match the pool')
    curve_refused(curve_tx(curve_buy(), owner=key(12)), 'does not match the pool')
    twin = {'accountIndex': 2, 'mint': TOKEN, 'owner': CURVE, 'uiTokenAmount': {'amount': '5', 'decimals': 6}}
    curve_refused(curve_tx(curve_buy(), extra_rows=[twin]), 'more than one account')


@pytest.mark.parametrize('tokens', [VTOK * 10 ** 9 // (VSOL + 10 ** 9) + 10 ** 9,
                                    VTOK * 10 ** 9 // (VSOL + 10 ** 9) // 2])
def test_pumpfun_amounts_must_fit_the_curve(tokens):
    """Rounding of up to 2 lamports is allowed, as for PumpSwap. At this price that is about 0.07 tokens."""
    curve_refused(curve_tx(curve_buy(tokens=tokens)), 'does not agree')


@pytest.mark.parametrize('change', [dict(fee=ceil(10 ** 9, 95) + 2), dict(creator_fee=0), dict(fee_bps=10_001)])
def test_pumpfun_fees_must_match_their_rates(change):
    curve_refused(curve_tx(curve_buy(**change)), 'fees cannot be used')


def test_a_pumpfun_record_for_another_token_or_from_another_program_is_never_used():
    curve_refused(curve_tx(curve_buy(mint=key(13))), 'exactly one')
    curve_refused(curve_tx(curve_buy(), program=FAKE), 'exactly one')
    curve_refused(curve_tx(curve_buy()), 'other direction', paid=TOKEN, received=SOL)
    curve_refused(curve_tx(curve_sell()), 'other direction')


def test_the_state_after_a_pumpfun_trade_is_the_next_trades_state_before():
    first = curve_buy()
    tokens = VTOK * 10 ** 9 // (VSOL + 10 ** 9)
    later = curve_buy(10 ** 8, vsol=VSOL + 10 ** 9, vtok=VTOK - tokens, rtok=RTOK - tokens)
    assert state_after(curve_tx(first), CURVE) == read_fill(curve_tx(later), CURVE, SOL, TOKEN).state_before
    assert state_after(curve_tx(first), POOL) is None


def test_a_pumpfun_sell_whose_fees_take_everything_is_refused():
    """40,000 of the smallest token units pay out 1 lamport, and the two fees round up to 1 lamport each."""
    curve_refused(curve_tx(curve_sell(40_000)), 'amounts cannot be used', paid=TOKEN, received=SOL)
