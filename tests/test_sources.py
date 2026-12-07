"""CoinGecko and Solana: every answer is checked before it is used, busy servers are retried, the key stays private."""
import json
import threading
from datetime import UTC, datetime
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
import requests
from chainkit.rpc import RpcError, SolanaRpc
from solders.keypair import Keypair

from swapcost.cache import Cache
from swapcost.chain import BATCH, LIMITED, MAINNET, Chain, ChainError, OutOfTime, slim
from swapcost.exact import PUMPFUN
from swapcost.gecko import Gecko, GeckoBusy, GeckoError, Leg, TooMany, clean, parse_leg, price_near
from swapcost.pace import Pace
from swapcost.swaps import SOL, read_swap

from .test_exact import POOL, TOKEN, buy, log, pump_tx
from .test_exact import VAULT as POOL_SOL
from .test_exact import key as address
from .test_swaps import ME, USDC, Tx

KEY = 'CG-notARealKeyJustForTests'
T = 1_790_000_000
SIGS = [str(Keypair().sign_message(bytes([n]))) for n in range(8)]


def stamp(when):
    return datetime.fromtimestamp(when, UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def row(tx=SIGS[0], when=T, **changes):
    attributes = {'tx_hash': tx, 'block_timestamp': stamp(when), 'pool_address': POOL, 'pool_dex': 'pumpswap',
                  'from_token_address': SOL, 'to_token_address': TOKEN, 'from_token_amount': '1.002',
                  'to_token_amount': '9900.990099', **changes}
    return {'attributes': attributes}


def reply(body, status=200, **headers):
    text = body if isinstance(body, str) else json.dumps(body)
    return SimpleNamespace(status_code=status, headers=headers, text=text)


class Server:
    """Answers like CoinGecko, from a list of planned replies or a function of the path."""

    def __init__(self, answer=None):
        self.calls, self.planned, self.answer = [], [], answer

    def get(self, url, params, headers, timeout):
        assert headers['x-cg-pro-api-key'] == KEY and KEY not in url + json.dumps(params)
        self.calls.append((url, dict(params)))
        if self.planned:
            planned = self.planned.pop(0)
            if isinstance(planned, Exception):
                raise planned
            return planned
        return self.answer(url, params)


class Clock:
    def __init__(self):
        self.now, self.waits = 0.0, []

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds


def gecko(answer=None):
    clock = Clock()
    server = Server(answer)
    return Gecko(KEY, Cache(), server, sleep=clock.sleep, clock=lambda: clock.now), server, clock


# ------------------------------------------------------------------------------------- reading CoinGecko's trades
def test_a_trade_is_read_and_checked():
    leg = parse_leg(row())
    assert leg == Leg(SIGS[0], T, POOL, 'pumpswap', SOL, TOKEN, D('1.002'), D('9900.990099'))


@pytest.mark.parametrize('change', [
    {'tx_hash': 'x'}, {'tx_hash': None}, {'pool_address': 'x'}, {'from_token_address': TOKEN},
    {'to_token_address': 5}, {'from_token_amount': '0'}, {'from_token_amount': '-1'}, {'to_token_amount': 'NaN'},
    {'to_token_amount': 'Infinity'}, {'to_token_amount': 1.5}, {'to_token_amount': '1' * 81},
    {'block_timestamp': '2026-11-10'}, {'block_timestamp': None}, {'pool_dex': None}, {'pool_dex': '<>'}])
def test_a_trade_that_does_not_make_sense_is_refused(change):
    with pytest.raises(ValueError):
        parse_leg(row(**change))
    with pytest.raises(ValueError):
        parse_leg({'nothing': 1})


def test_every_page_is_read_and_the_answer_is_kept_briefly():
    def answer(url, params):
        assert url.endswith(f'/onchain/networks/solana/wallets/{ME}/trades') and params['per_page'] == 300
        assert (params['from'], params['to'], params['include_anomalous']) == (T - 100, T + 100, 'true')
        if 'cursor' not in params:
            return reply({'data': [row(SIGS[0]), row(SIGS[1])], 'meta': {'next_cursor': 'page2'}})
        return reply({'data': [row(SIGS[2])], 'meta': {'next_cursor': None}})

    source, server, _ = gecko(answer)
    legs, unreadable = source.trades(ME, T - 100, T + 100)
    assert [leg.tx for leg in legs] == SIGS[:3] and unreadable == set()
    assert source.trades(ME, T - 100, T + 100)[0] == legs and len(server.calls) == 2


def test_a_trade_that_cannot_be_read_is_reported_and_never_dropped_quietly():
    source, _, _ = gecko(lambda url, params: reply({'data': [row(), row(SIGS[1], to_token_amount='0')]}))
    legs, unreadable = source.trades(ME, T - 100, T + 100)
    assert len(legs) == 1 and unreadable == {SIGS[1]}
    for bad in ([row(tx='x', to_token_amount='0')], 5, None):
        source, _, _ = gecko(lambda url, params, bad=bad: reply({'data': bad}))
        with pytest.raises(GeckoError, match='could not read'):
            source.trades(ME, T - 100, T + 100)


def test_answers_that_do_not_fit_are_refused():
    source, _, _ = gecko(lambda url, params: reply({'data': [row(when=T + 500)]}))
    with pytest.raises(GeckoError, match='outside the period'):
        source.trades(ME, T - 100, T + 100)
    source, _, _ = gecko(lambda url, params: reply({'data': [row()], 'meta': {'next_cursor': 'same'}}))
    with pytest.raises(GeckoError, match='could not read'):
        source.trades(ME, T - 100, T + 100)


def test_reading_stops_as_soon_as_there_are_too_many_swaps():
    pages = iter(range(100))
    source, server, _ = gecko(lambda url, params: reply({'data': [row(SIGS[next(pages) % 8])] * 3,
                                                         'meta': {'next_cursor': f'c{len(server.calls)}'}}))
    with pytest.raises(TooMany, match='more than 4 swaps'):
        source.trades(ME, T - 100, T + 100, most=4)
    assert len(server.calls) == 5


# ------------------------------------------------------------------------------------- a busy or unhappy server
def test_busy_answers_are_tried_again_after_waiting():
    source, server, clock = gecko(lambda url, params: reply({'data': []}))
    server.planned = [reply('{}', 429, **{'Retry-After': '7'}), requests.Timeout('secret'), reply('not json')]
    assert source.trades(ME, T - 100, T + 100) == ([], set())
    assert 7 in clock.waits and len(server.calls) == 4


def test_a_server_that_stays_busy_or_refuses_the_key_is_reported():
    source, server, _ = gecko()
    server.planned = [reply('{}', 503)] * 4
    with pytest.raises(GeckoBusy, match='busy'):
        source.trades(ME, T - 100, T + 100)
    for status, text in ((401, 'refused our API key'), (403, 'refused our API key'), (404, 'could not answer')):
        source, server, _ = gecko()
        server.planned = [reply({'error': KEY}, status)]
        with pytest.raises(GeckoError, match=text) as error:
            source.trades(ME, T - 100, T + 100)
        assert KEY not in str(error.value)


def test_a_key_is_needed():
    with pytest.raises(ValueError, match='API key'):
        Gecko('', Cache())


def test_calls_are_spaced_out():
    source, _, clock = gecko(lambda url, params: reply({'data': []}))
    for n in range(3):
        source.trades(ME, T - 100 - n, T + 100)
    assert clock.waits == pytest.approx([1 / 6, 1 / 6])


# ------------------------------------------------------------------------------------- prices and names
def candles(*rows):
    return reply({'data': {'attributes': {'ohlcv_list': [list(r) for r in rows]}}})


def test_the_last_price_never_includes_the_swaps_own_second():
    source, server, _ = gecko(lambda url, params: candles([T, 1, 9, 1, 9, 5], [T - 1, 1, 8, 1, 8, 5],
                                                          [T - 3, 1, 7, 1, 7, 5]))
    assert source.last_price(POOL, SOL, T) == (D(7), 2)
    url, params = server.calls[0]
    assert url.endswith(f'/pools/{POOL}/ohlcv/second') and params['token'] == SOL and params['currency'] == 'token'
    assert params['before_timestamp'] == T
    assert source.last_price(POOL, SOL, T) == (D(7), 2) and len(server.calls) == 1


@pytest.mark.parametrize('answer', [candles([T - 100, 1, 7, 1, 7, 5]), candles(), candles(['x']), reply({}),
                                    candles([T - 3, 1, 7, 9, 7, 5])])
def test_no_usable_recent_price_means_no_comparison(answer):
    source, _, _ = gecko(lambda url, params: answer)
    assert source.last_price(POOL, SOL, T) is None


def test_token_names_are_cleaned_and_unknown_tokens_left_out():
    def answer(url, params):
        found = url.rsplit('/', 1)[1].split(',')
        return reply({'data': [{'attributes': {'address': found[0], 'symbol': '<b>USD' + chr(0x202e) + 'C</b>',
                                               'name': 'A "real" coin\n'}}]})

    source, server, _ = gecko(answer)
    mints = [address(n) for n in range(60)]
    names = source.tokens(mints)
    assert list(names) == [mints[0], mints[50]] and len(server.calls) == 2         # 50 to a call
    assert names[mints[0]].symbol == 'bUSDC/b' and names[mints[0]].name == 'A real coin'
    assert source.tokens(mints) == names and len(server.calls) == 2


def test_clean_text():
    assert clean('  Pump\tToken  ', 40) == 'Pump Token' and clean(5, 9) == '' and clean('x' * 50, 16) == 'x' * 16
    assert clean('é', 5) == 'é'


def test_dollar_prices_use_the_nearest_recorded_price():
    def answer(url, params):
        assert url.endswith('/coins/solana/market_chart/range') and params['vs_currency'] == 'usd'
        rows = [[T, '150.1'], [T + 3600, '151.5'], [T + 7200, '0'], [T + 9000, 'null']]
        return reply('{"prices":[' + ','.join(f'[{t}000,{p}]' for t, p in rows) + ']}')

    source, _, _ = gecko(answer)
    history = source.dollar_prices('solana', T, T + 3600)
    assert history == [(T, D('150.1')), (T + 3600, D('151.5'))]
    assert price_near(history, T + 1700) == D('150.1') and price_near(history, T + 1900) == D('151.5')
    assert price_near(history, T + 3600 + 90 * 60) == D('151.5')
    assert price_near(history, T + 3601 + 90 * 60) is None and price_near([], T) is None


# ------------------------------------------------------------------------------------- Solana
class Rpc:
    def __init__(self, txs=None):
        self.txs, self.errors, self.calls, self.accounts = txs or {}, [], [], {}

    def genesis_hash(self):
        return MAINNET

    def transaction(self, signature, commitment):
        assert commitment == 'finalized'
        self.calls.append(signature)
        if self.errors:
            raise self.errors.pop(0)
        return self.txs.get(signature)

    def call(self, method, params):
        assert method == 'getMultipleAccounts' and params[1]['encoding'] == 'jsonParsed'
        self.calls.append(tuple(params[0]))
        return {'value': [self.accounts.get(mint) for mint in params[0]]}


def chain(*rpcs):
    clock = Clock()
    return Chain([('a', 3.0)] * len(rpcs), Cache(), rpcs=list(rpcs), sleep=clock.sleep, clock=lambda: clock.now)


def full(tx, signature=SIGS[0]):
    """A transaction as Solana sends it, with the parts we do not need."""
    tx = json.loads(json.dumps(tx))
    tx['transaction']['signatures'] = [signature, 'second-signer']
    tx['meta'].update(computeUnitsConsumed=5, rewards=[], returnData=None)
    tx['meta']['logMessages'] = [*tx['meta']['logMessages'], 'Program log: hello', 'Program X consumed 5 of 10']
    for item in tx['transaction']['message']['instructions']:
        item.update(accounts=['a'], data='xyz', stackHeight=None)
    return tx


def wallet_buy():
    raw = pump_tx(buy())
    tx = Tx().lamports(ME, -1_012_000_000).token(POOL, SOL, POOL_SOL, POOL_SOL).token(ME, TOKEN, 0, 5).build()
    tx['meta']['logMessages'] = raw['meta']['logMessages']
    tx['meta']['preTokenBalances'] += raw['meta']['preTokenBalances']
    return tx


def test_slim_keeps_everything_the_readers_need():
    original = full(wallet_buy())
    small = slim(original)
    assert read_swap(small, ME) == read_swap(original, ME)
    assert small['meta']['logMessages'] == log('pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA', buy())[0:1] + \
        [line for line in original['meta']['logMessages'] if line.startswith('Program data:')] + \
        ['Program pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA success']
    assert 'data' not in small['transaction']['message']['instructions'][0]
    assert len(json.dumps(small)) < len(json.dumps(original))


def test_missing_parts_stay_missing():
    tx = full(wallet_buy())
    for name in ('innerInstructions', 'logMessages', 'preTokenBalances'):
        changed = json.loads(json.dumps(tx))
        changed['meta'][name] = None
        assert slim(changed)['meta'][name] is None


def test_transactions_are_read_once_and_checked():
    rpc = Rpc({SIGS[0]: full(wallet_buy()), SIGS[1]: full(wallet_buy(), SIGS[2])})
    solana = chain(rpc)
    assert solana.transaction(SIGS[0]) == solana.transaction(SIGS[0]) and rpc.calls == [SIGS[0]]
    assert solana.transaction(SIGS[3]) is None
    with pytest.raises(ChainError, match='wrong transaction'):
        solana.transaction(SIGS[1])


def test_busy_servers_are_retried_and_other_errors_are_not():
    rpc = Rpc({SIGS[0]: full(wallet_buy())})
    rpc.errors = [RpcError('HTTP 429', transient=True), RpcError('try again later', code=-32019)]
    assert chain(rpc).transaction(SIGS[0]) is not None
    rpc.errors = [RpcError('HTTP 429', transient=True)] * 6
    with pytest.raises(ChainError, match='busy'):
        chain(rpc).transaction(SIGS[0])
    rpc.errors = [RpcError('invalid params', code=-32602)]
    with pytest.raises(ChainError, match='refused'):
        chain(rpc).transaction(SIGS[0])


def test_a_transaction_one_server_does_not_have_is_asked_for_on_the_other():
    """Found with real data: PublicNode sometimes says that a real transaction does not exist."""
    has_it, missing = Rpc({SIGS[0]: full(wallet_buy())}), Rpc()
    assert chain(missing, has_it).transaction(SIGS[0]) is not None
    assert missing.calls == [SIGS[0]] and has_it.calls == [SIGS[0]]
    assert chain(missing, Rpc()).transaction(SIGS[1]) is None


def test_requests_go_to_the_server_that_is_free_first():
    first, second = Rpc({s: full(wallet_buy(), s) for s in SIGS[:4]}), Rpc({s: full(wallet_buy(), s) for s in SIGS[:4]})
    solana = chain(first, second)
    for signature in SIGS[:4]:
        solana.transaction(signature)
    assert len(first.calls) == len(second.calls) == 2


def test_a_server_that_says_too_many_requests_is_left_alone_as_asked():
    """Found with real data: Solana's own server answers "HTTP 429" with "Retry-After: 10" after a burst."""
    for error, rest in (('getTransaction: HTTP 429', LIMITED), ('getTransaction: HTTP 503', 1)):
        clock, rpc = Clock(), Rpc({SIGS[0]: full(wallet_buy())})
        rpc.errors = [RpcError(error, transient=True)]
        solana = Chain([('a', 3.0)], Cache(), rpcs=[rpc], sleep=clock.sleep, clock=lambda c=clock: c.now)
        assert solana.transaction(SIGS[0]) is not None
        assert clock.now == pytest.approx(rest)


def test_a_busy_server_does_not_slow_down_the_other():
    busy, calm = Rpc({SIGS[0]: full(wallet_buy())}), Rpc({SIGS[0]: full(wallet_buy())})
    busy.errors = [RpcError('HTTP 429', transient=True)] * 3
    solana = chain(busy, calm)
    assert solana.transaction(SIGS[0]) is not None and calm.calls == [SIGS[0]]


def test_a_server_that_refuses_is_not_the_last_word():
    """Found with real data: one server refused a request for old history that the other could answer."""
    refuses, answers = Rpc(), Rpc({SIGS[0]: full(wallet_buy())})
    refuses.errors = [RpcError('history is not available from this node', code=-32011)]
    assert chain(refuses, answers).transaction(SIGS[0]) is not None
    both = Rpc(), Rpc()
    for rpc in both:
        rpc.errors = [RpcError('invalid params', code=-32602)]
    with pytest.raises(ChainError, match='refused'):
        chain(*both).transaction(SIGS[0])


def test_the_network_must_be_mainnet():
    rpc = Rpc()
    chain(rpc).check_network()
    wrong = Rpc()
    wrong.genesis_hash = lambda: 'devnet'
    with pytest.raises(ChainError, match='mainnet'):
        chain(rpc, wrong).check_network()


def test_token_fee_settings_are_read_in_batches_and_kept():
    rpc = Rpc()
    with_fee = {'data': {'parsed': {'info': {'extensions': [{'extension': 'transferFeeConfig'}]}}}}
    plain = {'data': {'parsed': {'info': {'extensions': []}}}}
    mints = [address(n) for n in range(150)]
    rpc.accounts = {m: (with_fee if n % 2 else plain) for n, m in enumerate(mints[:149])}
    solana = chain(rpc)
    found = solana.may_charge_fee(mints)
    assert [found[m] for m in mints[:4]] == [False, True, False, True] and found[mints[149]] is True  # unknown
    assert [len(c) for c in rpc.calls] == [BATCH] * 15
    assert solana.may_charge_fee(mints[:3]) == {m: found[m] for m in mints[:3]} and len(rpc.calls) == 15


def test_an_incomplete_answer_about_tokens_is_refused():
    rpc = Rpc()
    rpc.call = lambda method, params: {'value': [None]}
    with pytest.raises(ChainError, match='incomplete'):
        chain(rpc).may_charge_fee([address(1), address(2)])


# ------------------------------------------------------------------------------------- the speed limit and cache
def test_one_speed_limit_for_everyone_and_a_shared_pause():
    clock = Clock()
    pace = Pace(2, clock.sleep, lambda: clock.now)
    for _ in range(3):
        pace.wait()
    assert clock.waits == [0.5, 0.5]
    pace.pause(10)
    pace.wait()
    assert clock.now == pytest.approx(11)
    with pytest.raises(ValueError):
        Pace(0)


def test_the_cache_forgets_on_time(tmp_path):
    now = [100.0]
    cache = Cache(str(tmp_path / 'sub' / 'cache.db'), clock=lambda: now[0])
    cache.put('a', {'b': [1, 'two']}, 10)
    assert cache.get('a') == {'b': [1, 'two']} and cache.get('missing') is None
    now[0] = 111
    assert cache.get('a') is None and cache.prune() == 1


def test_the_usdc_helper_is_the_real_mint():
    assert USDC == 'usdc-mint'  # the swap tests use a made up name, so real addresses are only used here


# ------------------------------------------------------------------------------------- a pool's earlier transactions
class History(Rpc):
    def __init__(self, rows):
        super().__init__()
        self.rows, self.asked = rows, []

    def signatures_for_address(self, address, limit, before, commitment):
        assert commitment == 'finalized'
        self.asked.append((address, before, limit))
        return self.rows


def test_a_pools_history_is_read_checked_and_kept():
    rows = [{'signature': SIGS[1], 'slot': 9, 'blockTime': T, 'err': None, 'memo': None},
            {'signature': SIGS[2], 'slot': 9, 'blockTime': T, 'err': {'x': 1}},
            {'signature': SIGS[3], 'slot': 5, 'blockTime': None, 'err': None}]
    rpc = History(rows)
    solana = chain(rpc)
    found = solana.history(POOL, SIGS[0], 50)
    assert found == [{'signature': SIGS[1], 'slot': 9, 'time': T, 'failed': False},
                     {'signature': SIGS[2], 'slot': 9, 'time': T, 'failed': True},
                     {'signature': SIGS[3], 'slot': 5, 'time': None, 'failed': False}]
    assert solana.history(POOL, SIGS[0], 50) == found and rpc.asked == [(POOL, SIGS[0], 50)]


@pytest.mark.parametrize('rows', [
    [{'signature': SIGS[1], 'slot': 5}, {'signature': SIGS[2], 'slot': 9}],   # out of order
    [{'signature': SIGS[1]}],                                                  # no slot
    [{'slot': 5}],                                                             # no signature
    {'not': 'a list'}])
def test_a_history_that_does_not_make_sense_is_refused(rows):
    with pytest.raises(ChainError):
        chain(History(rows)).history(POOL, SIGS[0], 50)


def test_slim_keeps_the_data_of_a_direct_pumpfun_instruction_only():
    tx = full(wallet_buy())
    tx['transaction']['message']['instructions'] = [{'programId': PUMPFUN, 'accounts': ['a'], 'data': 'abc'},
                                                    {'programId': 'other', 'accounts': ['a'], 'data': 'xyz'}]
    tx['meta']['innerInstructions'] = [{'index': 0, 'instructions': [{'programId': PUMPFUN, 'data': 'def'}]}]
    small = slim(tx)
    assert small['transaction']['message']['instructions'] == [{'programId': PUMPFUN, 'data': 'abc'},
                                                               {'programId': 'other'}]
    assert small['meta']['innerInstructions'][0]['instructions'] == [{'programId': PUMPFUN}]


# ------------------------------------------------------------------------------------- time limits
def test_calls_inside_a_time_limit_stop_trying_at_the_limit():
    """Found in a review: one transaction can be tried 6 times, each try waiting for its turn and then up to 20 seconds
    for an answer, so a part of the report with a time limit could run minutes past it."""
    clock, rpc = Clock(), Rpc({SIGS[0]: full(wallet_buy())})
    rpc.errors = [RpcError('getTransaction: HTTP 503', transient=True)] * 6
    solana = Chain([('a', 3.0)], Cache(), rpcs=[rpc], sleep=clock.sleep, clock=lambda: clock.now)
    with solana.within(5), pytest.raises(OutOfTime):
        solana.transaction(SIGS[0])
    assert clock.now == 3 and len(rpc.calls) == 3  # tries at 0, 1 and 3 seconds: the next would start at 7


def test_a_rest_that_ends_after_the_limit_is_not_waited_for():
    clock, rpc = Clock(), Rpc({SIGS[0]: full(wallet_buy())})
    rpc.errors = [RpcError('getTransaction: HTTP 429', transient=True)]
    solana = Chain([('a', 3.0)], Cache(), rpcs=[rpc], sleep=clock.sleep, clock=lambda: clock.now)
    with solana.within(5), pytest.raises(OutOfTime):
        solana.transaction(SIGS[0])
    assert clock.now == 0  # Solana asked for 10 seconds of rest, which would end after the limit


class Session:
    """Stands in for the HTTP session of a real SolanaRpc, and keeps the timeout of each request."""

    def __init__(self, result):
        self.headers, self.timeouts, self.result = {}, [], result

    def post(self, url, json, timeout):
        self.timeouts.append(timeout)
        answer = {'jsonrpc': '2.0', 'id': json['id'], 'result': self.result}
        return SimpleNamespace(status_code=200, json=lambda: answer)


def test_each_try_inside_a_time_limit_waits_only_for_the_time_left():
    clock, session = Clock(), Session(MAINNET)
    rpc = SolanaRpc(['https://solana.example'], timeout=20, session=session)
    solana = Chain([('a', 3.0)], Cache(), rpcs=[rpc], sleep=clock.sleep, clock=lambda: clock.now)
    solana.check_network()
    assert session.timeouts == [20]                     # no limit: the usual timeout
    solana._checked = False
    clock.now = 100.0
    with solana.within(3):
        solana.check_network()
    assert session.timeouts[-1] == pytest.approx(3)     # only the time left


def test_a_time_limit_is_only_for_the_thread_that_set_it():
    """The website makes two reports at once with one Chain, so one report's limit must not cut the other's calls."""
    solana = chain(Rpc({SIGS[0]: full(wallet_buy()), SIGS[1]: full(wallet_buy(), SIGS[1])}))
    other = []
    with solana.within(0):
        worker = threading.Thread(target=lambda: other.append(solana.transaction(SIGS[0])))
        worker.start()
        worker.join()
        with pytest.raises(OutOfTime):
            solana.transaction(SIGS[1])
        assert solana.transaction(SIGS[0]) is not None  # already kept, so no call is needed
    assert other[0] is not None and solana.transaction(SIGS[1]) is not None


def test_the_nearer_of_two_time_limits_counts_and_each_ends_with_its_block():
    solana = chain(Rpc({SIGS[0]: full(wallet_buy())}))
    for first, second in ((60, 0), (0, 60)):
        with solana.within(first), solana.within(second), pytest.raises(OutOfTime):
            solana.transaction(SIGS[0])
    assert solana.transaction(SIGS[0]) is not None


def test_a_turn_moved_by_another_report_after_choosing_a_server_is_still_kept_to_the_limit():
    """Found in a review: the server was chosen by when it is free, then waited for separately. Another report can take
    that turn, or be told to rest, in between. Here it is told to rest 10 seconds just after we look."""
    clock, rpc = Clock(), Rpc({SIGS[0]: full(wallet_buy())})
    solana = Chain([('a', 3.0)], Cache(), rpcs=[rpc], sleep=clock.sleep, clock=lambda: clock.now)
    pace = solana.servers[0][1]
    wait = pace.wait

    def wait_after_another_report_rests(*args, **kwargs):
        pace.pause(10)          # another report hears "HTTP 429" after we looked, before we wait
        return wait(*args, **kwargs)

    pace.wait = wait_after_another_report_rests
    with solana.within(5), pytest.raises(OutOfTime):
        solana.transaction(SIGS[0])
    assert clock.now == 0 and rpc.calls == []       # nothing waited past the limit, and nothing was sent


def test_a_turn_after_the_limit_is_not_taken():
    clock = Clock()
    pace = Pace(1.0, clock.sleep, lambda: clock.now)
    assert pace.wait(until=5) and clock.now == 0     # the first turn is now
    pace.pause(10)
    assert not pace.wait(until=5) and clock.now == 0  # its turn would come at 10: not taken, nothing reserved
    assert pace.next_free() == 10
    assert pace.wait() and clock.now == 10           # with no limit it still waits, as before


def test_when_the_chosen_server_cannot_answer_in_time_another_free_server_is_asked():
    """Found in a review: with two servers, giving up as soon as the chosen one's turn moved past the limit could stop a
    report that the other server could still have answered in time."""
    clock = Clock()
    told_to_rest, free = Rpc({SIGS[0]: full(wallet_buy())}), Rpc({SIGS[0]: full(wallet_buy())})
    solana = Chain([('a', 3.0), ('b', 3.0)], Cache(), rpcs=[told_to_rest, free], sleep=clock.sleep,
                   clock=lambda: clock.now)
    pace = solana.servers[0][1]
    wait = pace.wait

    def wait_after_another_report_rests(*args, **kwargs):
        pace.pause(10)          # another report hears "HTTP 429" from this server just as we wait for it
        return wait(*args, **kwargs)

    pace.wait = wait_after_another_report_rests
    with solana.within(5):
        assert solana.transaction(SIGS[0]) is not None
    assert told_to_rest.calls == [] and free.calls == [SIGS[0]] and clock.now == 0


def test_when_no_server_can_answer_in_time_the_limit_still_holds():
    clock = Clock()
    first, second = Rpc({SIGS[0]: full(wallet_buy())}), Rpc({SIGS[0]: full(wallet_buy())})
    solana = Chain([('a', 3.0), ('b', 3.0)], Cache(), rpcs=[first, second], sleep=clock.sleep, clock=lambda: clock.now)
    for _, pace in solana.servers:
        pace.pause(10)
    with solana.within(5), pytest.raises(OutOfTime):
        solana.transaction(SIGS[0])
    assert first.calls == second.calls == [] and clock.now == 0


def test_a_server_that_said_it_does_not_have_a_transaction_is_not_asked_again_just_to_beat_the_limit():
    """When the other server is too busy to answer in time, the report stops: asking the server that already said no
    would only turn "out of time" into "not found"."""
    clock = Clock()
    missing, busy = Rpc(), Rpc({SIGS[0]: full(wallet_buy())})
    solana = Chain([('a', 3.0), ('b', 3.0)], Cache(), rpcs=[missing, busy], sleep=clock.sleep, clock=lambda: clock.now)
    solana.servers[1][1].pause(10)
    with solana.within(5), pytest.raises(OutOfTime):
        solana.transaction(SIGS[0])
    assert missing.calls == [SIGS[0]] and busy.calls == []


def test_a_rest_asked_for_while_a_call_waits_for_its_turn_holds_that_call_too():
    """Found in a review: a call that has its turn and is sleeping until it must not go out during a rest that another
    call was asked for meanwhile ("HTTP 429"). It waits for the rest to end, then takes a new turn."""
    clock, told = Clock(), []

    def sleep(seconds):
        clock.now += seconds / 2
        if not told:                       # halfway through the sleep, another call hears "HTTP 429"
            told.append(clock.now)
            pace.pause(10)
        clock.now += seconds / 2

    pace = Pace(1.0, sleep, lambda: clock.now)
    assert pace.wait() and clock.now == 0   # the first call goes now; the next turn is at 1
    assert pace.wait()
    assert told == [0.5] and clock.now == pytest.approx(10.5)  # not at 1: the rest asked for at 0.5 lasts until 10.5


def test_a_rest_that_now_runs_past_the_limit_gives_the_turn_up():
    clock, told = Clock(), []

    def sleep(seconds):
        clock.now += seconds
        if not told:
            told.append(clock.now)
            pace.pause(10)

    pace = Pace(1.0, sleep, lambda: clock.now)
    pace.wait()
    assert not pace.wait(until=5) and clock.now == 1  # the rest now ends at 11: no call goes out during it


def test_a_server_told_to_rest_while_we_waited_for_it_is_passed_over_for_the_other():
    clock, told = Clock(), []
    first, second = Rpc({SIGS[0]: full(wallet_buy())}), Rpc({SIGS[0]: full(wallet_buy())})

    def sleep(seconds):
        clock.now += seconds
        if not told:                       # while we wait for the first server, it says "HTTP 429" to another report
            told.append(clock.now)
            solana.servers[0][1].pause(10)

    solana = Chain([('a', 1.0), ('b', 0.5)], Cache(), rpcs=[first, second], sleep=sleep, clock=lambda: clock.now)
    solana.servers[0][1].wait()            # nobody sleeps yet: the first server's next turn is at 1, the second's at 2
    solana.servers[1][1].wait()
    assert clock.now == 0 and told == []
    with solana.within(5):
        assert solana.transaction(SIGS[0]) is not None
    assert told == [1] and first.calls == [] and second.calls == [SIGS[0]] and clock.now == 2


def test_a_long_running_cache_clears_out_what_has_expired_by_itself():
    """Expired entries were only removed when the server started, so a server left running kept every one."""
    now = [100.0]
    cache = Cache(clock=lambda: now[0])
    cache.put('old', 1, 10)
    now[0] = 200.0
    cache.put('new', 2, 10_000)                        # within the hour: nothing is cleared yet
    assert cache._db.execute('SELECT COUNT(*) FROM saved').fetchone()[0] == 2
    now[0] = 100.0 + 3601
    cache.put('later', 3, 10_000)                      # an hour on: the expired one goes
    assert cache._db.execute('SELECT key FROM saved ORDER BY key').fetchall() == [('later',), ('new',)]
    assert cache.get('new') == 2 and cache.get('later') == 3
