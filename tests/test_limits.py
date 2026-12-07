"""The trader's limit, every trade's states, and comparing prices. A limit is only shown when it is the trader's own."""
import base64
from decimal import Decimal as D
from decimal import localcontext

import pytest
from solders.pubkey import Pubkey

from swapcost.cost import NoPrice
from swapcost.exact import (
    BUY,
    CURVE_LIMITS,
    PUMPFUN,
    PUMPSWAP,
    SELL,
    base58,
    price_ratio,
    read_fill,
    state_after,
    trades_in,
)
from swapcost.swaps import SOL

from .test_exact import (
    CURVE,
    POOL,
    TOKEN,
    TOKENS,
    VSOL,
    VTOK,
    buy,
    ceil,
    curve_buy,
    curve_sell,
    curve_tx,
    key,
    log,
    pump_tx,
    sell,
)

ROUTER = key(99)
TRADER = key(77)


def routed(program, *raws):
    """The pool's program, run by another program: the limit it was given is the router's, not the trader's."""
    return [f'Program {ROUTER} invoke [1]', f'Program {program} invoke [2]',
            *[f'Program data: {base64.b64encode(raw).decode()}' for raw in raws],
            f'Program {program} success', f'Program {ROUTER} success']


def share_left(limit, actual, most=False):
    """The expected room, worked out at the reader's precision."""
    with localcontext() as context:
        context.prec = 60
        return D(limit) / actual - 1 if most else 1 - D(limit) / actual


def total_paid(cost_quote=10 ** 9):
    return cost_quote + ceil(cost_quote, 20) + ceil(cost_quote, 5) + ceil(cost_quote, 95)


# ------------------------------------------------------------------------------------- PumpSwap
@pytest.mark.parametrize('name', ['buy', 'buy_v2'])
def test_a_direct_buy_with_a_most_to_pay_shows_how_much_more_it_would_have_paid(name):
    limit = total_paid() * 105 // 100
    fill = read_fill(pump_tx(buy(name=name, limit=limit)), POOL, SOL, TOKEN)
    assert fill.room == share_left(limit, total_paid(), most=True) and D('0.0499') < fill.room <= D('0.05')
    assert fill.forward is True


@pytest.mark.parametrize('name', ['buy_exact_quote_in', 'buy_exact_quote_in_v2'])
def test_a_direct_buy_with_an_amount_to_spend_shows_how_many_fewer_tokens_it_would_have_taken(name):
    out = TOKENS * 10 ** 9 // (100 * 10 ** 9 + 10 ** 9)
    fill = read_fill(pump_tx(buy(name=name, minimum=out * 97 // 100)), POOL, SOL, TOKEN)
    assert fill.room == share_left(out * 97 // 100, out)


def test_a_direct_sale_shows_how_much_less_it_would_have_taken():
    raw = sell()
    out = int.from_bytes(raw[8 + 8 * 13:8 + 8 * 14], 'little')  # the trader's own amount: the last number before the
    # pool's address
    fill = read_fill(pump_tx(sell(limit=out * 98 // 100)), POOL, TOKEN, SOL)
    assert fill.room == share_left(out * 98 // 100, out) and fill.forward is False


def test_no_limit_at_all_is_a_room_of_everything():
    assert read_fill(pump_tx(sell(limit=0)), POOL, TOKEN, SOL).room == 1


def test_a_limit_through_another_program_is_never_shown():
    """In the final test's sample, routers passed PumpSwap limits that said nothing about the trader's."""
    tx = pump_tx(buy(name='buy', limit=total_paid() * 2))
    tx['meta']['logMessages'] = routed(PUMPSWAP, buy(name='buy', limit=total_paid() * 2))
    assert read_fill(tx, POOL, SOL, TOKEN).room is None


def test_a_limit_that_was_not_kept_means_the_record_is_not_read_as_we_think():
    assert read_fill(pump_tx(buy(name='buy', limit=total_paid() - 1)), POOL, SOL, TOKEN).room is None


def test_an_instruction_we_do_not_know_has_no_limit():
    assert read_fill(pump_tx(buy(name='multi_hop_swap', limit=10 ** 18)), POOL, SOL, TOKEN).room is None


# ------------------------------------------------------------------------------------- pump.fun's curve
def encode(data: bytes) -> str:
    alphabet = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'
    number, text = int.from_bytes(data, 'big'), ''
    while number:
        number, rest = divmod(number, 58)
        text = alphabet[rest] + text
    return '1' * (len(data) - len(data.lstrip(b'\0'))) + text


def instruction(name, first, second):
    discriminator = next(d for d, (n, _) in CURVE_LIMITS.items() if n == name)
    return {'programId': PUMPFUN, 'data': encode(discriminator + first.to_bytes(8, 'little')
                                                 + second.to_bytes(8, 'little') + b'\0\0')}


def with_instructions(tx, *items):
    return {**tx, 'transaction': {'message': {'instructions': list(items)}}}


SOL_IN = 10 ** 9
TOKENS_OUT = VTOK * SOL_IN // (VSOL + SOL_IN)
FEES = ceil(SOL_IN, 95) + ceil(SOL_IN, 30)


def test_a_direct_pumpfun_buy_shows_how_much_more_it_would_have_paid():
    most = (SOL_IN + FEES) * 110 // 100
    tx = with_instructions(curve_tx(curve_buy()), instruction('buy', TOKENS_OUT, most))
    fill = read_fill(tx, CURVE, SOL, TOKEN)
    assert fill.room == share_left(most, SOL_IN + FEES, most=True) and fill.forward is True


def test_a_direct_pumpfun_buy_with_an_amount_to_spend():
    tx = with_instructions(curve_tx(curve_buy(name='buy_exact_sol_in')),
                           instruction('buy_exact_sol_in', SOL_IN + FEES, TOKENS_OUT * 90 // 100))
    assert read_fill(tx, CURVE, SOL, TOKEN).room == share_left(TOKENS_OUT * 90 // 100, TOKENS_OUT)


def test_a_direct_pumpfun_sale():
    raw = curve_sell()
    sol = int.from_bytes(raw[40:48], 'little')
    net = sol - ceil(sol, 95) - ceil(sol, 30)
    tx = with_instructions(curve_tx(raw), instruction('sell', 10 ** 13, net * 95 // 100))
    assert read_fill(tx, CURVE, TOKEN, SOL).room == share_left(net * 95 // 100, net)


@pytest.mark.parametrize('items', [
    [instruction('sell', TOKENS_OUT, 1)],                                    # another kind of instruction
    [instruction('buy', TOKENS_OUT + 1, 2 * 10 ** 9)],                        # for a different amount
    [instruction('buy', TOKENS_OUT, 2 * 10 ** 9), instruction('buy', TOKENS_OUT, 3 * 10 ** 9)],  # two of them
    [instruction('buy', TOKENS_OUT, SOL_IN)],                                 # a limit that was not kept
    [{'programId': PUMPFUN}],                                                 # no data
])
def test_a_pumpfun_limit_must_belong_to_this_trade(items):
    tx = with_instructions(curve_tx(curve_buy()), *items)
    assert read_fill(tx, CURVE, SOL, TOKEN).room is None


def test_a_pumpfun_limit_through_another_program_is_never_shown():
    tx = with_instructions(curve_tx(curve_buy()), instruction('buy', TOKENS_OUT, 2 * 10 ** 9))
    tx['meta']['logMessages'] = routed(PUMPFUN, curve_buy())
    assert read_fill(tx, CURVE, SOL, TOKEN).room is None


def test_base58_turns_back_into_the_same_bytes():
    for number in (0, 1, 200, 2 ** 255 + 12345):
        raw = number.to_bytes(32, 'big')
        assert base58(str(Pubkey.from_bytes(raw))) == raw
    with pytest.raises(NoPrice):
        base58('0OIl')


# ------------------------------------------------------------------------------------- every trade in a pool
def test_trades_in_a_pool_are_listed_in_order_with_their_traders():
    first, second = buy(trader=TRADER), sell(trader=key(78))
    trades = trades_in({'meta': {'err': None, 'logMessages': log(PUMPSWAP, first, second)}}, POOL)
    assert [(t.program, t.forward, t.trader) for t in trades] == [('PumpSwap', True, TRADER),
                                                                  ('PumpSwap', False, key(78))]
    fill = read_fill(pump_tx(first), POOL, SOL, TOKEN)
    assert (trades[0].before, trades[0].after) == (fill.state_before, fill.state_after)
    assert state_after({'meta': {'err': None, 'logMessages': log(PUMPSWAP, first, second)}}, POOL) == trades[1].after


def test_curve_trades_have_their_states_and_traders():
    trades = trades_in({'meta': {'err': None, 'logMessages': log(PUMPFUN, curve_buy(trader=TRADER))}}, CURVE)
    fill = read_fill(curve_tx(curve_buy()), CURVE, SOL, TOKEN)
    assert trades[0].trader == TRADER and (trades[0].before, trades[0].after) == (fill.state_before, fill.state_after)


def test_a_failed_transaction_traded_nothing_and_a_missing_log_is_unknown():
    assert trades_in({'meta': {'err': {'x': 1}, 'logMessages': log(PUMPSWAP, buy())}}, POOL) == []
    with pytest.raises(NoPrice):
        trades_in({'meta': {'err': None}}, POOL)
    assert trades_in({'meta': {'err': None, 'logMessages': log(PUMPSWAP, buy(pool=key(8)))}}, POOL) == []


def test_comparing_prices_follows_the_traders_direction():
    fill = read_fill(pump_tx(buy()), POOL, SOL, TOKEN)
    with localcontext() as context:
        context.prec = 60
        after_buy = price_ratio('PumpSwap', True, fill.state_after, fill.state_before)
        assert after_buy < 1                                                    # a buy makes the next buy dearer
        assert price_ratio('PumpSwap', False, fill.state_after, fill.state_before) == 1 / after_buy
        assert price_ratio('PumpSwap', True, fill.state_before, fill.state_before) == 1
        assert price_ratio('Orca', True, (2 << 64,), (1 << 64,)) == 4             # Orca keeps the square root
        assert price_ratio('Orca', False, (2 << 64,), (1 << 64,)) == D('0.25')


def test_the_records_kinds_are_what_the_reader_expects():
    assert BUY != SELL and len(CURVE_LIMITS) == 9
