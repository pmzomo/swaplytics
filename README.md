# Swaplytics

Try it: **https://swaply.sayaricyber.co.ke**

See what your Solana swaps really cost. Paste a wallet address, choose 24 hours, 7 days or 30 days, and Swaplytics
shows the trading fees, price impact and other costs of each swap. Each one is worked out from the record that the
trading program wrote at the moment of the swap, so it does not depend on a market price that may be seconds old.

You never connect a wallet or sign anything. Swaplytics only reads public data.

## What a report shows

- **Trading fees:** every fee the pool's program took.
- **Price impact:** how much the swap's own size moved the price against it.
- **Other costs:** anything that did not reach a pool or did not reach the wallet, such as a trading app's fee.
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

## Limits

- Only PumpSwap, Orca and pump.fun's launch curve can be measured for now, and pump.fun curves priced in a token other
  than SOL are not read yet. Swaps through other services are listed as not measured.
- The cost starts from the pool's price just before the swap, so a trade just before it is not counted.
- Failed transactions are not included, because CoinGecko only lists swaps that went through.
- A report covers up to 200 swap transactions, and swaps from the last 10 minutes are not included yet.
- Swaps older than a day are slow to read on free servers: PublicNode only keeps about a day of transactions, and
  Solana's own public server gives about one old transaction a second. In our speed test, 30 day reports for 5
  wallets took 5 to 88 seconds. A Solana server with an API key, added in `SOLANA_RPC_URLS`, makes them faster.

## Privacy and security

- The API key stays on the server. The pages never see it.
- Nothing about visitors is stored. A finished report stays in memory for 10 minutes, then it is deleted. Copies of
  public data from Solana and CoinGecko are kept for between 2 minutes and a year, so later reports are faster.
- Each visitor can start a few reports a minute, and only a few run at once. A report stops when its page is closed.
- Pages only run their own scripts, and everything from CoinGecko or Solana is shown as text, never as HTML.

## Built with

- [CoinGecko API](https://www.coingecko.com/en/api): wallet trades, pools, token names and prices.
- [chainkit](https://github.com/pmzomo/chainkit) (`solana-chainkit` on PyPI), an open source Solana library that Peter
  Nzomo also wrote, for talking to Solana's servers.
- [solders](https://github.com/kevinheavey/solders), [FastAPI](https://fastapi.tiangolo.com),
  [Requests](https://requests.readthedocs.io) and [Uvicorn](https://www.uvicorn.org).

Not connected to or endorsed by CoinGecko, pump.fun, PumpSwap or Orca. This is not financial or tax advice.

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
