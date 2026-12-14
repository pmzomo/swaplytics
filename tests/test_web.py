"""The website: starting a report, asking how it is going, and the protections around it."""
import asyncio
import os
import threading
import time

import pytest
from fastapi.testclient import TestClient

from swapcost.chain import ChainError
from swapcost.gecko import GeckoError
from swapcost.report import Dates, ReportError
from swapcost.web import GONE, KEEP, MAX_BODY, Jobs, Limiter, Settings, Shield, create_app, load_env

WALLET = 'So11111111111111111111111111111111111111112'  # any valid address


def settings(**changes):
    return Settings(key='test', **changes)


def client_for(run, **changes):
    return TestClient(create_app(settings(**changes), run))


def finished(client, name, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        answer = client.get(f'/api/reports/{name}').json()
        if answer['state'] != 'working':
            return answer
        time.sleep(0.01)
    raise AssertionError('the report did not finish')


def test_a_report_runs_and_the_page_fetches_it():
    seen = []

    def run(wallet, days, progress):
        progress('transactions', 1, 2)
        seen.append((wallet, days))
        return {'summary': {'measured': 1}}

    client = client_for(run)
    started = client.post('/api/reports', json={'wallet': f'  {WALLET} ', 'days': 7})
    assert started.status_code == 202
    answer = finished(client, started.json()['id'])
    assert answer == {'state': 'done', 'step': 'transactions', 'done': 1, 'total': 2,
                      'report': {'summary': {'measured': 1}}}
    assert seen == [(WALLET, 7)]


def test_progress_is_shown_while_working():
    release = threading.Event()

    def run(wallet, days, progress):
        progress('transactions', 3, 10)
        release.wait(5)
        return {}

    client = client_for(run)
    name = client.post('/api/reports', json={'wallet': WALLET, 'days': 1}).json()['id']
    for _ in range(200):
        answer = client.get(f'/api/reports/{name}').json()
        if answer['done'] == 3:
            break
        time.sleep(0.01)
    assert answer == {'state': 'working', 'step': 'transactions', 'done': 3, 'total': 10}
    release.set()
    assert finished(client, name)['state'] == 'done'


@pytest.mark.parametrize(('error', 'shown'), [
    (ReportError('That is not a valid Solana wallet address.'), 'That is not a valid Solana wallet address.'),
    (GeckoError('CoinGecko refused our API key.'), 'CoinGecko refused our API key.'),
    (ChainError('Solana refused this request.'), 'Solana refused this request.'),
    (KeyError('inside'), 'Something went wrong on our side. Please try again.'),
])
def test_errors_are_shown_in_plain_words(error, shown):
    def run(wallet, days, progress):
        raise error

    client = client_for(run)
    name = client.post('/api/reports', json={'wallet': WALLET, 'days': 30}).json()['id']
    answer = finished(client, name)
    assert answer['state'] == 'failed'
    assert answer['error'] == shown
    assert 'inside' not in answer['error']


@pytest.mark.parametrize(('body', 'shown'), [
    ({'wallet': WALLET, 'days': 5}, 'Choose 1, 7 or 30 days.'),
    ({'wallet': 'not a wallet', 'days': 7}, 'That is not a valid Solana wallet address.'),
    ({'wallet': WALLET[:-1] + '0', 'days': 7}, 'That is not a valid Solana wallet address.'),
    ({'wallet': WALLET * 2, 'days': 7}, 'Please paste a Solana wallet address and choose a period.'),
    ({'days': 7}, 'Please paste a Solana wallet address and choose a period.'),
    ({'wallet': WALLET, 'days': 'seven'}, 'Please paste a Solana wallet address and choose a period.'),
])
def test_bad_requests_are_refused_before_any_work(body, shown):
    ran = []
    client = client_for(lambda *a: ran.append(a) or {}, starts_per_minute=50)
    answer = client.post('/api/reports', json=body)
    assert answer.status_code == 422
    assert answer.json() == {'error': shown}
    assert ran == []


def test_unknown_or_expired_reports():
    client = client_for(lambda *a: {})
    for name in ('nope', 'x' * 41):
        answer = client.get(f'/api/reports/{name}')
        assert answer.status_code == 404
        assert answer.json() == {'error': 'This report has expired. Please start a new one.'}
    assert client.get('/nothing-here').json() == {'error': 'This page does not exist.'}


def test_big_requests_are_refused():
    client = client_for(lambda *a: {})
    big = {'wallet': WALLET, 'days': 7, 'padding': 'x' * MAX_BODY}
    assert client.post('/api/reports', json=big).status_code == 413

    def pieces():  # no length given up front, so the limit is checked while reading
        for _ in range(4):
            yield b'x' * 1000

    answer = client.post('/api/reports', content=pieces(), headers={'Content-Type': 'application/json'})
    assert answer.status_code == 413
    assert answer.json() == {'error': 'That request is too big.'}


@pytest.mark.parametrize('length', [b'5000', b'abc'])
def test_a_request_that_says_it_is_too_big_is_refused_before_reading(length):
    read, sent = [], []

    async def app(scope, receive, send):  # pragma: no cover - must never be reached
        read.append('app')

    async def receive():  # pragma: no cover - must never be called
        read.append('receive')
        return {'type': 'http.request', 'body': b'', 'more_body': False}

    async def send(message):
        sent.append(message)

    scope = {'type': 'http', 'method': 'POST', 'path': '/api/reports', 'headers': [(b'content-length', length)],
             'client': ('1.2.3.4', 1), 'query_string': b''}
    asyncio.run(Shield(app, Limiter(5), False)(scope, receive, send))
    assert sent[0]['status'] == 413 and read == []


def test_each_visitor_can_only_start_so_many_reports():
    client = client_for(lambda *a: {}, starts_per_minute=2, jobs_at_once=5)
    codes = [client.post('/api/reports', json={'wallet': WALLET, 'days': 1}).status_code for _ in range(3)]
    assert codes == [202, 202, 429]


def test_a_proxy_address_is_only_used_when_trusted():
    ask = {'wallet': WALLET, 'days': 1}
    trusted = client_for(lambda *a: {}, starts_per_minute=1, jobs_at_once=5, trust_proxy=True)
    codes = [trusted.post('/api/reports', json=ask, headers={'X-Real-IP': ip}).status_code for ip in ('a', 'b', 'a')]
    assert codes == [202, 202, 429]
    untrusted = client_for(lambda *a: {}, starts_per_minute=1, jobs_at_once=5)
    codes = [untrusted.post('/api/reports', json=ask, headers={'X-Real-IP': ip}).status_code for ip in ('a', 'b')]
    assert codes == [202, 429]


def test_only_so_many_reports_run_at_once():
    release = threading.Event()

    def run(wallet, days, progress):
        release.wait(5)
        return {}

    client = client_for(run, jobs_at_once=1)
    ask = {'wallet': WALLET, 'days': 1}
    first = client.post('/api/reports', json=ask)
    busy = client.post('/api/reports', json=ask)
    assert (first.status_code, busy.status_code) == (202, 503)
    assert 'try again in a minute' in busy.json()['error']
    release.set()
    finished(client, first.json()['id'])
    assert client.post('/api/reports', json=ask).status_code == 202


def test_pages_and_files_carry_security_headers():
    client = client_for(lambda *a: {})
    for path, kind in (('/', 'text/html'), ('/how', 'text/html'), ('/static/app.js', 'javascript'),
                       ('/static/format.js', 'javascript'), ('/static/style.css', 'text/css'),
                       ('/api/health', 'application/json')):
        answer = client.get(path)
        assert answer.status_code == 200, path
        assert kind in answer.headers['content-type'], path
        assert "script-src 'self'" in answer.headers['content-security-policy']
        assert "frame-ancestors 'none'" in answer.headers['content-security-policy']
        assert answer.headers['x-content-type-options'] == 'nosniff'
        assert answer.headers['referrer-policy'] == 'no-referrer'
        assert answer.headers['cache-control'] == ('no-store' if path.startswith('/api/') else 'no-cache')
    assert client.get('/docs').status_code == 404
    assert client.get('/openapi.json').status_code == 404


def test_pages_credit_coingecko_and_have_no_inline_code():
    client = client_for(lambda *a: {})
    for path in ('/', '/how'):
        page = client.get(path).text
        assert 'CoinGecko API' in page
        assert '<script>' not in page and 'style="' not in page and 'onclick' not in page
        assert '—' not in page  # no long dashes in the writing


# ------------------------------------------------------------------------------------- the parts, with a clock we move
class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def wait_for(condition, seconds=5):
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > end:
            raise AssertionError('timed out')
        time.sleep(0.005)


def test_the_work_stops_when_the_page_stops_asking():
    clock, started = Clock(), threading.Event()

    def run(wallet, days, progress):
        started.set()
        while True:
            progress('transactions', 0, 1)
            time.sleep(0.001)

    jobs = Jobs(run, 1, clock=clock)
    name = jobs.start(WALLET, 1)
    assert started.wait(5)
    clock.now = GONE - 1
    assert jobs.look(name)['state'] == 'working'  # asking keeps it going
    clock.now = 2 * GONE + 1
    wait_for(lambda: jobs._jobs[name].state != 'working')
    assert jobs.look(name) == {'state': 'stopped', 'step': 'transactions', 'done': 0, 'total': 1,
                               'error': 'The report stopped because the page was closed.'}
    jobs.start(WALLET, 1)  # its place was given back


def test_finished_reports_are_deleted_after_ten_minutes():
    clock = Clock()
    jobs = Jobs(lambda *a: {'kept': True}, 1, clock=clock)
    name = jobs.start(WALLET, 1)
    wait_for(lambda: jobs._jobs[name].state == 'done')
    clock.now = KEEP - 1
    assert jobs.look(name)['report'] == {'kept': True}
    clock.now = KEEP + 1
    assert jobs.look(name) is None
    assert jobs._jobs == {}


def test_report_names_cannot_be_guessed():
    jobs = Jobs(lambda *a: {}, 50)
    names = {jobs.start(WALLET, 1) for _ in range(20)}
    assert len(names) == 20
    assert all(len(name) >= 24 for name in names)


def test_the_limiter_forgets_after_a_minute():
    clock = Clock()
    limiter = Limiter(2, clock=clock)
    assert [limiter.allow('a'), limiter.allow('a'), limiter.allow('a'), limiter.allow('b')] == [True, True, False, True]
    clock.now = 60.5
    assert limiter.allow('a')


def test_settings_from_the_environment(monkeypatch):
    monkeypatch.setenv('COINGECKO_API_KEY', ' key ')
    monkeypatch.setenv('SOLANA_RPC_URLS', 'https://one.example/?api-key=abc=1 5, https://two.example')
    monkeypatch.setenv('SWAPCOST_TRUST_PROXY', 'yes')
    found = Settings.from_env()
    assert found.key == 'key'
    assert found.servers == [('https://one.example/?api-key=abc=1', 5.0), ('https://two.example', 2.0)]
    assert found.trust_proxy is True
    monkeypatch.delenv('SOLANA_RPC_URLS')
    monkeypatch.delenv('SWAPCOST_TRUST_PROXY')
    assert len(Settings.from_env().servers) == 2
    assert Settings.from_env().trust_proxy is False


def test_env_file_never_replaces_what_is_set(tmp_path, monkeypatch):
    env = tmp_path / '.env'
    env.write_text('# a note\nSWAPCOST_A="from file"\nSWAPCOST_B=from file\nnot a setting\n', encoding='utf-8')
    monkeypatch.setenv('SWAPCOST_B', 'already set')
    monkeypatch.delenv('SWAPCOST_A', raising=False)
    load_env(env)
    assert os.environ['SWAPCOST_A'] == 'from file'
    assert os.environ['SWAPCOST_B'] == 'already set'
    load_env(tmp_path / 'missing')


def test_chosen_dates_reach_the_report():
    seen = []
    client = client_for(lambda wallet, period, progress: seen.append(period) or {})
    ask = {'wallet': WALLET, 'first': '2026-01-05', 'last': '2026-01-07'}
    assert finished(client, client.post('/api/reports', json=ask).json()['id'])['state'] == 'done'
    assert seen == [Dates('2026-01-05', '2026-01-07')]


@pytest.mark.parametrize(('period', 'shown'), [
    ({'first': '2026-01-07', 'last': '2026-01-05'}, 'The end date is before the start date.'),
    ({'first': '2026-01-01', 'last': '2026-01-31'}, 'Choose up to 30 days.'),
    ({'first': '2026-01-01', 'last': '2999-01-01'}, 'The end date is in the future. Dates are in UTC.'),
    ({'first': 'yesterday', 'last': '2026-01-05'}, 'Choose a start date and an end date.'),
    ({'first': '2026-01-01'}, 'Please paste a Solana wallet address and choose a period.'),
    ({'days': 7, 'first': '2026-01-01', 'last': '2026-01-02'},
     'Please paste a Solana wallet address and choose a period.'),
    ({}, 'Please paste a Solana wallet address and choose a period.'),
])
def test_wrong_dates_are_refused_before_any_work(period, shown):
    ran = []
    client = client_for(lambda *a: ran.append(a) or {}, starts_per_minute=50)
    answer = client.post('/api/reports', json={'wallet': WALLET, **period})
    assert (answer.status_code, answer.json(), ran) == (422, {'error': shown}, [])
