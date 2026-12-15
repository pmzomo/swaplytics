# Swaplytics

Try it: **https://swaply.sayaricyber.co.ke**

See what your Solana swaps really cost. Paste a wallet address, choose 24 hours, 7 days, 30 days or your own dates, and Swaplytics
shows each swap's trading fees, price impact (the slippage your own swap caused) and app fees, how much the price moved
in the seconds before it, what a tighter price limit would have done to that very swap, and what to do next time. Each number is worked out from the records that the trading
programs wrote at the moment of the swap, so it does not depend on a market price that may be seconds old.

You never connect a wallet or sign anything. Swaplytics only reads public data.

A report can also be opened from a link, such as `https://swaply.sayaricyber.co.ke/#wallet=ADDRESS&days=7`: the page
starts it straight away. For chosen dates, use `#wallet=ADDRESS&first=2026-12-08&last=2026-12-14`. Both days are included,
in UTC, up to 30 days at a time, which is the longest period CoinGecko lists a wallet's trades for.

## Demo video and screenshots

Demo video (under 3 minutes): https://www.youtube.com/watch?v=pzJhQ3YRQCw

The screenshots are from the live app, with two public Solana wallets that are not ours, on fixed dates so anyone
opening the same links sees the same numbers:
[wallet 1, 8 to 13 December 2026](https://swaply.sayaricyber.co.ke/#wallet=5bsrfXg1XbggKqNUbU1KoR6Rqk3K2YvqP8XY9UPA76gf&first=2026-12-08&last=2026-12-13)
and [wallet 2, 13 December 2026](https://swaply.sayaricyber.co.ke/#wallet=4oAiN4j1hdwemJyeQAj8izT1fGx3q8LcinnGoxV97QZC&first=2026-12-13&last=2026-12-13).

**Wallet 1: the hidden cost, split into trading fees, price impact and app fees.** Most of it is price impact: some
trades were too big for their pools.

![Wallet 1: $135.86 of hidden costs on $3,551.16 swapped, mostly price impact](docs/screenshots/wallet1-total.png)

**What to do next, and the price limits replayed:** each suggestion links to the swap behind it.

![Suggestions for wallet 1, and a table of what 0.5%, 1%, 2% and 3% price limits would have done](docs/screenshots/wallet1-next.png)

**One swap, worked out:** the exact cost from the pool's own record, the price before the swap, and what tighter
limits would have done.

![The 23.8 SOL swap: $68.86 of cost, the price before it, and its price limit replayed](docs/screenshots/wallet1-swap.png)

**Wallet 2: a different problem.** Almost half of its hidden cost never reached the pools, most likely a trading app's
fee.

![Wallet 2: $43.12 of hidden costs, 47% of it app and other fees](docs/screenshots/wallet2-total.png)

## What a report shows

- **Trading fees:** every fee the pool's program took.
- **Price impact:** the slippage the swap's own size caused.
- **App and other fees:** anything that did not reach a pool or did not reach the wallet, such as a trading app's fee.
- **Market movement**, shown on its own because it is not a fee: how much worse (or better) the price was just before
  the swap than about 10 seconds earlier, because of other people's trades. Trades in the same block that pushed the
  price against the swap are named, with who made them.
- **The price limit (slippage setting)**, when the wallet called the pool directly: how much worse the swap could have
  gone and still gone through.
- **A replay of tighter limits** on the swap itself: had the limit been 0.5%, 1%, 2% or 3%, would it have gone through,
  or been refused (a missed trade, never "money saved")? It replays the trade on the pool's own records at the moment
  the trader's app most likely showed the price. When the trader's own limit is exactly a round setting from one
  moment's price, that is the moment the trading app used. Otherwise two moments are shown, and a setting where they disagree
  "depends". When only one moment can be replayed and nothing shows the trading app used it, the result is "not known". Swaps
  routed by Jupiter are replayed exactly: Jupiter's instruction holds its own quote and the trader's limit, and its
  records show what the route delivered, so a tighter limit only changes Jupiter's final check. That works for any
  route, so swaps whose cost cannot be measured (split routes, or pools we cannot read yet) are replayed too: the newest
  40, read for at most 45 seconds after the rest of the report. Other routers and Orca
  pools are marked as not replayed, with the reason.
- **Where did I get better execution?** The trader's swaps of the same tokens, in the same direction and of a
  similar dollar size, compared by the pool or route that gave the price: the number of swaps, the dates, and the median
  fees, price impact and other costs (exact), with market movement apart. Only pools or routes with at least 3 such
  swaps are compared, and only when there are two of them. CoinGecko's liquidity for each pool is shown with the time
  CoinGecko gave it: today's figure, never proof of how deep the pool was at the time.
- **What to do next:** the three suggestions worth most, such as trading less at once in a small pool (with the amount
  that would have moved it by 1%), using a deeper pool that CoinGecko lists for the same tokens, or setting a tighter
  price limit. Each comes from one rule, written down in advance.
- **Also paid**, shown on their own: network fees, tips, deposits for accounts the wallet does not own, and SOL sent to
  other accounts in the same transaction.
- Every swap that could not be measured, with the reason. Those are never in the totals.
- A spreadsheet (CSV) of every swap, safe to open: no cell can run as a formula.

## How it works, in short

1. CoinGecko finds the wallet's swaps, and the pools and trading services they used.
2. We read each transaction from Solana. The wallet's balance changes give what it paid and received.
3. For PumpSwap, Orca and pump.fun's launch curve, we read the trading program's own record of the trade. It gives the pool's exact price
   just before the swap, the fees, and what the pool paid out. We only use a record if the log shows that the right
   program wrote it, and it matches the pool's balances, the amounts and CoinGecko's listing.
4. At the price before the swap, with no costs, the wallet's payment was worth a certain amount. The difference from what
   it received is the cost, split exactly into fees, price impact and other costs.
5. Dollar values only come through SOL or dollar stablecoins on the route, using CoinGecko's price history.
6. CoinGecko's last price before the swap is a check: if it is more than 2% away, the swap is marked "price moving fast".
7. For the largest swaps, Solana's list of the pool's earlier transactions gives the price about 10 seconds before the
   swap and every trade in the same block. The latest earlier trade must leave the pool exactly as the swap found it,
   or there is no answer.
8. CoinGecko's pool lists show how much money is in each pool for the token today, so a deeper one can be suggested.

Every number in a report is labelled in its working: Exact, CoinGecko, or Assumption.

We first measured costs against CoinGecko's last price, but for new tokens it was too far from the exact price: a
middle difference of 1.01% on PumpSwap, against our limit of 0.10%. The full explanation, with every test result, is
in [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md). The website has a shorter version at `/how`.

## How Coingecko API is used

Without CoinGecko, Swaplytics would have to index every DEX on Solana to find a wallet's swaps. CoinGecko's onchain
data finds them in one call, with the pools and trading services each one used.

| What we need | Endpoint | How we use it |
|---|---|---|
| The wallet's swaps | `/onchain/networks/solana/wallets/{address}/trades` | Every trade in the period, with its pool, trading service and amounts. Read page by page, and stopped early for wallets with more than 200 transactions |
| A check on the exact price | `/onchain/networks/solana/pools/{pool}/ohlcv/second` | CoinGecko's last one second candle before each swap, in the token paid. If it is more than 2% from the pool's exact price, the swap is marked "price moving fast" |
| Dollar values | `/coins/{id}/market_chart/range` | Hourly prices of SOL and dollar stablecoins, using the one nearest the swap and never one more than 90 minutes away |
| Token names | `/onchain/networks/solana/tokens/multi/{addresses}` | Symbols and names for the report, 50 at a time. Display only |
| The pools used | `/onchain/networks/solana/pools/multi/{addresses}` | How much money is in each pool today, 30 at a time |
| Deeper pools | `/onchain/networks/solana/tokens/{address}/pools` | Every pool for a token whose swaps moved the price, to find one for the same two tokens with at least 3 times the money |

We also tested CoinGecko's data against Solana. Its amounts matched the trading programs' records in 610 of 610 records
in the final test. Its last price was close for major tokens but not for new ones, and on Orca its usual gap matched
each pool's fee. Pages credit "Powered by CoinGecko API" next to the data.

## How Solana is used

- **Transactions:** every swap is read from Solana mainnet as a finalized transaction. The wallet's balance changes give
  what it really paid and received, including any fees that CoinGecko's amounts leave out.
- **Trading programs' records:** PumpSwap (`pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA`), pump.fun's launch curve
  (`6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P`) and Orca Whirlpools (`whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc`)
  write a record of every trade in the transaction's log. We follow the
  log to prove which program wrote each record, then check it against the pool's balances and the amounts.
- **Market movement:** `getSignaturesForAddress` lists the transactions that used a pool before a swap, in the order
  they ran. Their trade records give the pool's price about 10 seconds (25 slots) earlier, and every trade in the same
  block. The latest earlier trade must leave the pool exactly as the swap found it.
- **Price limits:** PumpSwap's records hold the trader's limit. For pump.fun's curve, it is in the instruction the
  wallet called. Limits are shown when the wallet called the pool's program directly, or called Jupiter, whose instruction
  holds the limit for the whole route (see docs/idl/jupiter.json for the layouts, from Jupiter's IDL on Solana). Other
  routers check a limit we cannot read yet.
- **Token settings:** Token-2022 mints are read to see whether a token can charge a transfer fee.
- **Network check:** every server must report Solana mainnet's genesis hash before it is used.
- Requests go through [chainkit](https://github.com/pmzomo/chainkit), an open source Solana library that Peter Nzomo
  also wrote, to two free public servers.

## Run it

You need Python 3.11 or newer, and a CoinGecko API key on the Analyst plan or above.

```sh
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"    # on macOS or Linux: .venv/bin/python
cp .env.example .env                               # then put your key in .env
.venv/Scripts/swapcost                             # open http://127.0.0.1:8030
```

The settings are explained in [.env.example](.env.example). Keep `.env` private: Git ignores it.

## Tests

```sh
.venv/Scripts/python -m pytest                # all tests, including the page's number formatting if Node is installed
node --test tests/js/format.test.mjs          # the page's number formatting on its own
.venv/Scripts/python -m ruff check .
```

Two tools check the method against real data. Both need the API key:

```sh
.venv/Scripts/python tools/data_check.py --quick   # can CoinGecko's data support the report?
.venv/Scripts/python tools/final_test.py collect   # the final test: collect a new sample, then
.venv/Scripts/python tools/final_test.py check 1   # check the first half (and later: check 2)
.venv/Scripts/python tools/final_test.py speed     # time full 30 day reports
```

The final test's rules are written at the top of `tools/final_test.py`. They were committed before any of its data was
collected. Results on 769 transactions in two halves, the second kept sealed until the code was final: all 318 price
checks were exactly equal, 610 of 610 records agreed with CoinGecko, and all 330 measured costs added up.

Market movement was then checked on 80 swaps from that sample: 59 were measured, and the order check never failed. In
17 of the 59 the price moved 2% or more against the trader in the seconds before the swap, and in 7, trades in the same
block pushed it against them. Details are in [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md#15-market-movement-price-limits-and-what-to-do-next).

The limit replay was checked on 150 swaps from the same sample that called PumpSwap directly: 131 could be replayed. For
25 of them, the trader's own limit was exactly a round setting from one moment's price (24 from just before the block),
which shows the price their trading app used. With a 1% limit, 94 would have gone through, 8 would have been refused, 23
depend on how old the trading app's price was, and 6 are not known (only one moment could be replayed). See [section 16](docs/HOW_IT_WORKS.md#16-what-a-tighter-limit-would-have-done).

## Limits

- Only PumpSwap, Orca and pump.fun's launch curve can be measured for now, and pump.fun curves priced in a token other
  than SOL are not read yet. Swaps through other services are listed as not measured.
- The cost starts from the pool's price just before the swap. Market movement shows what happened before that, but it
  assumes the trader saw the price about 10 seconds earlier, and is checked for the 10 largest swaps, for up to a
  minute. It never says why someone traded just before a swap.
- The limit replay needs the trader's own instruction, so it covers swaps that called PumpSwap or pump.fun directly,
  and swaps routed by Jupiter. Other routers check a limit we cannot read yet, and Orca prices move in steps that its
  records do not show. A Jupiter replay is the route the trader took: with another limit, Jupiter might have picked
  another route. Exact-out Jupiter swaps (a fixed amount to receive) are not replayed yet.
- Failed transactions are not included, because CoinGecko only lists swaps that went through.
- A report covers up to 200 swap transactions, and swaps from the last 10 minutes are not included yet.
- Swaps older than a day are slow to read on free servers: PublicNode only keeps about a day of transactions, and
  Solana's own public server gives about one old transaction a second. In our speed test, 30 day reports for 5
  wallets took 5 to 88 seconds. A Solana server with an API key, added in `SOLANA_RPC_URLS`, makes them faster.

## Privacy and security

- The API key stays on the server. The pages never see it.
- The app stores nothing about visitors. A finished report stays in memory for 10 minutes, then it is deleted. Copies
  of public data from Solana and CoinGecko are kept for between 2 minutes and a year, so later reports are faster.
- Like any web server, ours logs each request (the IP address, the time and the page) and keeps those logs for 14 days. A wallet address is never part of a logged address: it is sent in the
  body of the report request, which is not logged, and a report link keeps it after the "#", which browsers do not send
  when they open a page.
- Each visitor can start a few reports a minute, and only a few run at once. A report stops when its page is closed.
- Pages only run their own scripts, and everything from CoinGecko or Solana is shown as text, never as HTML.

## APIs and libraries used

- [CoinGecko API](https://www.coingecko.com/en/api): wallet trades, pools, token names and prices.
- [chainkit](https://github.com/pmzomo/chainkit) (`solana-chainkit` on PyPI): our own open source Solana library,
  developed and published separately before the hackathon (0.1.0 on 25 November 2026). Used here for
  talking to Solana's servers.
- [solders](https://github.com/kevinheavey/solders), [FastAPI](https://fastapi.tiangolo.com),
  [Requests](https://requests.readthedocs.io) and [Uvicorn](https://www.uvicorn.org).

Not connected to or endorsed by CoinGecko, pump.fun, PumpSwap or Orca. This is not financial or tax advice.

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
