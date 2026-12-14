"""A wallet's report: every swap measured or explained, dollar values only from SOL or stablecoins, exact totals."""
import time
from decimal import Decimal as D

import pytest

from swapcost import report
from swapcost.exact import CURVE_HELD_BACK, PUMPFUN
from swapcost.exact import PUMPSWAP as PUMP_PROGRAM
from swapcost.gecko import Leg, Token, TooMany
from swapcost.report import Dates, Measured, ReportError, Skipped, Stopped, build, measure, route, times, together
from swapcost.swaps import SOL

from .test_exact import (
    CURVE,
    EFFECTIVE,
    POOL,
    PUMPSWAP,
    RTOK,
    TOKEN,
    TOKENS,
    VAULT,
    VSOL,
    VTOK,
    buy,
    ceil,
    curve_buy,
    key,
    log,
    orca,
)
from .test_movement import trade
from .test_swaps import NEW_PROGRAM, Tx

POOL_QUOTE = EFFECTIVE

WALLET, OTHER = key(42), key(43)
T = 1_790_000_000
NOW = T + 3600


def amounts(cost_quote=10 ** 9):
    lp, protocol, creator = ceil(cost_quote, 20), ceil(cost_quote, 5), ceil(cost_quote, 95)
    out = TOKENS * cost_quote // (EFFECTIVE + cost_quote)
    return cost_quote + lp, cost_quote + lp + protocol + creator, out


def buy_tx(cost_quote=10 ** 9, *, app_fee=0, program='TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', wallet=WALLET,
           record=None):
    with_lp, total, out = amounts(cost_quote)
    tx = Tx(payer=wallet, signers=(wallet,)).lamports(wallet, -total - app_fee).lamports('fees', total - with_lp)
    tx.token(POOL, SOL, VAULT, VAULT + with_lp).token(POOL, TOKEN, TOKENS, TOKENS - out)
    tx.token(wallet, TOKEN, 0, out, program=program)
    if app_fee:
        tx.lamports('app', app_fee).transfer(wallet, 'app', app_fee, main=False)
    built = tx.build()
    built['meta']['logMessages'] = log(PUMPSWAP, record or buy(cost_quote))
    return built


def legs(cost_quote=10 ** 9, **changes):
    with_lp, _, out = amounts(cost_quote)
    fields = dict(tx='sig', time=T, pool=POOL, dex='pumpswap', paid=SOL, received=TOKEN,
                  paid_amount=D(with_lp).scaleb(-9), received_amount=D(out).scaleb(-6))
    return [Leg(**{**fields, **changes})]


def curve_buy_tx(sol=10 ** 9, *, app_fee=0):
    """A wallet buys a new token on its pump.fun launch curve with plain SOL."""
    fees, tokens = ceil(sol, 95) + ceil(sol, 30), VTOK * sol // (VSOL + sol)
    tx = Tx(payer=WALLET, signers=(WALLET,)).lamports(WALLET, -sol - fees - app_fee).lamports(CURVE, sol)
    tx.lamports('fees', fees).token(CURVE, TOKEN, RTOK + CURVE_HELD_BACK, RTOK - tokens + CURVE_HELD_BACK)
    tx.token(WALLET, TOKEN, 0, tokens)
    if app_fee:
        tx.lamports('app', app_fee).transfer(WALLET, 'app', app_fee, main=False)
    built = tx.build()
    built['meta']['logMessages'] = log(PUMPFUN, curve_buy(sol))
    return built


def curve_legs(sol=10 ** 9):
    return [Leg('sig', T, CURVE, 'pump-fun', SOL, TOKEN, D(sol).scaleb(-9), D(VTOK * sol // (VSOL + sol)).scaleb(-6))]


def leg(paid, received, pool, dex='orca'):
    return Leg('sig', T, pool, dex, paid, received, D(1), D(1))


# ------------------------------------------------------------------------------------- following the pools
def test_pools_are_put_in_order():
    a, b, c = key(1), key(2), key(3)
    second, first = leg(b, c, key(11)), leg(a, b, key(10))
    assert route([second, first], a, c) == [first, second]


@pytest.mark.parametrize('pools, paid, received', [
    ([], key(1), key(2)),
    ([leg(key(1), key(2), key(10))], key(1), key(3)),                              # ends with the wrong token
    ([leg(key(1), key(2), key(10)), leg(key(1), key(3), key(11))], key(1), key(2)),  # two ways out
    ([leg(key(1), key(2), key(10)), leg(key(2), key(1), key(11)), leg(key(1), key(2), key(12))], key(1), key(2)),
    ([leg(key(1), key(2), key(10)), leg(key(2), key(3), key(10))], key(1), key(3)),  # the same pool twice
    ([leg(key(1), key(2), key(10)), leg(key(5), key(6), key(11))], key(1), key(2))])  # a pool left over
def test_pools_that_do_not_form_one_path_are_refused(pools, paid, received):
    with pytest.raises(Exception, match='one path'):
        route(pools, paid, received)


# ------------------------------------------------------------------------------------- one transaction
def test_a_pumpswap_buy_is_measured_with_parts_that_add_up():
    result = measure(buy_tx(), WALLET, legs(), {})
    assert isinstance(result, Measured)
    parts = result.parts
    assert (result.swap.paid, result.swap.received) == (D('1.012'), D('9900.990099'))
    assert (parts.expected, parts.fees, parts.impact, parts.other) == (D(10_120), D(120), D('99.009901'), D(0))
    assert parts.total == D(10_120) - D('9900.990099')


def test_an_app_fee_inside_the_swap_is_another_cost():
    result = measure(buy_tx(app_fee=10_000_000), WALLET, legs(), {})
    assert result.parts.other == D(100) and result.parts.fees == D(120)


def test_a_pumpfun_launch_curve_buy_is_measured_with_both_fees():
    result = measure(curve_buy_tx(), WALLET, curve_legs(), {})
    assert isinstance(result, Measured) and result.fills[0].program == 'pump.fun'
    parts = result.parts
    assert parts.other == 0
    assert abs(parts.share(parts.fees) - D('0.0125') / D('1.0125')) < D('1e-15')  # 1.25% on top of what was swapped
    assert parts.impact > 0
    app = measure(curve_buy_tx(app_fee=10 ** 7), WALLET, curve_legs(), {})
    assert app.parts.other > 0 and app.parts.fees == parts.fees  # an app's fee is never counted as pump.fun's


@pytest.mark.parametrize('changes, reason', [
    (dict(dex='raydium'), 'unsupported'),
    (dict(paid=TOKEN, received=SOL), 'route'),
    (dict(received_amount=D('9900.99')), 'coingecko_differs'),
    (dict(paid_amount=D('1.003')), 'coingecko_differs'),
    (dict(pool=key(77)), 'record')])
def test_a_transaction_that_cannot_be_measured_says_why(changes, reason):
    result = measure(buy_tx(), WALLET, legs(**changes), {})
    assert isinstance(result, Skipped) and result.reason == reason and result.tx == 'sig'
    assert report.REASONS[reason]


def test_trading_both_ways_in_one_transaction_is_not_one_swap():
    """Found in the final test's first half: 27 of the 50 route failures sold a token and bought it back."""
    result = measure(buy_tx(), WALLET, [*legs(), *legs(paid=TOKEN, received=SOL)], {})
    assert isinstance(result, Skipped) and result.reason == 'both_ways' and report.REASONS['both_ways']
    assert measure(buy_tx(), WALLET, legs(paid=TOKEN, received=SOL), {}).reason == 'route'  # one way only


def test_the_reason_says_which_service_or_what_went_wrong():
    assert measure(buy_tx(), WALLET, legs(dex='raydium'), {}).detail == 'raydium'
    assert 'exactly one' in measure(buy_tx(), WALLET, legs(pool=key(77)), {}).detail


def test_a_token_that_may_charge_a_transfer_fee_is_not_measured():
    tx = buy_tx(program=NEW_PROGRAM)
    assert measure(tx, WALLET, legs(), {TOKEN: True}).reason == 'token_fee'
    assert measure(tx, WALLET, legs(), {}).reason == 'token_fee'                    # unknown counts as yes
    assert isinstance(measure(tx, WALLET, legs(), {TOKEN: False}), Measured)


def test_too_much_going_elsewhere_or_too_small_a_swap_is_not_measured():
    assert measure(buy_tx(app_fee=70_000_000), WALLET, legs(), {}).reason == 'split'
    small = 9_000
    assert measure(buy_tx(small), WALLET, legs(small), {}).reason == 'too_small'


def test_a_transaction_that_is_not_a_swap_for_this_wallet_keeps_the_swap_readers_reason():
    result = measure(buy_tx(), OTHER, legs(), {})
    assert result.reason == 'not_a_swap' and 'another wallet' in report.REASONS['not_a_swap']


def test_an_orca_record_cannot_stand_in_for_pumpswap():
    tx = buy_tx()
    tx['meta']['logMessages'] = log(PUMPSWAP, orca())
    assert measure(tx, WALLET, legs(), {}).reason == 'record'


# ------------------------------------------------------------------------------------- rounding
@pytest.mark.parametrize('values, places, expected', [
    ({'fees': D('1.80'), 'impact': D('1.485148515'), 'other': D(0)}, 2,
     {'fees': '1.80', 'impact': '1.49', 'other': '0.00', 'total': '3.29'}),
    ({'a': D('0.333'), 'b': D('0.333'), 'c': D('0.334')}, 2, {'a': '0.33', 'b': '0.33', 'c': '0.34', 'total': '1.00'}),
    ({'a': D('-0.004'), 'b': D('1.006')}, 2, {'a': '0.00', 'b': '1.00', 'total': '1.00'}),
    ({'a': D('0.00012'), 'b': D('0.00005')}, 4, {'a': '0.0001', 'b': '0.0001', 'total': '0.0002'})])
def test_rounded_parts_always_add_up_to_the_rounded_total(values, places, expected):
    result = together(values, places)
    assert result == expected
    assert sum(D(v) for k, v in result.items() if k != 'total') == D(result['total'])


# ------------------------------------------------------------------------------------- the whole report
class FakeGecko:
    def __init__(self, found=None, unreadable=(), last=(D(9800), 1)):
        self.found, self.unreadable, self.last, self.calls = found or [], set(unreadable), last, []

    def trades(self, wallet, start, end, most):
        self.calls.append(('trades', wallet, start, end, most))
        return self.found, self.unreadable

    def last_price(self, pool, paid, when):
        return self.last

    def dollar_prices(self, coin, start, end):
        return {'solana': [(T, D(150))], 'usd-coin': [(T, D('0.9998'))]}.get(coin, [])

    def tokens(self, mints):
        return {TOKEN: Token('PUMP', 'Pump Token')}

    def pools(self, addresses):
        return {}

    def token_pools(self, token):
        return []


class FakeChain:
    def __init__(self, txs):
        self.txs, self.checked = txs, 0

    def check_network(self):
        self.checked += 1

    def transaction(self, signature):
        return self.txs.get(signature)

    def may_charge_fee(self, mints):
        return dict.fromkeys(mints, False)

    def history(self, address, before, limit):
        return []


def run(gecko, chain, days=7, **options):
    return build(gecko, chain, WALLET, days, now=NOW, **options)


def test_a_full_report_with_totals_that_add_up():
    sell_like = Tx(payer=OTHER, signers=(OTHER,)).lamports(OTHER, -5).lamports('x', 5).build()
    found = [*legs(), *[Leg(**{**legs()[0].__dict__, 'tx': 'second'})], *[Leg(**{**legs()[0].__dict__, 'tx': 'gone'})]]
    gecko = FakeGecko(found, unreadable={'broken'})
    chain = FakeChain({'sig': buy_tx(), 'second': sell_like})
    steps = []
    result = run(gecko, chain, progress=lambda step, done, total: steps.append((step, done, total)))
    assert gecko.calls == [('trades', WALLET, NOW - 600 - 7 * 86_400, NOW - 600, 200)]
    assert result['wallet'] == WALLET and result['days'] == 7 and chain.checked == 1
    summary = result['summary']
    assert (summary['transactions'], summary['measured'], summary['skipped']) == (4, 1, 3)
    assert summary['reasons'] == {'unreadable': 1, 'not_a_swap': 1, 'not_found': 1}
    assert summary['usd'] == {'value': '151.80', 'fees': '1.80', 'impact': '1.49', 'other': '0.00', 'total': '3.29'}
    assert summary['share'] == '2.164' and summary['fast'] == 0 and summary['not_valued'] == 0
    assert summary['extras_usd']['network_fee'] == '0.00'
    row = result['swaps'][0]
    assert row['usd'] == {'value': '151.80', 'fees': '1.80', 'impact': '1.49', 'other': '0.00', 'total': '3.29',
                          'network_fee': '0.0008', 'tip': '0.0000', 'deposits': '0.0000', 'sent_apart': '0.0000'}
    assert row['pools'][0]['service'] == 'PumpSwap' and row['pools'][0]['price'] == '10000'
    assert row['check'] == {'gap': '-2', 'age': 1, 'fast': False}
    assert result['tokens'] == {TOKEN: {'symbol': 'PUMP', 'name': 'Pump Token'}}
    assert {s['reason'] for s in result['skipped']} == {'unreadable', 'not_a_swap', 'not_found'}
    assert all(s['message'] for s in result['skipped'])
    assert steps[0] == ('trades', 0, 0) and ('transactions', 3, 3) in steps and ('dollars', 0, 0) in steps
    assert ('movement', 1, 1) in steps and steps[-1] == ('pools', 0, 0)


def test_a_transaction_through_a_service_we_cannot_read_is_only_read_after_the_rest():
    """Old transactions are slow to read from free servers, and these can never be measured. They are read after every
    measured swap, newest first and only up to a limit, and only to replay a Jupiter route's limit."""
    class Counting(FakeChain):
        def __init__(self, txs):
            super().__init__(txs)
            self.asked = []

        def transaction(self, signature):
            self.asked.append(signature)
            return super().transaction(signature)

    found = [*legs(), *legs(tx='other', dex='raydium-clmm'), *legs(tx='mixed'), *legs(tx='mixed', dex='meteora')]
    chain = Counting({'sig': buy_tx(), 'other': buy_tx(), 'mixed': buy_tx()})
    result = run(FakeGecko(found), chain)
    assert chain.asked[0] == 'sig' and sorted(chain.asked[1:]) == ['mixed', 'other']
    assert not any('replay' in s for s in result['skipped'])  # not Jupiter routes
    assert sorted((s['tx'], s['reason'], s['detail']) for s in result['skipped']) == [
        ('mixed', 'unsupported', 'meteora'), ('other', 'unsupported', 'raydium-clmm')]
    assert (result['summary']['transactions'], result['summary']['measured']) == (3, 1)
    assert result['summary']['reasons'] == {'unsupported': 2}


def test_a_price_that_moved_fast_before_the_swap_is_pointed_out():
    result = run(FakeGecko(legs(), last=(D(10_300), 4)), FakeChain({'sig': buy_tx()}))
    assert result['swaps'][0]['check'] == {'gap': '3', 'age': 4, 'fast': True} and result['summary']['fast'] == 1
    result = run(FakeGecko(legs(), last=(D(9_700), 2)), FakeChain({'sig': buy_tx()}))
    assert result['swaps'][0]['check'] == {'gap': '-3', 'age': 2, 'fast': True}  # a move in the trader's favour too
    result = run(FakeGecko(legs(), last=None), FakeChain({'sig': buy_tx()}))
    assert result['swaps'][0]['check'] == {'gap': None, 'age': None, 'fast': False}


def test_a_swap_without_a_dollar_price_is_shown_but_not_added_up():
    class NoDollars(FakeGecko):
        def dollar_prices(self, coin, start, end):
            return []

    result = run(NoDollars(legs()), FakeChain({'sig': buy_tx()}))
    assert result['summary']['not_valued'] == 1 and 'usd' not in result['summary']
    assert result['swaps'][0]['usd'] is None and result['swaps'][0]['share']['total'].startswith('2.164')


def test_only_sol_and_dollar_stablecoins_set_dollar_values():
    """Neither token is SOL or a dollar stablecoin, so no dollar value: a token can never set its own price."""
    a, b = key(1), key(2)
    tx = buy_tx()
    measured = measure(tx, WALLET, legs(), {})
    pretend = Measured(measured.swap, (Leg('sig', T, POOL, 'pumpswap', a, b, D(1), D(1)),), measured.fills,
                       measured.parts)
    assert report.dollar_value(pretend, {'solana': [(T, D(150))]}) is None
    assert report.dollar_value(measured, {'solana': [(T, D(150))]}) == D('151.8')


def test_wrong_requests_and_busy_wallets_are_refused():
    with pytest.raises(ReportError, match='not a valid Solana wallet'):
        build(FakeGecko(), FakeChain({}), 'x', 7, now=NOW)
    with pytest.raises(ReportError, match='1, 7 or 30'):
        run(FakeGecko(), FakeChain({}), days=14)
    many = [Leg(**{**legs()[0].__dict__, 'tx': f't{n}'}) for n in range(201)]
    with pytest.raises(ReportError, match='more than 200'):
        run(FakeGecko(many), FakeChain({}))

    class Busy(FakeGecko):
        def trades(self, *args):
            raise TooMany('too many')

    with pytest.raises(TooMany):
        run(Busy(), FakeChain({}))


def test_leaving_stops_the_work():
    found = [Leg(**{**legs()[0].__dict__, 'tx': f't{n}'}) for n in range(30)]
    calls = []

    class Counting(FakeChain):
        def transaction(self, signature):
            calls.append(signature)
            time.sleep(0.01)
            return None

    def progress(step, done, total):
        if step == 'transactions' and done == 3:
            raise Stopped

    with pytest.raises(Stopped):
        run(FakeGecko(found), Counting({}), progress=progress, workers=1)
    assert len(calls) < 30


def test_an_empty_period_is_a_report_with_nothing_in_it():
    result = run(FakeGecko(), FakeChain({}))
    assert result['swaps'] == result['skipped'] == [] and result['summary']['measured'] == 0
    assert 'usd' not in result['summary']


def test_a_report_shows_the_price_before_each_swap_and_what_to_do_next():
    """Another trader bought just before this swap, in the same block, and nobody traded in the 10 seconds before."""
    pusher = key(60)
    before = (TOKENS + TOKENS // 50, POOL_QUOTE - POOL_QUOTE // 50)
    earlier = {'A': trade(TOKENS // 50, POOL_QUOTE // 50, tokens_after=TOKENS, effective_after=POOL_QUOTE,
                          trader=pusher),
               'C': trade(5, 5, tokens_after=before[0], effective_after=before[1])}

    class Pool(FakeChain):
        def history(self, address, before_signature, limit):
            assert address == POOL and before_signature == 'sig'
            return [{'signature': 'A', 'slot': 7, 'time': T, 'failed': False},
                    {'signature': 'C', 'slot': 7 - 30, 'time': T - 12, 'failed': False}]

        def transaction(self, signature):
            if signature in earlier:
                return {'meta': {'err': None, 'logMessages': log(PUMP_PROGRAM, earlier[signature])}}
            return super().transaction(signature)

    result = run(FakeGecko(legs()), Pool({'sig': buy_tx()}))
    row = result['swaps'][0]
    moved = row['movement']
    assert moved['seconds'] == 12 and moved['others'] == 1 and moved['same_block'] == 1 and moved['reference'] == 'C'
    assert moved['traders'] == 1 and moved['pushers'] == [pusher] and moved['share'] == moved['pushed']
    assert D('3.9') < D(moved['share']) < D('4.1')                       # bought 2% of the pool: about 4% dearer
    assert D(moved['usd']) == (D('151.8') * D(moved['share']) / 100).quantize(D('0.01'))
    kinds = {item['kind'] for item in row['advice']}
    assert {'block', 'moving'} <= kinds
    summary = result['summary']
    assert (summary['movement']['checked'], summary['movement']['big'], summary['movement']['pushed']) == (1, 1, 1)
    assert {group['kind'] for group in summary['advice']} >= {'block', 'moving'}
    assert D(row['limit']['room']) > 99  # the test record's own minimum is 1 token, so almost no limit
    # Nobody traded between C and A, so both replayed moments are the pool before A's push: about 4% better
    replayed = row['replay']
    assert replayed['used'] is None and [m['name'] for m in replayed['moments']] == ['block', 'earlier']
    assert replayed['moments'][0]['needed'] == replayed['moments'][1]['needed']
    assert D('3.9') < D(replayed['moments'][0]['needed']) < D('4.1') and replayed['seconds'] == 12
    assert [r['result'] for r in replayed['results']] == ['refused'] * 4 and replayed['known']
    assert summary['replay'] == {'replayed': 1, 'identified': 0, 'jupiter': 0, 'unmeasured': 0, 'not': {},
                                 'settings': [
        {'limit': limit, 'through': 0, 'refused': 1, 'depends': 0, 'unknown': 0} for limit in ('0.5', '1', '2', '3')]}


def test_a_swap_that_was_not_checked_says_why():
    result = run(FakeGecko(legs()), FakeChain({'sig': buy_tx()}))
    assert result['swaps'][0]['movement'] == {'reason': 'new',
                                              'message': 'The pool is too new to look back 10 seconds.'}
    assert result['summary']['movement'] == {'checked': 0, 'big': 0, 'pushed': 0, 'against': None, 'favour': None,
                                             'pushed_usd': None}
    assert result['swaps'][0]['replay']['reason'] == 'before' and result['summary']['replay']['not'] == {'before': 1}


# ------------------------------------------------------------------------------------- chosen dates
DAY_OF_T = 1_789_948_800   # 2026-09-21 00:00 UTC, the day of T and NOW


def test_chosen_dates_are_whole_utc_days_and_both_are_included():
    gecko = FakeGecko(legs())
    result = run(gecko, FakeChain({'sig': buy_tx()}), days=Dates('2026-09-18', '2026-09-20'))
    assert gecko.calls[0] == ('trades', WALLET, DAY_OF_T - 3 * 86_400, DAY_OF_T, 200)
    assert result['days'] is None and result['dates'] == {'first': '2026-09-18', 'last': '2026-09-20'}
    assert (result['from'], result['to']) == ('2026-09-18T00:00:00Z', '2026-09-21T00:00:00Z')
    assert run(FakeGecko(legs()), FakeChain({'sig': buy_tx()}))['dates'] is None


def test_today_ends_ten_minutes_ago():
    assert times(Dates('2026-09-21', '2026-09-21'), NOW) == (DAY_OF_T, NOW - 600)
    with pytest.raises(ReportError, match='only just started'):
        times(Dates('2026-09-21', '2026-09-21'), DAY_OF_T + 600)
    assert times(Dates('2026-09-21', '2026-09-21'), DAY_OF_T + 601) == (DAY_OF_T, DAY_OF_T + 1)


def test_the_longest_period_is_what_coingecko_allows():
    start, end = times(Dates('2026-08-01', '2026-08-30'), NOW)
    assert end - start == 30 * 86_400  # CoinGecko refuses one second more
    with pytest.raises(ReportError, match='up to 30 days'):
        times(Dates('2026-08-01', '2026-08-31'), NOW)


@pytest.mark.parametrize(('first', 'last', 'shown'), [
    ('2026-09-20', '2026-09-19', 'before the start'), ('2026-09-20', '2026-09-22', 'in the future'),
    ('', '2026-09-20', 'Choose a start date'), ('2026-02-30', '2026-03-01', 'Choose a start date'),
    ('20260901', '20260902', 'Choose a start date'), ('2019-12-31', '2020-01-02', 'Choose a start date')])
def test_dates_that_cannot_be_used_are_refused(first, last, shown):
    with pytest.raises(ReportError, match=shown):
        times(Dates(first, last), NOW)
