"""Where did I get better execution: the trader's own swaps, compared like for like."""
from decimal import Decimal as D

import pytest

from swapcost.execution import MIN_SWAPS, Item, compare, size_band
from swapcost.gecko import Pool
from swapcost.report import iso

SOL, BONK = 'So11111111111111111111111111111111111111112', 'BONK'
A, B, C = 'poolA', 'poolB', 'poolC'


def swap(n, pools=(A,), value='50', fees='0.003', impact='0.01', other='0', moved=None, paid=SOL, received=BONK,
         time=1_700_000_000):
    shares = {'fees': D(fees), 'impact': D(impact), 'other': D(other)}
    shares['total'] = sum(shares.values())
    return Item(f'tx{n}{"".join(pools)}', time + n * 60, paid, received, None if value is None else D(value),
                tuple(pools), tuple('PumpSwap' for _ in pools), shares, None if moved is None else D(moved))


@pytest.mark.parametrize('value, band', [(D('0.5'), 0), (D('1'), 0), (D('9.99'), 0), (D('10'), 1), (D('99'), 1),
                                         (D('100'), 2), (D('25000'), 4)])
def test_swaps_of_similar_size_share_a_band(value, band):
    assert size_band(value) == band


def test_two_places_with_enough_swaps_are_compared_by_their_medians():
    items = [swap(i, (A,), impact='0.02') for i in range(3)] + [swap(i, (B,), impact='0.005') for i in range(4)]
    items[0] = swap(0, (A,), impact='0.5')   # one odd swap does not decide it: medians, not averages
    pools = {B: Pool(B, 'pumpswap', 'BONK / SOL', (BONK, SOL), D('123456.78'), 1_765_000_000)}
    found = compare(items, pools, iso)
    [group] = found['groups']
    assert (group['paid'], group['received'], group['band'], group['low'], group['high']) == (SOL, BONK, 1, '10', '100')
    assert group['swaps'] == 7 and group['left_out'] == 0 and group['lowest'] == B
    best, other = group['places']
    assert best['key'] == B and best['swaps'] == 4 and best['median'] == {'fees': '0.3', 'impact': '0.5', 'other': '0',
                                                                         'total': '0.8'}
    assert other['median']['impact'] == '2' and other['median']['total'] == '2.3'
    assert best['liquidity'] == {'usd': '123457', 'at': '2025-12-06T05:46:40Z'} and other['liquidity'] is None
    assert best['from'] == iso(1_700_000_000) and best['to'] == iso(1_700_000_000 + 3 * 60)


def test_too_few_swaps_in_a_place_are_never_compared():
    items = [swap(i, (A,)) for i in range(MIN_SWAPS)] + [swap(i, (B,)) for i in range(MIN_SWAPS - 1)]
    found = compare(items, {}, iso)
    assert found['groups'] == [] and found['too_few'] == 1 and found['one_place'] == 0


def test_a_third_place_with_too_few_swaps_is_left_out_but_counted():
    items = ([swap(i, (A,)) for i in range(3)] + [swap(i, (B,)) for i in range(3)] + [swap(0, (C,))])
    [group] = compare(items, {}, iso)['groups']
    assert [p['key'] for p in group['places']] == [A, B] and group['left_out'] == 1 and group['swaps'] == 7


def test_each_direction_and_each_size_is_its_own_group():
    items = ([swap(i, (A,)) for i in range(3)] + [swap(i, (B,), paid=BONK, received=SOL) for i in range(3)]
             + [swap(i, (B,), value='500') for i in range(3)])
    found = compare(items, {}, iso)
    assert found['groups'] == [] and found['one_place'] == 3


def test_a_route_through_several_pools_is_one_place_and_has_no_liquidity():
    items = [swap(i, (A,)) for i in range(3)] + [swap(i, (A, B), impact='0.004') for i in range(3)]
    [group] = compare(items, {A: Pool(A, 'pumpswap', 'X', (BONK, SOL), D(5), 1)}, iso)['groups']
    route = next(p for p in group['places'] if p['key'] == f'{A}/{B}')
    assert route['pools'] == [A, B] and route['liquidity'] is None and group['lowest'] == f'{A}/{B}'


def test_market_movement_is_a_separate_median_of_the_swaps_where_it_was_measured():
    items = ([swap(0, (A,), moved='0.01'), swap(1, (A,), moved='0.03'), swap(2, (A,))]
             + [swap(i, (B,)) for i in range(3)])
    [group] = compare(items, {}, iso)['groups']
    place = {p['key']: p for p in group['places']}
    assert place[A]['moved'] == {'median': '2', 'swaps': 2} and place[B]['moved'] is None
    assert place[A]['median']['total'] == place[B]['median']['total']   # movement is never part of the cost


def test_a_tie_names_no_place_and_swaps_without_a_dollar_value_are_counted_apart():
    items = [swap(i, (A,)) for i in range(3)] + [swap(i, (B,)) for i in range(3)] + [swap(9, (C,), value=None)]
    found = compare(items, {}, iso)
    assert found['groups'][0]['lowest'] is None and found['unvalued'] == 1 and found['measured'] == 7


def test_a_difference_too_small_to_show_names_no_place():
    items = [swap(i, (A,), impact='0.01') for i in range(3)] + [swap(i, (B,), impact='0.010004') for i in range(3)]
    [group] = compare(items, {}, iso)['groups']
    assert group['places'][0]['key'] == A and group['lowest'] is None
