"""The cost and its parts. Every expected number was worked out by hand."""
import random
from decimal import Decimal as D
from decimal import localcontext

import pytest

from swapcost.cost import Candle, NoPrice, Parts, candle_before, split
from swapcost.exact import Fill

T = 1_790_000_000


def fill(price, given, traded, gross, out, rounding='0.000001'):
    return Fill('PumpSwap', D(price), D(price), D(given), D(traded), D(gross), D(out), (D(given), D(out)),
                D(rounding), (1,), (1,))


def check(parts, total):
    assert parts.total == parts.fees + parts.impact + parts.other == D(total)


# ------------------------------------------------------------------------------------- one pool
def test_a_buy_with_fees_taken_from_what_was_paid():
    """1.012 SOL paid, 1 SOL swapped at 10,000 tokens per SOL, and 9,900 tokens received."""
    parts = split(D('1.012'), D(9900), [fill(10_000, '1.012', 1, 9900, 9900)])
    assert parts == Parts(expected=D(10_120), fees=D(120), impact=D(100), other=D(0))
    check(parts, 220)
    assert parts.share(parts.fees) == D(120) / D(10_120)


def test_a_sell_with_fees_taken_from_what_was_received():
    """10,000 tokens at 0.0001 SOL each, the pool gives 0.99 SOL and keeps 0.0099 SOL in fees."""
    parts = split(D(10_000), D('0.9801'), [fill('0.0001', 10_000, 10_000, '0.99', '0.9801')])
    assert parts == Parts(expected=D(1), fees=D('0.0099'), impact=D('0.01'), other=D(0))


def test_an_app_fee_taken_before_or_after_the_pool_is_another_cost():
    before = split(D('1.0221'), D(9900), [fill(10_000, '1.012', 1, 9900, 9900)])
    assert (before.fees, before.impact, before.other) == (D(120), D(100), D(101))
    after = split(D('1.012'), D(9801), [fill(10_000, '1.012', 1, 9900, 9900)])
    assert (after.fees, after.impact, after.other) == (D(120), D(100), D(99))


def test_a_swap_with_no_costs_costs_nothing():
    assert split(D(1), D(5), [fill(5, 1, 1, 5, 5)]) == Parts(D(5), D(0), D(0), D(0))


# ------------------------------------------------------------------------------------- several pools
def test_two_pools_in_a_row():
    """SOL to USDC at 150, then USDC to a token at 2 tokens per USDC."""
    first = fill(150, 1, '0.99', '148', '148')            # 0.01 SOL in fees, and 0.5 USDC of price impact
    second = fill(2, '148', '147', 293, 290)              # 1 USDC and 3 tokens in fees, 1 token of impact
    parts = split(D(1), D(290), [first, second])
    assert parts.expected == D(300)
    assert parts.fees == D('0.01') * 300 + 1 * 2 + 3      # 3 + 2 + 3 tokens
    assert parts.impact == D('0.99') * 300 - 148 * 2 + 147 * 2 - 293
    assert parts.other == 0
    check(parts, 10)


def test_money_left_between_two_pools_is_another_cost():
    first = fill(150, 1, 1, 150, 150)
    second = fill(2, 149, 149, 298, 298)                  # 1 USDC was not passed on
    parts = split(D(1), D(298), [first, second])
    assert (parts.fees, parts.impact, parts.other) == (D(0), D(0), D(2))


@pytest.mark.parametrize('seed', range(40))
def test_the_parts_always_add_up_exactly(seed):
    chance = random.Random(seed)
    fills, amount = [], D(chance.randint(1, 10 ** 6)) / 1000
    paid = amount * (1 + D(chance.randint(0, 40)) / 1000)
    for _ in range(chance.randint(1, 4)):
        price = D(chance.randint(1, 10 ** 9)) / D(chance.randint(1, 10 ** 6))
        traded = amount * (1 - D(chance.randint(0, 30)) / 1000)
        gross = traded * price * (1 - D(chance.randint(0, 50)) / 1000)
        out = gross * (1 - D(chance.randint(0, 20)) / 1000)
        fills.append(fill(price, amount, traded, gross, out))
        amount = out * (1 - D(chance.randint(0, 5)) / 1000)
    received = amount
    with localcontext() as context:
        context.prec = 60
        parts = split(paid, received, fills)
        assert abs(parts.expected - received - parts.total) <= parts.expected * D('1e-45')
        assert parts.fees >= 0 and parts.impact >= 0 and parts.other >= 0


# ------------------------------------------------------------------------------------- when we refuse
def test_money_from_someone_else_is_refused():
    one = [fill(10_000, '1.012', 1, 9900, 9900)]
    with pytest.raises(NoPrice, match='Someone else paid'):
        split(D('1.011'), D(9900), one)
    with pytest.raises(NoPrice, match='received more'):
        split(D('1.012'), D(9901), one)
    with pytest.raises(NoPrice, match='added between'):
        split(D(1), D(298), [fill(150, 1, 1, 150, 150), fill(2, 151, 151, 302, 302)])


def test_more_than_five_percent_going_elsewhere_is_refused():
    """Found with real data: most of a pool's output went on to another program or account."""
    one = [fill(10_000, 1, 1, 10_000, 10_000)]
    assert split(D(1), D(9500), one).other == 500                            # exactly 5% is allowed
    with pytest.raises(NoPrice, match='More than 5%'):
        split(D(1), D('9499.99'), one)
    with pytest.raises(NoPrice, match='More than 5%'):
        split(D('1.06'), D(10_000), one)


def test_a_pool_that_gave_more_than_its_price_allows_is_refused():
    assert split(D(1), D('10000.001'), [fill(10_000, 1, 1, '10000.001', '10000.001')]).impact == D('-0.001')
    with pytest.raises(NoPrice, match='more than their own prices'):
        split(D(1), D(10_001), [fill(10_000, 1, 1, 10_001, 10_001)])


@pytest.mark.parametrize('bad', [fill(0, 1, 1, 1, 1), fill(1, 1, 2, 1, 1), fill(1, 1, 0, 1, 1),
                                 fill(1, 1, 1, 1, 2), fill(1, 1, 1, 1, 0)])
def test_unusable_pool_amounts_are_refused(bad):
    with pytest.raises(NoPrice):
        split(D(1), D('0.5'), [bad])
    with pytest.raises(NoPrice, match='no pools'):
        split(D(1), D(1), [])


# ------------------------------------------------------------------------------------- CoinGecko's price
def candle(end, close='150', length=1, low=None, high=None):
    return Candle(end - length, length, D(high or close), D(low or close), D(close))


def test_a_candle_that_could_include_the_swap_is_never_used():
    good = candle(T - 1, '150')
    assert candle_before([candle(T + 1, '1'), candle(T, '2'), good, candle(T - 2, '3')], T, 60) is good
    with pytest.raises(NoPrice, match='from before'):
        candle_before([candle(T), candle(T + 1), candle(T + 14, length=15)], T, 60)
    with pytest.raises(NoPrice, match='from before'):
        candle_before([], T, 60)


def test_the_order_of_the_candles_does_not_matter():
    candles = [candle(T - 31), candle(T - 1), candle(T - 16)]
    assert candle_before(candles, T, 60) is candle_before(candles[::-1], T, 60) is candles[1]


def test_old_prices_are_not_used():
    assert candle_before([candle(T - 60)], T, 60).end == T - 60
    with pytest.raises(NoPrice, match='too old'):
        candle_before([candle(T - 61)], T, 60)


@pytest.mark.parametrize('low, close, high', [('0', '0', '0'), ('-1', '1', '2'), ('2', '1', '3'), ('1', '4', '3')])
def test_candles_that_do_not_make_sense_are_not_used(low, close, high):
    with pytest.raises(NoPrice, match='make sense'):
        candle_before([candle(T - 5, close, low=low, high=high), candle(T - 20)], T, 60)
