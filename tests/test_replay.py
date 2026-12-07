"""Limit replay: what tighter price limits would have done to a swap, from the pool's own records."""
import base64
from collections import Counter
from decimal import Decimal as D
from decimal import localcontext

import pytest

from swapcost.exact import PUMPSWAP, read_fill
from swapcost.movement import Movement, NoMovement
from swapcost.replay import BLOCK, EARLIER, SETTINGS, NoReplay, Replay, outcome, replay, round_setting
from swapcost.report import _add_replay, needed_text
from swapcost.swaps import SOL

from .test_exact import EFFECTIVE, HIGH, LOW, POOL, TOKEN, TOKENS, buy, ceil, key, orca, orca_tx, pump_tx, sell

TOTAL = 10 ** 9 + ceil(10 ** 9, 20) + ceil(10 ** 9, 5) + ceil(10 ** 9, 95)  # 1 SOL swapped, with every fee
WANTED = TOKENS * 10 ** 9 // (EFFECTIVE + 10 ** 9)                            # the tokens that 1 SOL buys
NOW = (TOKENS, EFFECTIVE)                                                     # the pool as the swap found it
EARLIER_POOL = (TOKENS + TOKENS // 50, EFFECTIVE - EFFECTIVE // 50)           # 2% of the pool sold since: cheaper


def most_buy(limit=TOTAL * 102 // 100):
    """A direct buy of WANTED tokens, paying at most `limit`: 2% from the price it found."""
    return read_fill(pump_tx(buy(name='buy', limit=limit)), POOL, SOL, TOKEN)


def moved(state=EARLIER_POOL, block_state=NOW, seconds=9):
    return Movement(D(0), seconds, 3, 0, D(0), (), 'ref', state, block_state)


def needed_for(state, now=NOW, amount=WANTED):
    with localcontext() as context:
        context.prec = 60
        return outcome('most', True, amount, now) / outcome('most', True, amount, state) - 1


# ------------------------------------------------------------------------------------- the trade at another moment
def test_the_same_trade_at_another_moment_follows_the_pool():
    with localcontext() as context:
        context.prec = 60
        tokens, quote = NOW
        assert outcome('most', True, 100, NOW) == D(quote) * 100 / (tokens - 100)       # tokens wanted: their cost
        assert outcome('least', True, 100, NOW) == D(tokens) * 100 / (quote + 100)      # an amount spent: tokens
        assert outcome('least', False, 100, NOW) == D(quote) * 100 / (tokens + 100)     # tokens sold: what they give
        assert outcome('most', True, tokens, NOW) is None                               # more than the pool holds
        assert outcome('most', False, 100, NOW) is None                                 # no sale fixes its price


def test_a_direct_swap_says_what_its_trader_fixed():
    assert most_buy().fixed == ('most', WANTED) and most_buy().direct
    spend = read_fill(pump_tx(buy(name='buy_exact_quote_in', minimum=WANTED * 98 // 100)), POOL, SOL, TOKEN)
    assert spend.fixed == ('least', 10 ** 9)
    sale = read_fill(pump_tx(sell(limit=1)), POOL, TOKEN, SOL)
    assert sale.fixed == ('least', 10 ** 10)
    unknown = read_fill(pump_tx(buy(name='multi_hop_swap', limit=10 ** 18)), POOL, SOL, TOKEN)
    assert unknown.fixed is None and unknown.direct


# ------------------------------------------------------------------------------------- which swaps can be replayed
ROUTED = [f'Program {key(99)} invoke [1]', f'Program {PUMPSWAP} invoke [2]',
          f'Program data: {base64.b64encode(buy(name="buy", limit=TOTAL * 2)).decode()}',
          f'Program {PUMPSWAP} success', f'Program {key(99)} success']


@pytest.mark.parametrize('fill, movement, reason', [
    (None, moved(), 'route'),
    (read_fill(orca_tx(orca()), POOL, LOW, HIGH), moved(), 'orca'),
    (read_fill({**pump_tx(buy(name='buy')), 'meta': {**pump_tx(buy(name='buy'))['meta'], 'logMessages': ROUTED}},
               POOL, SOL, TOKEN), moved(), 'router'),
    (read_fill(pump_tx(buy(name='multi_hop_swap', limit=10 ** 18)), POOL, SOL, TOKEN), moved(), 'unknown'),
    (most_buy(), None, 'not_checked'),
    (most_buy(), NoMovement('not_checked'), 'not_checked'),
    (most_buy(), NoMovement('busy'), 'before'),
    (most_buy(), NoMovement('order'), 'before'),
    (most_buy(), Movement(D(0), 9, 0, 0, None, (), 'ref'), 'before'),     # neither moment is known
    (most_buy(), moved(state=(WANTED, EFFECTIVE), block_state=None), 'too_big'),
])
def test_every_swap_that_is_not_replayed_says_why(fill, movement, reason):
    found = replay(fill, movement)
    assert isinstance(found, NoReplay) and found.reason == reason and found.message


# ------------------------------------------------------------------------------------- the replay
def test_a_limit_that_matches_a_round_setting_from_one_moment_shows_which_price_the_app_used():
    """The limit is exactly 2% from the price just before the block, and not a round setting from the earlier one."""
    found = replay(most_buy(), moved())
    assert isinstance(found, Replay) and found.used == BLOCK and found.seconds == 9
    block, earlier = found.moments
    assert block.name == BLOCK and block.needed == 0 and round_setting(block.setting) == D('0.02')
    assert earlier.name == EARLIER and earlier.needed == needed_for(EARLIER_POOL)
    assert D('0.04') < earlier.needed < D('0.042') and round_setting(earlier.setting) is None
    assert [found.result(s) for s in SETTINGS] == ['through'] * 4    # only the moment the app used counts


def test_the_earlier_moment_can_be_the_one_the_app_used():
    """A slow app: the limit is exactly 5% from the price about 9 seconds earlier."""
    with localcontext() as context:
        context.prec = 60
        quote = TOTAL / (1 + needed_for(EARLIER_POOL))          # what the app showed, fees included
        limit = int((quote * D('1.05')).to_integral_value())
    found = replay(most_buy(limit), moved())
    assert found.used == EARLIER and round_setting(found.moments[1].setting) == D('0.05')
    assert [found.result(s) for s in SETTINGS] == ['refused'] * 4    # it needed about 4.1%


def test_when_the_limit_does_not_say_which_price_was_used_a_setting_can_depend_on_it():
    found = replay(most_buy(TOTAL * 1037 // 1000), moved())      # 3.7%: not a round setting from either moment
    assert found.used is None
    assert [found.result(s) for s in SETTINGS] == ['depends'] * 4
    same = replay(most_buy(TOTAL * 1037 // 1000), moved(state=NOW))
    assert [same.result(s) for s in SETTINGS] == ['through'] * 4  # nobody traded in between: both moments agree


def test_a_price_that_moved_in_the_traders_favour_lets_every_limit_through():
    dearer_then = (TOKENS - TOKENS // 50, EFFECTIVE + EFFECTIVE // 50)
    found = replay(most_buy(TOTAL * 1037 // 1000), moved(state=dearer_then))
    assert found.moments[1].needed < 0 and [found.result(s) for s in SETTINGS] == ['through'] * 4


def test_trades_in_the_same_block_count_at_both_moments():
    """Someone bought just before the swap, in its block. The block moment is before them."""
    pushed_from = (TOKENS + TOKENS // 100, EFFECTIVE - EFFECTIVE // 100)
    found = replay(most_buy(TOTAL * 1037 // 1000), moved(state=pushed_from, block_state=pushed_from))
    assert D('0.02') < found.moments[0].needed < D('0.021')
    assert [found.result(s) for s in SETTINGS] == ['refused', 'refused', 'refused', 'through']


def test_one_moment_that_the_limit_does_not_identify_gives_no_result():
    """The block could not be read, so only the earlier price is known, and the limit (3.7%) does not show that the
    app used it. The block moment could have let the swap through, so no setting has a result: only what the earlier
    price alone would give."""
    found = replay(most_buy(TOTAL * 1037 // 1000), moved(block_state=None))
    assert [m.name for m in found.moments] == [EARLIER] and found.used is None and not found.known
    assert [found.result(s) for s in SETTINGS] == ['unknown'] * 4
    assert [found.seen(s) for s in SETTINGS] == ['refused'] * 4      # it needed about 4.1% from the earlier price


def test_one_moment_that_the_limit_identifies_gives_a_result():
    """The block could not be read, but the limit is exactly 5% from the earlier price: that was the app's price."""
    with localcontext() as context:
        context.prec = 60
        limit = int((TOTAL / (1 + needed_for(EARLIER_POOL)) * D('1.05')).to_integral_value())
    found = replay(most_buy(limit), moved(block_state=None))
    assert found.used == EARLIER and found.known
    assert [found.result(s) for s in SETTINGS] == ['refused'] * 4


def test_only_the_block_moment_when_the_pool_was_too_small_earlier():
    """Earlier, the pool held fewer tokens than this buy wanted, so only the block moment is replayed."""
    unmatched = replay(most_buy(TOTAL * 1037 // 1000), moved(state=(WANTED, EFFECTIVE)))
    assert [m.name for m in unmatched.moments] == [BLOCK] and unmatched.used is None
    assert [unmatched.result(s) for s in SETTINGS] == ['unknown'] * 4
    assert [unmatched.seen(s) for s in SETTINGS] == ['through'] * 4
    matched = replay(most_buy(), moved(state=(WANTED, EFFECTIVE)))    # exactly 2% from the block's price
    assert matched.used == BLOCK and [matched.result(s) for s in SETTINGS] == ['through'] * 4


def test_two_moments_always_give_a_result():
    found = replay(most_buy(TOTAL * 1037 // 1000), moved())
    assert found.known and 'unknown' not in {found.result(s) for s in SETTINGS}


@pytest.mark.parametrize('limit', [TOTAL * 2, 10 ** 18])
def test_no_real_limit_never_says_which_price_was_used(limit):
    """100% is not a setting that says when the app checked the price."""
    assert replay(most_buy(limit), moved()).used is None


def test_a_sale_and_an_amount_to_spend_are_replayed_too():
    sale = read_fill(pump_tx(sell(limit=1)), POOL, TOKEN, SOL)
    dearer_then = (TOKENS - TOKENS // 50, EFFECTIVE + EFFECTIVE // 50)      # others sold since, so a sale gets less
    found = replay(sale, moved(state=dearer_then))
    with localcontext() as context:
        context.prec = 60
        expected = 1 - outcome('least', False, 10 ** 10, NOW) / outcome('least', False, 10 ** 10, dearer_then)
    assert found.moments[1].needed == expected and D('0.039') < expected < D('0.04')
    spend = read_fill(pump_tx(buy(name='buy_exact_quote_in', minimum=1)), POOL, SOL, TOKEN)
    found = replay(spend, moved())
    with localcontext() as context:
        context.prec = 60
        expected = 1 - outcome('least', True, 10 ** 9, NOW) / outcome('least', True, 10 ** 9, EARLIER_POOL)
    assert found.moments[1].needed == expected and D('0.039') < expected < D('0.041')


# ------------------------------------------------------------------------------------- the numbers shown
@pytest.mark.parametrize('needed, text', [(D('-0.01'), '0'), (D(0), '0'), (D('0.01'), '1'), (D('0.0100001'), '1.01'),
                                          (D('0.0142'), '1.42'), (D('0.014201'), '1.43')])
def test_the_limit_needed_is_rounded_up_so_it_agrees_with_the_results(needed, text):
    assert needed_text(needed) == text


def test_round_settings():
    assert round_setting(D('0.0200000001')) == D('0.02') and round_setting(D('0.021')) is None
    assert round_setting(D('0.001')) == D('0.001') and round_setting(D('0.5')) == D('0.5')
    assert round_setting(D('1')) is None and round_setting(D('0.0025')) is None


def test_the_report_counts_one_moment_replays_as_not_known_and_keeps_what_the_moment_says():
    replays = {'replayed': 0, 'identified': 0, 'not': Counter(), 'settings': {s: Counter() for s in SETTINGS}}
    row = {}
    _add_replay(row, replay(most_buy(TOTAL * 1037 // 1000), moved(block_state=None)), replays)
    assert row['replay']['known'] is False and [m['name'] for m in row['replay']['moments']] == ['earlier']
    assert [(r['result'], r['seen']) for r in row['replay']['results']] == [('unknown', 'refused')] * 4
    assert replays['replayed'] == 1 and replays['identified'] == 0
    assert all(replays['settings'][s] == Counter({'unknown': 1}) for s in SETTINGS)
