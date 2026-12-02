"""The final test of the cost numbers. These rules were committed on 2 December 2026, before any of this data existed.

    python tools/final_test.py collect     collect a new sample into var/final/ (it prints nothing about half 2)
    python tools/final_test.py check 1     check half 1
    python tools/final_test.py check 2     check half 2, only once the rules are final
    python tools/final_test.py speed       time full 30 day reports for wallets from half 1
    python tools/final_test.py previous 1  find the earlier trades for pools the code can measure now but could not
                                           when the sample was collected, such as pump.fun's curves (prints counts only)

SAMPLE
- Pools: CoinGecko's Solana pools on pages 2, 4, 5, 7, 8 and 9 (the first 5 of each), and Orca's pools on CoinGecko,
  page 1 numbers 13 to 20 and page 2 numbers 1 to 12. Development used pages 1, 3, 6 and 10, and Orca's first 12.
- From each pool's latest trades, 6 spread evenly. Their wallets, apart from any used during development.
- For each wallet, its trades in the last 30 days (one page, up to 300) and up to 4 transactions spread evenly.
- Stop at 800 transactions. A transaction goes in half 1 if the first byte of the SHA-256 of its id is even, else 2.
- Every transaction is kept, whatever its result.

CHECKS
1. Price before = price after the previous trade. For each pool in a measured swap, find the latest earlier transaction
   that traded in that pool, read the pool's numbers after it, and compare them with the numbers before our swap.
   This uses a different transaction, and no CoinGecko data.
   Pass: at least 100 comparisons, a middle difference of at most 0.10%, and at least 95% within 0.10%.
2. CoinGecko and the pool's record list the same amounts. Pass: at most 1% of the records read differ.
3. The parts of every measured cost add up to its total. Pass: all of them.
4. Coverage: the share of transactions measured, and why the rest were not. Reported, not passed or failed.
5. Speed: full 30 day reports for the first 5 wallets in half 1 with at most 200 transactions. Pass: each under 120 s.
"""
import gzip
import hashlib
import json
import statistics
import sys
import time
from collections import Counter
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

PROJECT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT / 'src'))

from swapcost.cache import Cache  # noqa: E402
from swapcost.chain import SERVERS, Chain, ChainError  # noqa: E402
from swapcost.cost import NoPrice  # noqa: E402
from swapcost.exact import read_fill, state_after  # noqa: E402
from swapcost.gecko import SOLANA, Gecko, GeckoError, parse_leg  # noqa: E402
from swapcost.report import Measured, ReportError, build, measure  # noqa: E402
from swapcost.swaps import Swap, read_swap  # noqa: E402

FOLDER = PROJECT / 'var' / 'final'
PAGES, ORCA = (2, 4, 5, 7, 8, 9), ((1, 12, 20), (2, 0, 12))
PER_POOL, PER_WALLET, TOTAL, DAY = 6, 4, 800, 86_400
LOOK_BACK, READ_BACK = 40, 8   # transactions listed, and read, when looking for the previous trade
LIMIT = Decimal('0.001')       # 0.10%


def load_key() -> str:
    for line in (PROJECT / '.env').read_text(encoding='utf-8').splitlines():
        if line.startswith('COINGECKO_API_KEY=') and line.split('=', 1)[1].strip():
            return line.split('=', 1)[1].strip()
    raise SystemExit('No key is saved in .env.')


def half(signature: str) -> int:
    return 1 if hashlib.sha256(signature.encode()).digest()[0] % 2 == 0 else 2


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def pools(gecko: Gecko) -> list[str]:
    found = []
    for page in PAGES:
        rows = gecko._get(f'{SOLANA}/pools', {'page': page}).get('data') or []
        found += [row['attributes']['address'] for row in rows[:5]]
    for page, first, last in ORCA:
        rows = gecko._get(f'{SOLANA}/dexes/orca/pools', {'page': page}).get('data') or []
        found += [row['attributes']['address'] for row in rows[first:last]]
    return list(dict.fromkeys(found))


def previous_state(chain: Chain, pool: str, signature: str) -> tuple[str, list[int]] | None:
    """The pool's numbers after the latest earlier transaction that traded in it. None if it cannot be found.

    If an earlier transaction cannot be read, we cannot tell whether it traded in the pool, so there is no comparison.
    Skipping it could compare our swap with an older trade, which is the wrong state.
    """
    try:
        _, rows = chain._call(lambda r: r.signatures_for_address(pool, limit=LOOK_BACK, before=signature,
                                                                 commitment='finalized'))
    except ChainError:
        return None
    read = 0
    for row in rows or []:
        if row.get('err') is not None:
            continue
        if read >= READ_BACK:
            break
        read += 1
        try:
            tx = chain.transaction(row['signature'])
            state = state_after(tx, pool) if tx else None
        except (ChainError, NoPrice):  # NoPrice: Solana cut its log short
            return None
        if tx is None:
            return None
        if state is not None:
            return row['signature'], list(state)
    return None


def fill_in(chain: Chain, item: dict[str, Any], wallet: str, signature: str, rows: list[dict[str, Any]]) -> None:
    try:
        tx = chain.transaction(signature)
    except ChainError:
        tx = None
    item['data'] = tx
    if not tx:
        return
    got = read_swap(tx, wallet)
    mints = got.mints_2022 if isinstance(got, Swap) else ()
    try:
        item['fees'] = chain.may_charge_fee(mints) if mints else {}
    except ChainError:
        item['fees'] = {}
    try:
        legs = [parse_leg({'attributes': a}) for a in rows]
    except ValueError:
        legs = []
    result = measure(tx, wallet, legs, item['fees']) if legs else None
    if isinstance(result, Measured):
        item['previous'] = {leg.pool: previous_state(chain, leg.pool, signature) for leg in result.legs}


def collect() -> None:
    key = load_key()
    cache = Cache()
    gecko, chain = Gecko(key, cache), Chain(SERVERS, cache)
    used = json.loads((PROJECT / 'var' / 'development.json').read_text(encoding='utf-8')) \
        if (PROJECT / 'var' / 'development.json').exists() else {'wallets': [], 'transactions': []}
    used_wallets, used_txs = set(used['wallets']), set(used['transactions'])
    now = int(time.time())
    wallets: list[str] = []
    for pool in pools(gecko):
        try:
            rows = gecko._get(f'{SOLANA}/pools/{pool}/trades', {}).get('data') or []
        except GeckoError:
            print('skipped a pool: CoinGecko did not answer', flush=True)
            continue
        for row in rows[::max(len(rows) // PER_POOL, 1)][:PER_POOL]:
            wallet = row['attributes']['tx_from_address']
            if digest(wallet) not in used_wallets and wallet not in wallets:
                wallets.append(wallet)
    print('wallets to try:', len(wallets), flush=True)
    halves: dict[int, list[dict[str, Any]]] = {1: [], 2: []}
    taken = 0
    for wallet in wallets:
        if taken >= TOTAL:
            break
        try:
            body = gecko._get(f'{SOLANA}/wallets/{wallet}/trades', {
                'per_page': 300, 'include_anomalous': 'true', 'from': now - 30 * DAY, 'to': now - 3600})
        except GeckoError:  # before any of its transactions were chosen, so nothing is dropped
            print('skipped a wallet: CoinGecko did not answer', flush=True)
            continue
        by_tx: dict[str, list[dict[str, Any]]] = {}
        for row in body.get('data') or []:
            by_tx.setdefault(row['attributes'].get('tx_hash'), []).append(row['attributes'])
        chosen = [tx for tx in by_tx if tx and digest(tx) not in used_txs]
        for signature in chosen[::max(len(chosen) // PER_WALLET, 1)][:PER_WALLET]:
            if taken >= TOTAL:
                break
            taken += 1
            item: dict[str, Any] = {'wallet': wallet, 'tx': signature, 'legs': by_tx[signature]}
            try:
                fill_in(chain, item, wallet, signature, by_tx[signature])
            except Exception as exc:  # keep the transaction, whatever happened, and say so
                item['error'] = type(exc).__name__
                print('error on one transaction:', type(exc).__name__, flush=True)
            halves[half(signature)].append(item)
            if taken % 50 == 0:
                print('collected', taken, flush=True)
    FOLDER.mkdir(parents=True, exist_ok=True)
    for number, items in halves.items():
        with gzip.open(FOLDER / f'half-{number}.json.gz', 'wt', encoding='utf-8') as file:
            json.dump({'collected': now, 'items': items}, file)
    print('saved', taken, 'transactions in two halves. Half 2 is sealed until the rules are final.')


def fill_previous(number: int) -> None:
    """Check 1 needs the trade before each measured swap's pools. The sample was collected before pump.fun's curves
    could be read, so their earlier trades were never looked up. This looks them up in the same way. It prints only
    how many it looked for and found, never a result, so a sealed half stays sealed."""
    path = FOLDER / f'half-{number}.json.gz'
    with gzip.open(path, 'rt', encoding='utf-8') as file:
        saved = json.load(file)
    chain = Chain(SERVERS, Cache())
    asked = found = 0
    for item in saved['items']:
        tx = item.get('data')
        if not tx:
            continue
        try:
            legs = [parse_leg({'attributes': a}) for a in item['legs']]
        except ValueError:
            continue
        result = measure(tx, item['wallet'], legs, item.get('fees', {})) if legs else None
        if not isinstance(result, Measured):
            continue
        previous = item.setdefault('previous', {})
        for leg in result.legs:
            if leg.pool not in previous:  # pools looked up before keep their answer, even if none was found
                asked += 1
                previous[leg.pool] = previous_state(chain, leg.pool, item['tx'])
                found += previous[leg.pool] is not None
    with gzip.open(path, 'wt', encoding='utf-8') as file:
        json.dump(saved, file)
    print(f'half {number}: looked for {asked} earlier trades and found {found}.')


def check(number: int) -> dict[str, Any]:
    with gzip.open(FOLDER / f'half-{number}.json.gz', 'rt', encoding='utf-8') as file:
        items = json.load(file)['items']
    outcome: Counter[str] = Counter()
    differences, not_found, records_read, differ, parts_ok, parts_total = [], 0, 0, 0, 0, 0
    sizes, pool_names, days = [], Counter(), set()
    for item in items:
        tx = item.get('data')
        if not tx:
            outcome['not_found'] += 1
            continue
        try:
            legs = [parse_leg({'attributes': a}) for a in item['legs']]
        except ValueError:
            outcome['unreadable'] += 1
            continue
        for leg in legs:  # check 2 looks at every record that can be read, before anything is refused
            try:
                fill = read_fill(tx, leg.pool, leg.paid, leg.received)
            except Exception:
                continue
            records_read += 1
            differ += fill.listed != (leg.paid_amount, leg.received_amount)
        result = measure(tx, item['wallet'], legs, item.get('fees', {}))
        if not isinstance(result, Measured):
            outcome[result.reason] += 1
            continue
        outcome['measured'] += 1
        parts = result.parts
        parts_total += 1
        with localcontext() as context:
            context.prec = 60
            parts_ok += abs(parts.expected - result.swap.received - parts.total) <= parts.expected * Decimal('1e-40')
        sizes.append(float(result.swap.paid))
        days.add(result.swap.time // DAY)
        for leg, fill in zip(result.legs, result.fills, strict=True):
            pool_names[leg.dex] += 1
            found = (item.get('previous') or {}).get(leg.pool)
            if not found:
                not_found += 1
                continue
            before, after = fill.state_before, tuple(found[1])
            if before == after:
                differences.append(Decimal(0))
            elif len(before) == 2:
                differences.append(abs(Decimal(before[0]) * after[1] / (Decimal(after[0]) * before[1]) - 1))
            else:
                differences.append(abs((Decimal(before[0]) / after[0]) ** 2 - 1))
    exact = sum(d == 0 for d in differences)
    within = sum(d <= LIMIT for d in differences)
    ordered = sorted(differences)
    middle = statistics.median(ordered) if ordered else None
    results = {
        'half': number, 'transactions': len(items), 'outcome': dict(outcome.most_common()),
        'check 1': {'comparisons': len(differences), 'exactly equal': exact, 'within 0.10%': within,
                    'middle difference %': None if middle is None else float(middle * 100),
                    '95th percentile %': None if not ordered else float(ordered[int(.95 * (len(ordered) - 1))] * 100),
                    'largest %': None if not ordered else float(ordered[-1] * 100),
                    'no earlier trade found': not_found,
                    'pass': len(differences) >= 100 and middle is not None and middle <= LIMIT
                    and within >= .95 * len(differences)},
        'check 2': {'records read': records_read, 'differ': differ,
                    'pass': records_read > 0 and differ <= .01 * records_read},
        'check 3': {'measured': parts_total, 'add up': parts_ok, 'pass': parts_ok == parts_total},
        'check 4': {'measured': outcome['measured'],
                    'share measured %': round(100 * outcome['measured'] / len(items), 1),
                    'services used by measured swaps': dict(pool_names), 'different days': len(days),
                    'size paid, middle': statistics.median(sizes) if sizes else None},
    }
    return results


def speed() -> dict[str, Any]:
    with gzip.open(FOLDER / 'half-1.json.gz', 'rt', encoding='utf-8') as file:
        wallets = list(dict.fromkeys(item['wallet'] for item in json.load(file)['items']))
    key = load_key()
    times = []
    for wallet in wallets:
        if len(times) == 5:
            break
        cache = Cache()  # nothing saved from before, to be fair
        started = time.time()
        try:
            result = build(Gecko(key, cache), Chain(SERVERS, cache), wallet, 30)
        except (ReportError, GeckoError):
            continue
        times.append({'seconds': round(time.time() - started, 1), 'transactions': result['summary']['transactions'],
                      'measured': result['summary']['measured']})
        print(times[-1], flush=True)
    return {'reports': times, 'pass': len(times) == 5 and all(t['seconds'] < 120 for t in times)}


def main() -> None:
    command = sys.argv[1:2]
    if command == ['collect']:
        collect()
    elif command == ['check'] and sys.argv[2:3] in (['1'], ['2']):
        number = int(sys.argv[2])
        results = check(number)
        FOLDER.mkdir(parents=True, exist_ok=True)
        (FOLDER / f'results-half-{number}.json').write_text(json.dumps(results, indent=1), encoding='utf-8')
        print(json.dumps(results, indent=1))
    elif command == ['previous'] and sys.argv[2:3] in (['1'], ['2']):
        fill_previous(int(sys.argv[2]))
    elif command == ['speed']:
        results = speed()
        (FOLDER / 'results-speed.json').write_text(json.dumps(results, indent=1), encoding='utf-8')
        print(json.dumps(results, indent=1))
    else:
        raise SystemExit(__doc__)


if __name__ == '__main__':
    main()
