"""What to do next: each rule from the swap's own numbers, and CoinGecko's pools today."""
import time
from decimal import Decimal as D
from decimal import localcontext

import pytest

from swapcost import advice
from swapcost.advice import (
    APP,
    BLOCK,
    DEEPER,
    LIMIT,
    MOVING,
    SIZE,
    Advice,
    deeper_pool,
    for_swap,
    keep_under,
    summary,
)
from swapcost.exact import read_fill
from swapcost.gecko import Pool, _pool_from, _pool_to, dex_name, parse_pool
from swapcost.movement import Movement
from swapcost.swaps import SOL

from .test_exact import CURVE as CURVE_POOL
from .test_exact import EFFECTIVE, POOL, TOKEN, buy, curve_buy, curve_tx, key, pump_tx
from .test_exact import VSOL as CURVE_SOL
from .test_sources import gecko, reply

BIG = read_fill(pump_tx(buy(10 * 10 ** 9)), POOL, SOL, TOKEN)  # 10 SOL into a pool priced on 100 SOL: about 9% impact


def test_keep_under_is_the_amount_that_moves_a_simple_pool_by_one_percent():
    """For a simple pool, price impact is t / (R + t). R is the pool's SOL, 100 here, so 1% is 100 / 99 SOL."""
    with localcontext() as context:
        context.prec = 60
        assert abs(keep_under(BIG) - D(EFFECTIVE).scaleb(-9) / 99) < D('1e-6')
        curve = read_fill(curve_tx(curve_buy(5 * 10 ** 9)), CURVE_POOL, SOL, TOKEN)
        assert abs(keep_under(curve) - D(CURVE_SOL).scaleb(-9) / 99) < D('1e-6')  # the curve's virtual SOL


def test_no_impact_means_nothing_to_learn_from():
    flat = read_fill(pump_tx(buy()), POOL, SOL, TOKEN)
    assert keep_under(flat._replace(gross=flat.traded * flat.price) if hasattr(flat, '_replace') else
                      type(flat)(**{**flat.__dict__, 'gross': flat.traded * flat.price})) is None


def pool(address, liquidity, tokens=(TOKEN, SOL), dex='raydium'):
    return Pool(address, dex, 'TOKEN / SOL', tokens, None if liquidity is None else D(liquidity))


def test_a_deeper_pool_needs_the_same_tokens_three_times_the_money_and_ten_thousand_dollars():
    used = pool(POOL, 20_000)
    listed = [pool(POOL, 20_000), pool(key(1), 59_000), pool(key(2), 500_000, tokens=(TOKEN, key(9))),
              pool(key(3), 80_000, tokens=(SOL, TOKEN)), pool(key(4), 70_000), pool(key(5), None)]
    best, times = deeper_pool(used, listed)
    assert best.address == key(3) and times == 4                         # the order of the two tokens does not matter
    assert deeper_pool(used, listed[:3]) is None
    assert deeper_pool(pool(POOL, 1000), [pool(key(1), 9_999)]) is None   # more than 3 times, but under $10,000
    assert deeper_pool(None, listed) is None and deeper_pool(pool(POOL, None), listed) is None
    best, times = deeper_pool(pool(CURVE_POOL, 0), [pool(key(1), 50_000)])
    assert best.address == key(1) and times is None                       # a launch curve lists no money


def movement(share='0', pushed='0', pushers=(), seconds=6, others=3):
    return Movement(D(share), seconds, others, 1, None if pushed is None else D(pushed), tuple(pushers), 'ref')


def rules(fill=BIG, *, impact='0.0', other='0.0', value='100', movement_=None, deeper=None):
    return {a.kind: a for a in for_swap(fill=fill, expected=D(100), impact=D(impact), other=D(other),
                                        value=None if value is None else D(value), paid=D(2), movement=movement_,
                                        deeper=deeper)}


def test_each_rule_starts_at_its_limit():
    assert SIZE not in rules(impact='0.99') and SIZE in rules(impact='1')
    assert APP not in rules(other='0.49') and APP in rules(other='0.5')
    assert BLOCK not in rules(movement_=movement(pushed='0.00099', pushers=[key(1)]))
    assert BLOCK in rules(movement_=movement(pushed='0.001', pushers=[key(1)]))
    assert MOVING not in rules(movement_=movement('0.0199')) and MOVING in rules(movement_=movement('0.02'))
    assert BLOCK not in rules(movement_=movement(pushed=None))             # the same block could not be read
    deeper = (pool(key(3), 80_000), D(4))
    assert DEEPER not in rules(impact='0.49', deeper=deeper) and DEEPER in rules(impact='0.5', deeper=deeper)


def test_a_limit_is_advice_only_when_it_is_wide():
    narrow = type(BIG)(**{**BIG.__dict__, 'room': D('0.0999')})
    wide = type(BIG)(**{**BIG.__dict__, 'room': D('0.10')})
    none = type(BIG)(**{**BIG.__dict__, 'room': D(1)})
    assert LIMIT not in rules(narrow) and rules(wide)[LIMIT].usd == D(10) and rules(none)[LIMIT].usd == D(100)


def test_the_size_advice_says_how_much_was_too_much():
    found = rules(impact='9')[SIZE]
    assert found.share == D('0.09') and found.usd == D(9)
    with localcontext() as context:
        context.prec = 60
        assert found.keep_under == keep_under(BIG) and found.keep_under_usd == keep_under(BIG) * 50  # $100 for 2 SOL


def test_without_a_dollar_value_advice_has_no_dollars():
    assert rules(impact='5', value=None)[SIZE].usd is None


def test_routes_only_get_the_app_fee_rule():
    found = rules(fill=None, impact='9', other='3', movement_=None)
    assert set(found) == {APP}


def test_the_summary_puts_money_already_lost_first():
    items = [('a', Advice(LIMIT, D(1), D(500))), ('b', Advice(SIZE, D('0.02'), D(3))),
             ('c', Advice(SIZE, D('0.05'), D(4))), ('d', Advice(APP, D('0.01'), D(9))),
             ('e', Advice(DEEPER, D('0.02'), D(50))), ('f', Advice(MOVING, D('0.1')))]
    ranked = summary(items)
    assert [g['kind'] for g in ranked] == [APP, SIZE, MOVING]
    size = ranked[1]
    assert (size['count'], size['usd'], size['share'], size['tx']) == (2, D(7), D('0.05'), 'c')
    assert [g['kind'] for g in summary(items, most=6)] == [APP, SIZE, MOVING, LIMIT, DEEPER]
    assert summary([]) == []


# ------------------------------------------------------------------------------------- CoinGecko's pools
def listed(address, reserve='1234.5', dex='raydium', base=TOKEN, quote=SOL):
    return {'attributes': {'address': address, 'name': 'TOKEN / SOL', 'reserve_in_usd': reserve},
            'relationships': {'base_token': {'data': {'id': f'solana_{base}'}},
                              'quote_token': {'data': {'id': f'solana_{quote}'}},
                              'dex': {'data': {'id': dex}}}}


def test_a_pool_is_read_and_checked():
    found = parse_pool(listed(POOL))
    assert found == Pool(POOL, 'raydium', 'TOKEN / SOL', (TOKEN, SOL), D('1234.5'))
    assert parse_pool(listed(POOL, reserve=None)).liquidity is None
    assert parse_pool(listed(POOL, reserve='-5')).liquidity is None
    for broken in ({}, listed('not an address'), listed(POOL, base='x'),
                   {'attributes': {'address': POOL}, 'relationships': {}}):
        with pytest.raises(ValueError):
            parse_pool(broken)


def test_pools_are_asked_for_in_batches_and_kept():
    addresses = [key(n) for n in range(1, 34)]

    def answer(url, params):
        asked = url.rsplit('/', 1)[1].split(',')
        return reply({'data': [listed(a) for a in asked if a != key(5)]})

    client, server, _ = gecko(answer)
    found = client.pools(addresses)
    assert len(server.calls) == 2 and set(found) == set(addresses) - {key(5)}  # 30, then 3; one not listed
    assert client.pools(addresses) == found and len(server.calls) == 2          # kept, including "not listed"
    assert all(abs(pool.at - time.time()) < 60 for pool in found.values())   # when CoinGecko gave the numbers


def test_a_pool_kept_before_it_had_a_time_is_still_read():
    pool = Pool(POOL, 'raydium', 'TOKEN / SOL', (TOKEN, SOL), D('1234.5'), 1_765_000_000)
    assert _pool_from(_pool_to(pool)) == pool
    assert _pool_from(_pool_to(pool)[:5]).at is None


def test_a_tokens_pools_are_read_and_unreadable_ones_left_out():
    client, server, _ = gecko(lambda url, params: reply({'data': [listed(key(1)), {'broken': True}, listed(key(2))]}))
    found = client.token_pools(TOKEN)
    assert [p.address for p in found] == [key(1), key(2)] and server.calls[0][0].endswith(f'/tokens/{TOKEN}/pools')
    assert client.token_pools(TOKEN) == found and len(server.calls) == 1


def test_trading_services_have_the_names_people_know():
    assert dex_name('pumpswap') == 'PumpSwap' and dex_name('raydium-clmm') == 'Raydium'
    assert dex_name('some-new-dex') == 'Some New Dex'


def test_the_limits_are_the_ones_written_down():
    assert (D('0.01'), D('0.005'), D('0.10'), D('0.001'), D('0.02'), D('0.005')) \
        == (advice.BIG_IMPACT, advice.SOME_IMPACT, advice.WIDE_LIMIT, advice.PUSHED, advice.MOVED, advice.APP_SHARE)
    assert advice.DEEPER_TIMES == 3 and advice.DEEPER_LEAST == 10_000
