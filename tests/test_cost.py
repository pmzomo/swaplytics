"""The cost calculation. Every expected number was worked out by hand."""
from decimal import Decimal as D

import pytest

from swapcost.cost import Candle, NoPrice, candle_before, measure, total

T = 1_790_000_000


def candle(end, close='150', length=15, low=None, high=None):
    return Candle(end - length, length, D(high or close), D(low or close), D(close))


def test_the_example_in_the_plan():
    cost = measure(D(10), D('1488.20'), D('149.70'), D(1), D('0.10'))
    assert (cost.expected, cost.shortfall, cost.usd) == (D(1497), D('8.80'), D('8.80'))
    assert round(cost.percent, 2) == D('0.59') and cost.margin_usd == D('1.497') and cost.measurable


def test_both_prices_are_used():
    cost = measure(D(300), D('1.9'), D('0.99'), D('148.5'), D(0))           # 297 dollars buys 2 SOL
    assert (cost.expected, cost.shortfall, cost.percent, cost.usd) == (D(2), D('0.1'), D(5), D('14.85'))


def test_10_a_better_price_is_shown_as_a_gain():
    cost = measure(D(1), D(101), D(100), D(1), D('0.5'))
    assert (cost.shortfall, cost.percent, cost.usd) == (D(-1), D(-1), D(-1)) and cost.measurable


@pytest.mark.parametrize('received, measurable', [('99.4', True), ('99.5', False), ('99.6', False), ('100', False),
                                                  ('100.5', False), ('100.6', True)])
def test_differences_inside_the_margin_are_too_small_to_measure(received, measurable):
    assert measure(D(1), D(received), D(100), D(1), D('0.5')).measurable is measurable


@pytest.mark.parametrize('position', range(4))
@pytest.mark.parametrize('bad', ['0', '-1', 'NaN', 'Infinity'])
def test_missing_amounts_and_prices_never_become_a_cost(position, bad):
    values = [D(1)] * 4
    values[position] = D(bad)
    with pytest.raises(NoPrice):
        measure(*values, D(0))


@pytest.mark.parametrize('margin', ['-0.1', 'NaN', 'Infinity'])
def test_the_margin_must_make_sense(margin):
    with pytest.raises(ValueError, match='margin'):
        measure(D(1), D(1), D(1), D(1), D(margin))


# ------------------------------------------------------------------------------------- choosing the price
def test_a_candle_that_could_include_the_swap_is_never_used():
    good = candle(T - 1, '150')
    assert candle_before([candle(T + 15, '1'), candle(T, '2'), good, candle(T - 16, '3')], T, 60) is good
    with pytest.raises(NoPrice, match='from before'):
        candle_before([candle(T), candle(T + 1), candle(T + 14)], T, 60)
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


# ------------------------------------------------------------------------------------- totals
def test_totals_include_gains_and_small_differences_and_add_the_margins():
    costs = [measure(D(1), D(r), D(100), D(1), D('0.5')) for r in ('98', '100.2', '101')]
    result = total(costs, 2)
    assert (result.usd, result.margin_usd) == (D('0.8'), D('1.5'))           # 2 - 0.2 - 1, and 0.5 three times
    assert (result.measured, result.too_small, result.skipped, result.complete) == (3, 1, 2, False)


def test_an_empty_total_is_zero_but_never_hides_what_was_skipped():
    assert total([], 0).complete and total([], 0).usd == 0
    assert not total([], 1).complete
    with pytest.raises(ValueError, match='skipped'):
        total([], -1)
