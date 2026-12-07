"""Jupiter routes: the quote and limit from Jupiter's own instruction, and what the route delivered from its records.

The fixtures are real routed swaps from Solana mainnet (December 2026), kept as the cache keeps them (chain.slim)."""
import copy
import json
from contextlib import contextmanager
from decimal import Decimal as D
from pathlib import Path

import pytest

from swapcost import report
from swapcost.chain import OutOfTime
from swapcost.exact import base58
from swapcost.jupiter import EXACT_OUT, PROGRAM, ROUTES, Route, read_route
from swapcost.replay import SETTINGS, NoReplay, RouteReplay, replay_swap

FIXTURES = json.loads((Path(__file__).parent / 'data' / 'jupiter_routes.json').read_text(encoding='utf-8'))
ALPHABET = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'


def encode(raw: bytes) -> str:
    n, out = int.from_bytes(raw, 'big'), ''
    while n:
        n, r = divmod(n, 58)
        out = ALPHABET[r] + out
    return '1' * (len(raw) - len(raw.lstrip(b'\0'))) + out


def case(name):
    item = FIXTURES[name]
    return copy.deepcopy(item['tx']), item['wallet']


def route_step(tx):
    return next(ix for ix in tx['transaction']['message']['instructions']
                if ix.get('programId') == PROGRAM and base58(ix['data'])[:8] in ROUTES)


# ------------------------------------------------------------------------------------- real routes
@pytest.mark.parametrize('name, instruction, trades, split', [
    ('v1', 'route', 2, False),
    ('v2_fee_charged', 'route_v2', 2, False),
    ('v2_fee_not_charged', 'route_v2', 1, False),
    ('split', 'route_v2', 4, True),
    ('token_ledger', 'route_with_token_ledger', 2, False),
    ('shared_shared_accounts_route', 'shared_accounts_route', 3, False),
    ('shared_shared_accounts_route_v2', 'shared_accounts_route_v2', 2, False),
    ('refused_at_half', 'route_v2', None, None),
])
def test_every_kind_of_real_route_is_read_and_passes_its_own_limit(name, instruction, trades, split):
    tx, wallet = case(name)
    route = read_route(tx, wallet)
    assert isinstance(route, Route) and route.name == instruction
    assert route.passes(route.slippage_bps)          # it went through, so it passed Jupiter's own check
    if trades is not None:
        assert len(route.legs) == trades and route.split is split


def test_a_charged_platform_fee_comes_off_what_the_route_delivered():
    charged = read_route(*case('v2_fee_charged'))
    assert charged.fee_bps == 20 and charged.fee_charged
    total = sum(leg.received_amount for leg in charged.legs if leg.received == charged.legs[-1].received)
    assert charged.delivered == total - total * 20 // 10_000
    not_charged = read_route(*case('v2_fee_not_charged'))
    assert not_charged.fee_bps == 10 and not not_charged.fee_charged
    assert not_charged.delivered == not_charged.legs[-1].received_amount


def test_a_route_that_delivered_well_below_its_quote_is_refused_by_tight_limits():
    route = read_route(*case('refused_at_half'))
    assert (route.quoted, route.delivered, route.slippage_bps) == (55654730, 55011400, 1000)
    assert D('0.0115') < route.needed < D('0.0116')
    found = replay_swap(None, None, route)
    assert isinstance(found, RouteReplay)
    assert [found.result(s) for s in SETTINGS] == ['refused', 'refused', 'through', 'through']


def test_the_limit_boundary_is_jupiters_own_integer_check():
    route = Route('route_v2', 10_000, 9_950, 100, 0, False, ())
    assert route.passes(50) and not Route('route_v2', 10_000, 9_949, 100, 0, False, ()).passes(50)


# ------------------------------------------------------------------------------------- what is never replayed
def test_a_route_run_by_another_wallet_is_not_replayed():
    tx, _ = case('v1')
    assert read_route(tx, 'So11111111111111111111111111111111111111112') == 'jupiter_not_yours'


def test_two_route_instructions_are_not_replayed():
    tx, wallet = case('v1')
    step = route_step(tx)
    tx['transaction']['message']['instructions'].append(copy.deepcopy(step))
    assert read_route(tx, wallet) == 'jupiter_several'


def test_an_exact_out_route_is_not_replayed_yet():
    tx, wallet = case('v1')
    step = route_step(tx)
    step['data'] = encode(next(iter(EXACT_OUT)) + base58(step['data'])[8:])
    assert read_route(tx, wallet) == 'jupiter_exact_out'


def test_a_route_without_jupiters_records_is_not_replayed():
    tx, wallet = case('v2_fee_not_charged')
    for group in tx['meta']['innerInstructions']:
        group['instructions'] = [i for i in group['instructions'] if i.get('programId') != PROGRAM]
    tx['meta']['logMessages'] = [line for line in tx['meta']['logMessages'] if not line.startswith('Program data: ')]
    assert read_route(tx, wallet) == 'jupiter_no_events'


def test_a_quote_the_route_could_not_have_passed_means_we_misread_it():
    tx, wallet = case('v2_fee_not_charged')
    step = route_step(tx)
    data = bytearray(base58(step['data']))
    data[16:24] = (int.from_bytes(data[16:24], 'little') * 2).to_bytes(8, 'little')   # double the quote
    step['data'] = encode(bytes(data))
    assert read_route(tx, wallet) == 'jupiter_mismatch'


def test_an_unknown_jupiter_instruction_and_no_jupiter_at_all():
    tx, wallet = case('v1')
    route_step(tx)['data'] = encode(bytes(8) + bytes(30))
    assert read_route(tx, wallet) == 'jupiter_unknown'
    tx['transaction']['message']['instructions'] = [ix for ix in tx['transaction']['message']['instructions']
                                                    if ix.get('programId') != PROGRAM]
    assert read_route(tx, wallet) is None


def test_a_swap_without_jupiter_is_replayed_as_before_and_a_reason_is_kept():
    assert replay_swap(None, None, None) == NoReplay('route')
    assert replay_swap(None, None, 'jupiter_several').message.startswith('This transaction called Jupiter')


# ------------------------------------------------------------------------------------- in a report
class Chain:
    def __init__(self, txs):
        self.txs, self.asked = txs, []

    def transaction(self, signature):
        self.asked.append(signature)
        return copy.deepcopy(self.txs.get(signature))


def test_a_swap_we_cannot_measure_still_gets_its_jupiter_route_replayed():
    tx, wallet = case('split')
    chain = Chain({'split': tx})
    results = [report.Skipped('split', 2, 'unsupported', 'raydium'), report.Skipped('old', 1, 'unsupported', 'meteora'),
               report.Skipped('other', 3, 'route')]
    found = report._unmeasured_routes(chain, wallet, results, lambda *_: None, lambda: 0)
    assert chain.asked == ['split', 'old'] and isinstance(found['split'], Route) and 'old' not in found
    skipped = [report.replace(results[0], route=found['split']), results[1]]
    assembled = report._assemble(wallet, 7, 0, 10, skipped, {}, {}, {})
    item = next(s for s in assembled['skipped'] if s['tx'] == 'split')
    assert item['replay']['used'] == 'jupiter' and item['replay']['route']['split'] is True
    replayed = assembled['summary']['replay']
    assert (replayed['replayed'], replayed['jupiter'], replayed['unmeasured'], replayed['not']) == (1, 1, 1, {})
    assert 'replay' not in next(s for s in assembled['skipped'] if s['tx'] == 'old')


def test_unmeasured_routes_stop_at_the_limit_and_the_time_limit(monkeypatch):
    results = [report.Skipped(f'tx{n}', n, 'unsupported') for n in range(5)]
    monkeypatch.setattr(report, 'ROUTE_LIMIT', 2)
    chain = Chain({})
    report._unmeasured_routes(chain, 'w', results, lambda *_: None, lambda: 0)
    assert chain.asked == ['tx4', 'tx3']                  # the newest first, and no more than the limit
    ticks = iter([0, 0, report.ROUTE_SECONDS + 1, 99, 99])
    chain = Chain({})
    report._unmeasured_routes(chain, 'w', results, lambda *_: None, lambda: next(ticks))
    assert chain.asked == ['tx4']                           # then the time ran out


def test_a_route_that_traded_other_tokens_is_not_this_swaps():
    tx, wallet = case('v1')
    route = read_route(tx, wallet)

    class Swap:
        paid_mint, received_mint = route.legs[0].paid, route.received

    assert report._route_for(tx, wallet, Swap()) == route
    Swap.received_mint = 'So11111111111111111111111111111111111111112' if route.received != Swap.received_mint \
        else 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'
    Swap.paid_mint = 'Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB'
    assert report._route_for(tx, wallet, Swap()) == 'jupiter_other_tokens'


# ------------------------------------------------------------------------------------- the platform fee
TOKEN_PROGRAM = 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA'


def with_transfer(name, source, destination, amount):
    """A real route, with one more token transfer inside Jupiter's instruction."""
    tx, wallet = case(name)
    index = next(i for i, ix in enumerate(tx['transaction']['message']['instructions'])
                 if ix.get('programId') == PROGRAM and base58(ix['data'])[:8] in ROUTES)
    group = next(g for g in tx['meta']['innerInstructions'] if g['index'] == index)
    group['instructions'].append({'programId': TOKEN_PROGRAM, 'parsed': {'type': 'transfer', 'info': {
        'source': source, 'destination': destination, 'authority': wallet, 'amount': str(amount)}}})
    return tx, wallet


def fee_cut(name):
    route = read_route(*case(name))
    total = sum(leg.received_amount for leg in route.legs
                if leg.received == route.received and leg.paid != route.received)
    return route, total * route.fee_bps // 10_000


def test_a_transfer_the_size_of_the_fee_that_does_not_pay_the_fee_account_is_not_the_fee():
    """The route sets a fee that was not charged. A transfer of exactly that amount, between two other accounts,
    must not be taken for it."""
    route, cut = fee_cut('v2_fee_not_charged')
    accounts = route_step(case('v2_fee_not_charged')[0])['accounts']
    tx, wallet = with_transfer('v2_fee_not_charged', accounts[2], accounts[20 if len(accounts) > 20 else 3], cut)
    again = read_route(tx, wallet)
    assert isinstance(again, Route) and not again.fee_charged and again.delivered == route.delivered


def test_the_fee_is_the_transfer_from_the_routes_output_to_the_fee_account():
    """With the right transfer, the same route counts as charged: exactly the fee, from the account that collected the
    output (the trader's, in route_v2) to the account right after the named ones."""
    route, cut = fee_cut('v2_fee_not_charged')
    accounts = route_step(case('v2_fee_not_charged')[0])['accounts']
    tx, wallet = with_transfer('v2_fee_not_charged', accounts[2], accounts[10], cut)
    again = read_route(tx, wallet)
    assert again.fee_charged and again.delivered == route.delivered - cut


@pytest.mark.parametrize('name', ['v2_fee_charged', 'shared_shared_accounts_route_v2'])
def test_real_fees_paid_from_the_routes_output_to_the_fee_account_are_found(name):
    route, cut = fee_cut(name)
    assert route.fee_charged and cut > 0


def test_another_amount_between_the_output_and_the_fee_account_cannot_be_read():
    _, cut = fee_cut('v2_fee_not_charged')
    accounts = route_step(case('v2_fee_not_charged')[0])['accounts']
    tx, wallet = with_transfer('v2_fee_not_charged', accounts[2], accounts[10], cut + 1)
    assert read_route(tx, wallet) == 'jupiter_fee_unchecked'


def test_a_fee_set_in_an_older_instruction_is_not_replayed():
    """No swap in our sample paid a fee through the older instructions, so we do not guess how they pay it."""
    tx, wallet = case('v1')
    step = route_step(tx)
    data = bytearray(base58(step['data']))
    data[-1] = 50                                                    # platform_fee_bps, the last byte in v1
    step['data'] = encode(bytes(data))
    assert read_route(tx, wallet) == 'jupiter_fee_unchecked'


class Timed(Chain):
    """A chain with a time limit that runs out on its second transaction."""

    def __init__(self, txs):
        super().__init__(txs)
        self.limits = []

    @contextmanager
    def within(self, seconds):
        self.limits.append(seconds)
        yield

    def transaction(self, signature):
        if self.asked:
            self.asked.append(signature)
            raise OutOfTime('The time limit ran out.')
        return super().transaction(signature)


def test_reading_routes_stops_when_solana_runs_out_of_time():
    results = [report.Skipped(f'tx{n}', n, 'unsupported') for n in range(5)]
    chain = Timed({})
    assert report._unmeasured_routes(chain, 'w', results, lambda *_: None, lambda: 0) == {}
    assert chain.asked == ['tx4', 'tx3'] and chain.limits == [report.ROUTE_SECONDS]


def test_market_movement_is_read_within_its_time_limit():
    chain = Timed({})
    assert report._movements(chain, 'w', [], {}, lambda *_: None, lambda: 0) == {}
    assert chain.limits == [report.MOVE_SECONDS]
