"""The data check, using a fake CoinGecko and a fake Solana. It must never show the key or a wallet address."""
import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from .test_swaps import ME, MEME, USDC, VAULT, Tx

spec = importlib.util.spec_from_file_location('data_check', Path(__file__).parent.parent / 'tools/data_check.py')
dc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dc)

KEY = 'CG-notARealKeyJustForTests'
NOW = 1_790_000_000


def iso(when):
    return datetime.fromtimestamp(when, UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def trade(wallet, tx_hash, when=NOW - 3600, **changes):
    return {'attributes': {'tx_from_address': wallet, 'tx_hash': tx_hash, 'block_timestamp': iso(when),
                           'from_token_address': dc.SOL, 'to_token_address': USDC, 'from_token_amount': '2',
                           'to_token_amount': '300', 'price_from_in_usd': '150', 'price_to_in_usd': '1', **changes}}


class FakeGecko:
    def __init__(self):
        self.seen, self.status, self.wallet_status, self.gap, self.wallets = [], 200, 200, 2, {}
        self.replies = []

    def get(self, url, params, headers, timeout):
        assert headers == {'x-cg-pro-api-key': KEY} and KEY not in url + str(params)
        self.seen.append((url, dict(params)))
        if self.replies:
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        return self.answer(url, params)

    def answer(self, url, params):
        if self.status != 200:
            return self.reply({'error': f'bad key {KEY}'}, self.status)
        if url.endswith('/key'):
            return self.reply({'plan': 'Analyst', 'rate_limit_request_per_minute': 500, 'secret': KEY})
        if '/wallets/' in url:
            wallet = url.split('/wallets/')[1].split('/')[0]
            if params['to'] > NOW:
                return self.reply({'error': 'to is later than now'}, 400)
            rows = self.wallets.get(wallet, [trade(wallet, f'hash-{wallet}')])
            return self.reply({'data': [r for r in rows if params['from'] <= dc.timestamp(
                r['attributes']['block_timestamp']) <= params['to']]}, self.wallet_status)
        if '/ohlcv/' in url:
            size = params['aggregate'] * (60 if '/minute' in url else 1)
            last = params['before_timestamp'] // size * size  # the candle that contains this time, as the docs say
            starts = [last] + [last - size * n for n in range(self.gap, self.gap + 4)]
            return self.reply({'data': {'attributes': {'ohlcv_list': [[s, 1, 2, 1, 1.5, 9] for s in starts]}}})
        if url.endswith('/trades'):
            pool = url.split('/pools/')[1].split('/')[0]
            return self.reply({'data': [trade(f'wallet-{pool}-{n}', f'hash-wallet-{pool}-{n}') for n in range(23)]})
        return self.reply({'data': [{'attributes': {'address': f'pool{params["page"]}x{n}'}} for n in range(20)]})

    @staticmethod
    def reply(body, status=200):
        return SimpleNamespace(status_code=status, json=lambda: body)


class FakeChain:
    def __init__(self):
        self.listed, self.txs = {}, {}

    def signatures_for_address(self, wallet, limit):
        return self.listed.get(wallet, [])[:limit]

    def transaction(self, signature):
        return self.txs.get(signature)

    def add(self, wallet, signature, tx, when=NOW - 3600, err=None):
        self.listed.setdefault(wallet, []).append({'signature': signature, 'blockTime': when, 'err': err})
        self.txs[signature] = tx.build()


@pytest.fixture(autouse=True)
def _now(monkeypatch):
    monkeypatch.setattr(dc.time, 'time', lambda: NOW)


@pytest.fixture
def gecko():
    return FakeGecko()


@pytest.fixture
def api(gecko):
    return dc.Api(KEY, gecko, sleep=lambda s: None)


@pytest.fixture
def solana():
    return FakeChain()


def check(api, solana, quick=False):
    lines = []
    report = dc.run(api, dc.Chain(solana, lambda s: None), NOW, quick, lambda text, **_: lines.append(text))
    return report, '\n'.join(lines) + json.dumps(report)


def sol_swap():
    return Tx().lamports(ME, -2 * 10 ** 9).lamports(VAULT, 2 * 10 ** 9).token(ME, USDC, 0, 300_000_000)


def test_the_full_check_uses_the_fixed_sample_and_hides_private_details(api, solana):
    report, shown = check(api, solana)
    assert report['sample'] == {'pools': 20, 'trades': 100, 'with_sol': 100}
    assert report['key'] == {'status': 200, 'plan': 'Analyst', 'rate_limit_request_per_minute': 500,
                             'monthly_call_credit': None, 'current_total_monthly_calls': None}
    assert report['wallet_trades_on_solana'] == {'wallets_tried': 5, 'statuses': [200] * 5, 'wallets_with_trades': 5,
                                                 'known_trade_found': 5, 'works': True}
    assert report['calls'] == api.calls
    for private in (KEY, 'wallet-pool', 'hash-', 'pool1x'):
        assert private not in shown


def test_the_quick_check_makes_few_calls(api, solana):
    report, _ = check(api, solana, quick=True)
    assert report['wallet_trades_on_solana']['works'] and 'recent_prices' not in report and api.calls <= 15


@pytest.mark.parametrize('age', [1, 30, 3600])
def test_a_known_trade_is_found_by_its_time_even_if_it_is_very_new(api, age):
    """Found with real data: a search that ends in the future is refused."""
    known = trade('w', 'hash-w', NOW - 3600)
    assert dc.wallet_trades_work(api, [('pool', known['attributes'])], NOW)['works']
    result = dc.wallet_trades_work(api, [('pool', trade('w', 'x', NOW - age)['attributes'])], NOW)
    assert result['statuses'] == [200]


@pytest.mark.parametrize('status', [401, 403, 429, 500])
def test_a_refused_key_stops_the_check_without_showing_the_answer(api, gecko, solana, status):
    gecko.status = status
    report, shown = check(api, solana)
    assert report['key'] == {'status': status} and 'sample' not in report and KEY not in shown


def test_network_errors_never_show_the_key(api, gecko, solana):
    gecko.replies = [requests.ConnectionError(f'could not connect with {KEY}')] * 4
    report, shown = check(api, solana)
    assert report['key'] == {'status': 0} and KEY not in shown


def test_busy_answers_are_tried_again_and_counted(api, gecko):
    gecko.replies = [gecko.reply({}, 429), requests.Timeout(), gecko.reply({}, 503)]
    assert dc.key_works(api)['status'] == 200 and api.calls == 4


def test_an_answer_without_the_known_trade_does_not_count_as_working(api, gecko, solana):
    trades = [('pool', trade('w', 'known')['attributes'])]
    for rows in ([], [trade('w', 'another')]):
        gecko.wallets['w'] = rows
        assert not dc.wallet_trades_work(api, trades, NOW)['works']
    gecko.wallets['w'] = [trade('w', 'known')]
    assert dc.wallet_trades_work(api, trades, NOW)['works']
    gecko.wallet_status = 404
    result = dc.wallet_trades_work(api, trades, NOW)
    assert not result['works'] and result['statuses'] == [404]


def test_prices_taken_from_the_trade_itself_are_noticed():
    def gap(**changes):
        return dc.own_price_is_circular([('p', trade('w', 'h', **changes)['attributes'])])
    assert gap() == {'trades': 1, 'middle_difference_percent': 0.0, 'largest_difference_percent': 0.0}
    assert gap(to_token_amount='297')['middle_difference_percent'] == 1.0
    for bad in (None, 'x', 'NaN', '0'):
        assert gap(from_token_amount=bad)['trades'] == 0


def test_the_candle_that_contains_the_trade_never_counts_as_a_recent_price(api, gecko):
    trades = [('pool', trade('w', 'h')['attributes'])]
    assert dc.recent_prices(api, trades)['second/1'] == {'percent_with_a_price': 100.0, 'enough': True,
                                                         'middle_age_seconds': 1, 'problems': {}}
    gecko.gap = 90  # apart from the one that contains the trade, every candle is too old
    result = dc.recent_prices(api, trades)
    assert all(not result[name]['enough'] for name in ('second/1', 'second/15', 'minute/1'))
    assert 'too old' in str(result['second/1']['problems'])


def test_old_swaps_use_their_own_pool_and_time(api, gecko):
    seven = trade('a', 'old', NOW - 7 * dc.DAY - 60, pool_address='pool-used-then')
    gecko.wallets = {'a': [trade('a', 'new'), seven], 'b': []}
    trades = [('busy-today', trade(wallet, 'x')['attributes']) for wallet in ('a', 'a', 'b')]
    result = dc.old_swaps_have_prices(api, trades, NOW)
    assert [result[f'{days} days ago']['trades'] for days in dc.AGES] == [0, 1, 0, 0]
    assert result['7 days ago']['second/1']['enough'] and not result['30 days ago']['second/1']['enough']
    assert all(result[f'{days} days ago']['wallets_asked'] == 2 for days in dc.AGES)     # each wallet once
    asked = [(url, params['before_timestamp']) for url, params in gecko.seen if '/ohlcv/' in url]
    assert len(asked) == 2 and all('pool-used-then' in url and when == NOW - 7 * dc.DAY - 60 for url, when in asked)
    gecko.gap = 90
    assert not dc.old_swaps_have_prices(api, trades, NOW)['7 days ago']['minute/1']['enough']


def test_the_sample_of_old_swaps_has_a_fixed_size(api, gecko):
    wallets = [f'w{n}' for n in range(dc.OLD_SWAPS + 9)]
    gecko.wallets = {w: [trade(w, 'h', NOW - dc.DAY - 60, pool_address='p')] for w in wallets}
    result = dc.old_swaps_have_prices(api, [('p', trade(w, 'x')['attributes']) for w in wallets], NOW)
    assert result['1 days ago']['trades'] == result['1 days ago']['wallets_asked'] == dc.OLD_SWAPS


def test_an_old_candle_does_not_count_as_coverage(api, gecko):
    assert dc.how_far_back(api, ['a', 'b'], NOW)['minute/1, 30 days ago'] == '2 of 2 pools'
    old = NOW - 90 * dc.DAY
    gecko.answer = lambda url, params: gecko.reply({'data': {'attributes': {'ohlcv_list': [[old, 1, 2, 1, 1, 1]]}}})
    assert dc.how_far_back(api, ['a'], NOW)['minute/1, 30 days ago'] == '0 of 1 pools'


@pytest.mark.parametrize('body', [None, [], {}, {'data': None}, {'data': {'attributes': {'ohlcv_list': [[1]]}}},
                                  {'data': {'attributes': {'ohlcv_list': [[1, 'x', 'x', 'x', 'x', 'x']]}}}])
def test_odd_answers_count_as_no_data(api, gecko, body):
    gecko.answer = lambda url, params: gecko.reply(body)
    assert dc.candles(api, 'pool', 'second', 1) == (200, [])
    assert dc.choose_pools(api) == [] or body is None


def test_the_comparison_shows_swaps_that_either_side_missed(api, gecko, solana):
    for signature in ('both', 'solana-only'):
        solana.add(ME, signature, sol_swap())
    solana.add(ME, 'unclear', Tx().lamports(ME, -5).lamports('x', 5).token(ME, MEME, 5, 0).token(ME, USDC, 0, 8))
    solana.add(ME, 'failed', sol_swap(), err='x')
    solana.add(ME, 'too-new', sol_swap(), when=NOW - 60)
    solana.add(ME, 'too-old', sol_swap(), when=NOW - dc.DAY - 1)
    gecko.wallets[ME] = [trade(ME, 'both'), trade(ME, 'both'), trade(ME, 'unclear'), trade(ME, 'unlisted'),
                         trade(ME, 'too-new', NOW - 60)]
    result = dc.compare_with_solana(api, dc.Chain(solana, lambda s: None), [('p', trade(ME, 'x')['attributes'])], NOW)
    assert result == {'wallets': 1, 'in_both': 1, 'only_solana': 1, 'only_coingecko': 2,
                      'why_only_coingecko': {'sol_too': 1, 'not listed for this wallet': 1}}


def test_busy_wallets_and_unreadable_wallets_are_not_compared(api, solana):
    for n in range(dc.QUIET + 5):
        solana.add('busy', f's{n}', sol_swap())
    solana.add('missing', 'gone', sol_swap())
    del solana.txs['gone']
    trades = [('p', trade(wallet, 'x')['attributes']) for wallet in ('busy', 'missing')]
    result = dc.compare_with_solana(api, dc.Chain(solana, lambda s: None), trades, NOW)
    assert result == {'wallets_not_readable': 1, 'why_only_coingecko': {}} and api.calls == 0


def test_the_key_is_read_from_the_private_file_only(tmp_path, monkeypatch):
    monkeypatch.setenv('COINGECKO_API_KEY', 'from-somewhere-else')
    path = tmp_path / '.env'
    for text in (None, '', 'COINGECKO_API_KEY=\n', '# COINGECKO_API_KEY=x\n'):
        if text is not None:
            path.write_text(text, encoding='utf-8')
        with pytest.raises(SystemExit, match='No key is saved'):
            dc.load_key(path)
    path.write_text(f'# note\nCOINGECKO_API_KEY={KEY}\n', encoding='utf-8')
    assert dc.load_key(path) == KEY
