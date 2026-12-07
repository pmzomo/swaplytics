"""Market movement: the price in the seconds before a swap, from the pool's earlier trades, in Solana's order."""
from decimal import Decimal as D
from decimal import localcontext

import pytest

from swapcost import movement
from swapcost.chain import OutOfTime
from swapcost.exact import BUY, PUMPSWAP, price_ratio, read_fill
from swapcost.movement import Movement, NoMovement, measure
from swapcost.swaps import SOL

from .test_exact import EFFECTIVE, POOL, TOKEN, TOKENS, VAULT, buy, key, log, pump_record, pump_tx

WALLET, X, Y = key(42), key(60), key(61)
SLOT, TIME = 1000, 1_790_000_000


def trade(amount, quote, *, tokens_after, effective_after, trader=None, sell_it=False):
    """A record for a trade that leaves the pool at (tokens_after, effective_after)."""
    if sell_it:
        before = (tokens_after - amount, effective_after + quote)
        return pump_record(b'\x3e\x2f\x37\x0a\xa5\x03\xdc\x2a', amount=amount, first=quote, lp_fee=0, protocol_fee=0,
                           with_lp=quote, last=quote, tokens=before[0], vault=before[1] - (EFFECTIVE - VAULT),
                           trader=trader)
    before = (tokens_after + amount, effective_after - quote)
    return pump_record(BUY, amount=amount, first=quote, lp_fee=0, protocol_fee=0, with_lp=quote, last=quote,
                       tokens=before[0], vault=before[1] - (EFFECTIVE - VAULT), trader=trader)


class Pool:
    """A pool's history: transactions newest first, as Solana lists them, and their records."""

    def __init__(self):
        self.rows, self.txs, self.read = [], {}, []

    def add(self, signature, slot, *records, failed=False, time=None, logs=True):
        self.rows.append({'signature': signature, 'slot': slot, 'time': TIME - (SLOT - slot) // 2 if time is None
                          else time, 'failed': failed})
        meta = {'err': {'x': 1} if failed else None}
        if logs:
            meta['logMessages'] = log(PUMPSWAP, *records) if records else ['Program x invoke [1]', 'Program x success']
        self.txs[signature] = {'meta': meta}
        return self

    def history(self, address, before, limit):
        assert address == POOL
        names = [row['signature'] for row in self.rows]
        start = 0 if before == 'ours' else names.index(before) + 1
        return self.rows[start:start + limit]

    def transaction(self, signature):
        self.read.append(signature)
        return self.txs.get(signature)


FILL = read_fill(pump_tx(buy()), POOL, SOL, TOKEN)   # our swap: a buy that found the pool at (TOKENS, EFFECTIVE)


def look(pool, wallet=WALLET):
    return measure(pool, signature='ours', slot=SLOT, time=TIME, pool=POOL, fill=FILL, wallet=wallet)


def worse(now, then):
    with localcontext() as context:
        context.prec = 60
        return 1 - price_ratio('PumpSwap', True, now, then)


def busy_pool():
    """A in the same block (by X), B in the window (by Y), C before the window, and a failed one."""
    pool = Pool()
    pool.add('A', SLOT, trade(1000, 500, tokens_after=TOKENS, effective_after=EFFECTIVE, trader=X))
    pool.add('failed', SLOT - 5, trade(9, 9, tokens_after=TOKENS, effective_after=EFFECTIVE), failed=True)
    pool.add('B', SLOT - 10, trade(2000, 1000, tokens_after=TOKENS + 1000, effective_after=EFFECTIVE - 500, trader=Y))
    pool.add('C', SLOT - 30, trade(2000, 1000, tokens_after=TOKENS + 3000, effective_after=EFFECTIVE - 1500))
    pool.add('D', SLOT - 40, trade(5, 5, tokens_after=TOKENS + 5000, effective_after=EFFECTIVE - 2500))
    return pool


def test_the_price_ten_seconds_earlier_and_the_trades_in_between():
    pool = busy_pool()
    found = look(pool)
    assert isinstance(found, Movement)
    assert found.share == worse((TOKENS, EFFECTIVE), (TOKENS + 3000, EFFECTIVE - 1500)) and found.share > 0
    assert found.reference == 'C' and found.seconds == TIME - pool.rows[3]['time']
    assert (found.others, found.same_block) == (2, 1)                       # A and B; the failed one changed nothing
    assert found.pushed == worse((TOKENS, EFFECTIVE), (TOKENS + 1000, EFFECTIVE - 500)) and found.pushers == (X,)
    assert 'D' not in pool.read and 'failed' not in pool.read
    # the two moments that the limit replay uses: 10 seconds earlier (after C), and just before the block (before A)
    assert found.state == (TOKENS + 3000, EFFECTIVE - 1500) and found.block_state == (TOKENS + 1000, EFFECTIVE - 500)


def test_without_trades_in_the_block_the_block_moment_is_the_pool_the_swap_found():
    pool = Pool().add('C', SLOT - 30, trade(5, 5, tokens_after=TOKENS, effective_after=EFFECTIVE))
    pool.add('B', SLOT)                                               # in the block, but not a trade in this pool
    found = look(pool)
    assert found.block_state == FILL.state_before and found.state == FILL.state_before


def test_the_traders_own_trades_are_not_someone_else_pushing():
    assert look(busy_pool(), wallet=X).pushers == ()


def test_no_trade_in_the_window_means_no_movement():
    pool = Pool().add('C', SLOT - 30, trade(5, 5, tokens_after=TOKENS, effective_after=EFFECTIVE))
    found = look(pool)
    assert found.share == 0 and found.reference == 'C' and found.others == 0 and found.pushed == 0


def test_a_trade_that_moved_the_price_in_the_traders_favour_is_not_pushing():
    pool = Pool()
    pool.add('A', SLOT, trade(1000, 500, tokens_after=TOKENS, effective_after=EFFECTIVE, sell_it=True))
    pool.add('C', SLOT - 30, trade(5, 5, tokens_after=TOKENS - 1000, effective_after=EFFECTIVE + 500))
    found = look(pool)
    assert found.share < 0 and found.pushed == 0 and found.pushers == ()


def test_the_latest_trade_must_leave_the_pool_as_the_swap_found_it():
    pool = Pool().add('A', SLOT - 1, trade(5, 5, tokens_after=TOKENS + TOKENS // 100, effective_after=EFFECTIVE))
    assert look(pool) == NoMovement('order')


def test_a_liquidity_change_keeps_the_price_so_it_still_counts():
    pool = Pool().add('A', SLOT - 30, trade(5, 5, tokens_after=2 * TOKENS, effective_after=2 * EFFECTIVE))
    assert isinstance(look(pool), Movement)


@pytest.mark.parametrize('build, reason', [
    (Pool, 'new'),                                                     # nothing before the swap
    (lambda: Pool().add('A', SLOT, logs=False), 'unread'),                       # a log we cannot read
    (lambda: Pool().add('A', SLOT - 1, trade(5, 5, tokens_after=TOKENS, effective_after=EFFECTIVE)), 'new'),
])
def test_when_there_is_no_answer_it_says_why(build, reason):
    found = look(build())
    assert found == NoMovement(reason) and found.message


def test_a_transaction_solana_cannot_show_is_unread():
    pool = Pool().add('A', SLOT - 1)
    pool.txs['A'] = None
    assert look(pool) == NoMovement('unread')


def test_too_many_transactions_without_a_trade_is_too_busy(monkeypatch):
    monkeypatch.setattr(movement, 'READS', 3)
    pool = Pool()
    for n in range(5):
        pool.add(f'n{n}', SLOT - n)
    pool.add('C', SLOT - 30, trade(5, 5, tokens_after=TOKENS, effective_after=EFFECTIVE))
    assert look(pool) == NoMovement('busy')


def test_too_many_in_the_same_block_still_gives_the_movement(monkeypatch):
    monkeypatch.setattr(movement, 'READS', 3)
    pool = Pool().add('A', SLOT, trade(1000, 500, tokens_after=TOKENS, effective_after=EFFECTIVE, trader=X))
    for n in range(6):
        pool.add(f'n{n}', SLOT)
    pool.add('C', SLOT - 30, trade(5, 5, tokens_after=TOKENS + 1000, effective_after=EFFECTIVE - 500))
    found = look(pool)
    assert isinstance(found, Movement) and found.pushed is None and found.same_block == 7
    assert found.block_state is None and found.state  # the replay can only use the earlier moment


def test_a_history_that_does_not_reach_back_far_enough_is_too_busy(monkeypatch):
    monkeypatch.setattr(movement, 'PAGE', 2)
    monkeypatch.setattr(movement, 'PAGES', 2)
    pool = Pool()
    for n in range(6):
        pool.add(f'n{n}', SLOT - n)
    assert look(pool) == NoMovement('busy')


def test_a_history_out_of_order_is_refused():
    pool = Pool().add('A', SLOT + 1, trade(5, 5, tokens_after=TOKENS, effective_after=EFFECTIVE))
    assert look(pool) == NoMovement('order')


def test_the_reasons_are_written_for_people():
    assert all(text.endswith('.') for text in movement.REASONS.values())
    assert D(movement.WINDOW) * D('0.4') == 10  # about 10 seconds of slots


def test_a_look_back_that_runs_out_of_time_says_it_was_not_checked():
    """Not that the pool could not be read: the report's time limit for market movement ran out."""
    class Late:
        def history(self, *_args):
            raise OutOfTime('The time limit ran out.')

    assert look(Late()) == NoMovement('not_checked')
