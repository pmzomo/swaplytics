# How Swaplytics works, and how we tested it

This is the full explanation. The website has a shorter version at `/how`, and the README has a summary.

**Contents**

1. [What we measure](#1-what-we-measure)
2. [Why we use the pool's own record](#2-why-we-use-the-pools-own-record)
3. [Reading PumpSwap records](#3-reading-pumpswap-records)
4. [Reading Orca records](#4-reading-orca-records)
5. [Reading pump.fun records](#5-reading-pumpfun-records)
6. [Trusting a record](#6-trusting-a-record)
7. [Splitting the cost](#7-splitting-the-cost)
8. [When we do not give a number](#8-when-we-do-not-give-a-number)
9. [Dollar values](#9-dollar-values)
10. [What CoinGecko does](#10-what-coingecko-does)
11. [Speed](#11-speed)
12. [Limits](#12-limits)
13. [Test results](#13-test-results)
14. [Mistakes we found and fixed](#14-mistakes-we-found-and-fixed)
15. [Market movement, price limits and what to do next](#15-market-movement-price-limits-and-what-to-do-next)

## 1. What we measure

For one swap, the wallet paid an amount of one token and received an amount of another. Both come from the wallet's
balance changes over the whole transaction, read from Solana. If SOL is part of the swap, network fees, tips, deposits
and SOL sent to other accounts are taken out first and shown on their own. SOL and wrapped SOL count as the same asset.

The price just before the swap comes from the trading program's own record of the trade. At that price, with no costs,
the payment was worth an amount of the token received:

```
expected = amount paid x price just before the swap (tokens received for one token paid)
cost     = expected - amount received
cost %   = cost / expected x 100
```

The cost is split into three parts, which add up to it exactly:

- **Trading fees:** every fee the pool's program took. On PumpSwap: the fee for the people who provide the pool's money,
  the protocol fee, and the token creator's fee if there is one. On Orca: the pool's fee and the protocol fee. On
  pump.fun's launch curve: the protocol fee and the creator fee.
- **Price impact:** the gap between the pool's price just before the swap and the average price the swap got, before
  fees. A bigger swap moves the price further.
- **Other costs:** anything that did not reach a pool, or did not reach the wallet, such as a trading app's fee taken
  from the swap.

## 2. Why we use the pool's own record

Our first plan was to measure costs against CoinGecko's last price before each swap, from candles that finished at least
one second before it. Before using it, we tested it. For every trade in the test, we compared CoinGecko's last price
with the exact price just before the trade, from the trading program's own record. The limit we set in advance was a
middle difference of 0.10%. These trades helped us make the rules, so they are not the final test sample.

| Pools | Trades | Middle difference | 9 in 10 within | Within 0.10% |
|---|---:|---:|---:|---:|
| PumpSwap, 24 pools, mostly newer tokens | 83 | **1.01%, fails** | 39.8% | 1 |
| Orca, the first 12 pools listed by CoinGecko | 95 | **0.036%, passes** | 0.20% | 75 |
| SOL and USDC on Orca | 32 | **0.030%, passes** | 0.04% | 31 |

- For PumpSwap, CoinGecko's error was almost as big as the cost. With exact prices, the middle cost was 1.19%, and
  every cost was between 0.8% and 8.9%. With CoinGecko's prices, the same trades seemed to cost from -5.9% to 97.9%.
- Five sales came just after a crash. CoinGecko's price was 8 to 47 times the trade's price, and in four of them it was
  about a second old. A crash must never look like a hidden cost.
- A trade's own price can never be used to measure its cost: in all 100 trades we checked, the value paid and the value
  received matched exactly, because the price was worked out from those amounts.

We chose to use exact prices from the trading programs' records, for the two services we can read: PumpSwap and Orca.
CoinGecko finds the trades and pools, gives dollar values and token names, and its last price becomes a check. The
other choice was to use CoinGecko's prices only for major tokens that passed, which would have skipped most PumpSwap
trades.

## 3. Reading PumpSwap records

PumpSwap (program `pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA`) writes a `BuyEvent` or `SellEvent` for every trade.
The layout is published in [pump-fun/pump-public-docs](https://github.com/pump-fun/pump-public-docs), in
`idl/pump_amm.json`. We read the fields from the start, because new fields are added at the end. Real records are
already 8 bytes longer than the published layout.

The record holds the pool's two balances just before the trade: the token (`pool_base_token_reserves`) and the quote
token, usually SOL (`pool_quote_token_reserves`). PumpSwap also prices on an extra amount of the quote token,
`virtual_quote_reserves`, a signed 16 byte number that can be negative since 30 September 2026. The price uses the
"effective" quote balance:

```
effective quote = pool_quote_token_reserves + virtual_quote_reserves
price of 1 token, in the quote token = effective quote / pool_base_token_reserves      (in whole tokens)
```

For a buy, the price is turned over: tokens received for one quote token paid. A record always shows the amounts that
its own trade was priced on.

Without `virtual_quote_reserves`, a simple constant product check gave sells a fee of -6.7%. With it, all 37 sells in
our first sample were exact.

Each record also lists the amounts and fees:

| | Paid into the pool | Swapped | Pool paid out, before fees | Sent to the trader |
|---|---|---|---|---|
| Buy | total quote paid, with every fee | quote that reached the curve | tokens out | tokens out |
| Sell | tokens in | tokens in | quote out | quote out, after every fee |

In a `BuyEvent`, two of the amount fields swap places depending on which buy instruction was used. We find the amount
that reached the curve as `quote_amount_in_with_lp_fee - lp_fee`, which must equal one of them, and the total paid is
the other.

## 4. Reading Orca records

Orca's Whirlpool program (`whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc`) writes a `Traded` record for every trade. Its
layout is in [orca-so/whirlpools](https://github.com/orca-so/whirlpools), in `programs/whirlpool/src/events.rs`. It
holds the pool, the direction, the square root of the price before and after the trade (as 64.64 fixed point numbers),
the amounts in and out, any transfer fees, the pool's fee and the protocol fee.

```
price of token A in token B = (square root / 2^64)^2 x 10^(decimals of A - decimals of B)
```

For a trade from B to A, the price is turned over. The two fees are both taken from what was paid in, so the amount
swapped is the amount in minus both fees. Token A is always the token whose address comes first by its bytes, and the
direction must match that order.

## 5. Reading pump.fun records

New tokens start on pump.fun's launch curve (program `6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P`), before they move
to PumpSwap. For every trade, it writes a `TradeEvent` record. The layout is in
[pump-fun/pump-public-docs](https://github.com/pump-fun/pump-public-docs), in `idl/pump.json`. We read it from the
start, as with PumpSwap: newer records add fields at the end, and some older ones in our sample were 8 bytes shorter.

The curve prices on virtual reserves of SOL and of the token, and the record shows them just after the trade. The
trade's own amounts give them just before:

```
buy:   virtual SOL before = virtual SOL after - SOL amount    virtual tokens before = virtual tokens after + tokens
sell:  virtual SOL before = virtual SOL after + SOL amount    virtual tokens before = virtual tokens after - tokens
price of 1 token, in SOL = virtual SOL / virtual tokens
```

A buyer pays two fees on top of the SOL amount, and a seller has both taken from the SOL amount: the protocol fee
(0.95% in our sample) and the creator fee (0.30%). The record also lists a buyback fee and holder rewards, but they are
parts of those two fees, not extra. With that rule, trades made directly on pump.fun matched what the wallet paid or
received to the lamport, and trades through apps showed the app's fee of about 1% on top. The pool address that
CoinGecko gives is the curve itself, which pump.fun derives from the token's address, so a record and its pool always
belong together.

Each record must also pass these checks:

- The curve's token account must hold exactly 206,900,000 more tokens than the record's "real" token reserves: the
  part every curve keeps back for its move to PumpSwap. This held in all 28 records in our first look.
- Virtual SOL x virtual tokens must be the same before and after the trade, apart from rounding of up to 2 units.
- Each fee must equal its rate x the SOL amount, rounded up, to within 1 lamport.
- Curves priced in a token other than SOL are not read yet (7 of those 28 records). Nor are records with a cashback, a
  fee on the quote token, or the tax on trades in a token's first block. These were all zero in our sample.

On the first half of the final test, the pump.fun reader measured 14 more swaps. All 12 of them that had an earlier
trade on the same curve matched that trade's numbers exactly. On the second half, which stayed sealed until the reader
was finished, it measured 21, and all 17 with an earlier trade matched exactly.

## 6. Trusting a record

Any program can write a line of data into a transaction's log, so a record could be fake. We only use one when every
check passes:

1. **The right program wrote it.** Programs can only write lines that start with "Program log:" or "Program data:".
   They cannot write the lines that show a program starting or ending. So we follow those lines to know which program
   was running when each record was written. If the starting and ending lines do not match up, or Solana cut the log
   short, we use nothing from it.
2. **It is the only record for that pool** in the transaction.
3. **It matches Solana.** For PumpSwap, the pool's two token balances before the transaction must equal the balances in
   the record. For Orca, the order of the two tokens must match the direction. For pump.fun, the curve's token account
   after the trade must match the record (section 5).
4. **The amounts fit the price.** For PumpSwap, what the pool paid out must equal what its formula gives for the amount
   swapped, to within 2 whole units of rounding. For Orca, the average price must lie between the price before and after the trade, to
   within 2 units. Transfer fees must be zero.
5. **CoinGecko lists the same amounts** for that pool's trade, to within 1 part in a billion.

When a swap goes through several pools, we follow them from the token paid to the token received. Every pool must be
used exactly once.

## 7. Splitting the cost

For a route through pools `0` to `n - 1`, each pool's record gives: `given` (paid into the pool, with fees taken from it),
`traded` (the part actually swapped), `gross` (what the pool paid out, before fees taken from it) and `out` (what was
sent on). `later[i]` is the value of one token paid into pool `i`, in the final token, at the prices just before the
swap: the product of the prices of pools `i` to `n - 1`.

```
expected = paid x later[0]
fees     = sum over pools of (given - traded) x later[i] + (gross - out) x later[i + 1]
impact   = sum over pools of traded x later[i] - gross x later[i + 1]
other    = (paid - given[0]) x later[0]
         + sum over pools before the last of (out[i] - given[i + 1]) x later[i + 1]
         + out[n - 1] - received
```

These always add up: `fees + impact + other = expected - received`. We work with 60 significant digits, and the code
stops if the parts ever differ from the total by more than 1 part in 10^40.

## 8. When we do not give a number

We never guess. A swap that cannot be measured is listed with its reason, and never counted in the totals.

| Reason | When |
|---|---|
| Not a swap | CoinGecko lists a trade, but this wallet did not pay one token and receive another |
| Failed | The transaction failed, so nothing was swapped |
| Unsupported | It used a trading service we cannot read yet (anything but PumpSwap, Orca and pump.fun's launch curve) |
| Token fee | A Token-2022 token has any transfer fee setting, or we cannot tell |
| Both ways | It traded the same tokens both ways in one transaction, so it is not one swap |
| Route | The pools do not form one path from the token paid to the token received |
| Record | No usable record, or it failed one of the checks in sections 5 and 6, or a pump.fun curve priced in a token other than SOL |
| CoinGecko differs | CoinGecko and the pool's record list different amounts |
| Split | Someone else paid part of the swap, the wallet received more than the pools paid out, money was added between pools, more than 5% went somewhere other than the pools, or the pools gave more than their own prices allow |
| Too small | Rounding could change the cost by more than 0.01% of the swap |
| Many assets, SOL too, separate transfer | We cannot tell which amounts were part of the swap |
| Deposit moved | An account deposit was paid by one wallet and returned to another |
| Not signed | This wallet did not sign the transaction, so it may be a scheduled or limit order |

The 5% limit is there because an app's fee is usually around 1%. More than 5% is more likely a payment hidden in the
same transaction than a cost of the swap.

## 9. Dollar values

We only turn an amount into dollars through SOL or a dollar stablecoin (USDC, USDT, PYUSD or USDG) that the swap paid
or received on the way. We follow the route from the token paid until we reach one of them, using the pools' exact
prices, and multiply by that coin's dollar price from CoinGecko's hourly price history. A point more than 90 minutes
from the swap is not used. A token's own price never sets its dollar value, so a thin or manipulated market cannot
inflate a report.

If no pool on the way used SOL or a stablecoin, the swap has no dollar value. Its cost is still shown, but it is left
out of the dollar totals, and the report says how many swaps that affects. The dollar parts of each swap are rounded so
that they add up to the rounded total.

## 10. What CoinGecko does

- **Finds the swaps:** the wallet's trades on Solana in the chosen period, with the pools and trading services they
  used. A report covers up to 200 transactions. Swaps from the last 10 minutes are not included, because CoinGecko
  needs a few minutes to list them.
- **Names the tokens.**
- **Gives dollar prices** for SOL and the stablecoins.
- **Checks the exact price:** its last price before the swap in the same pool, from candles of one second. If it is more
  than 2% from the exact price, we mark the swap "price moving fast". The cost starts from the pool's price just
  before the swap, so any move before that is not part of it. Section 15 measures that move exactly.
- **Lists pools:** how much money is in each pool used today (`/pools/multi`), and every pool for a token whose swaps
  moved the price (`/tokens/{address}/pools`), so the report can point to a deeper pool for the same two tokens.

**A finding:** on Orca, CoinGecko's usual gap from the exact price matched each pool's fee. This suggests that
CoinGecko's price is the last trade's price, including that trade's fee.

| Orca pool | Usual gap | Pool's fee |
|---|---:|---:|
| HONEY | 0.294% | 0.30% |
| ZEC | 0.157% | 0.16% |
| TRUMP | 0.050% | 0.05% |
| JLP | 0.016% | 0.02% |

## 11. Speed

A 30 day report for a busy wallet reads up to 200 transactions from Solana, and free servers make that slow:

- **PublicNode** answers quickly (30 of 30 requests at 8 a second), but only keeps about the last day of transactions.
  For older ones it says they do not exist. In one wallet's 30 days, it had 4 of 35.
- **Solana's own public server** keeps every transaction, but after 15 to 20 quick requests it refuses with "HTTP 429"
  and asks us to wait 10 seconds. It gives about one old transaction a second.
- **Every other free server we tried** (on 2 December 2026) needed an API key, refused, or did not answer.

So the report asks PublicNode first, then Solana's own server, at most once a second, and leaves a server alone for the
10 seconds it asks for after a refusal. Transactions through a service we cannot read are not read while the costs are
measured, because they can never be measured. Afterwards, the newest 40 of them are read for at most 45 seconds, only
to replay a Jupiter route's limit (section 18). Every server must report Solana mainnet's genesis hash before we use
it. A server with an API key can be added in `SOLANA_RPC_URLS`, and makes reports much faster.

Market movement (up to a minute) and those Jupiter routes (up to 45 seconds) have time limits, and the limits hold
inside each call to Solana too. One transaction can be tried 6 times, each try waiting for its turn and then up to 20
seconds for an answer, so a limit checked only between transactions could be overrun by minutes. Inside a limit, no try
starts after it, no try waits for a turn that only comes after it, and each try's own timeout is cut to the time left.
A swap whose market movement ran out of time says it was not checked. A limit belongs to the report that set it, so two
reports made at once never cut each other's calls. On one wallet's real day, read with nothing kept from before, market
movement took 60.0 seconds and the Jupiter routes 43.1.

Copies of public data are kept, so later reports are faster: transactions and CoinGecko's candles for 30 days, whether
a token can charge a transfer fee for up to a year (a day if it can), token names for a day, dollar prices for 10
minutes, and CoinGecko's list of a wallet's trades for 2 minutes.

## 12. Limits

- **Trades just before the swap.** The cost starts from the pool's price just before the swap. Section 15 shows what
  happened before that, for the 10 largest swaps through a single pool. It never says why someone traded just before a
  swap, because we cannot see whether they planned it.
- **Better routes.** We cannot say whether another app or route would have been cheaper.
- **Failed transactions** are not included, because CoinGecko only lists swaps that went through.
- **Other services.** Only PumpSwap, Orca and pump.fun's launch curve are measured. pump.fun curves priced in a token
  other than SOL are not read yet. The largest groups we cannot read are Meteora and Raydium pools.
- **Dollar values** use SOL's nearest hourly price, so a dollar amount can be off by as much as SOL moved in that hour.
  The percentages do not depend on it.

## 13. Test results

### Automated tests

The project has over 300 automated tests: the records, the cost split, every refusal, the CoinGecko and Solana readers,
the website and the page's number formatting. We also broke protections on purpose, one at a time, in a copy of the
project, to check that the tests catch each one:

| When | Part | Protections broken | Caught |
|---|---|---:|---:|
| 1 December | Reading swap amounts, and the first cost calculation | 42 | 41, and the other change made no difference |
| 2 December | Reading PumpSwap and Orca records (`exact.py`) | 24 | 24 |
| 2 December, at the end | The whole project: costs, reports, CoinGecko, Solana, the website and the page's number formatting | 47 | 47 |
| 2 December, pump.fun | Reading pump.fun's launch curve, and measuring a swap through it | 17 | 17 |

In the whole project round, the tests first missed 2 of the 47. A big price gap in the trader's favour was not marked as "price
moving fast", and a request's declared size was only checked while it was being read. We added a test for each, and
both are now caught. In the pump.fun round, they first missed a sell whose fees would take everything it paid out. We
added a test for it too.

### The data check, 2 December 2026

| Question | Result |
|---|---|
| Do wallet trades work on Solana? | Yes. All 25 known trades were found by searching around their exact time. |
| Does it find every swap? | In one day for 5 quiet wallets, it found all 29 swaps that our code found. |
| Do candles go back 30 days? | Yes, for pools that people used at the time: 97.5% (of 40), 82.5% (of 40), 80% (of 25) and 95% (of 20) of real swaps from 1, 7, 30 and 60 days ago had a recent price. |
| Do at least 80% of swaps have a price from the last 60 seconds? | Yes: 95 of 100. |
| Do CoinGecko's amounts match the records? | Yes: 254 of 254. |

### The development sample

These transactions were used to build the rules, so they prove less than the final test. All 94 PumpSwap trades and
all 96 Orca trades in it fit their records, and CoinGecko listed the same amounts for every one. In 245 transactions
from wallets found through CoinGecko:

| Result | Transactions |
|---|---:|
| Measured: 89 PumpSwap, 20 Orca | 109 |
| CoinGecko lists a trade, but the wallet did not pay one token and receive another | 73 |
| A service we cannot read yet (12 on pump.fun's curve, 3 on Raydium's concentrated pools, others) | 24 |
| Other reasons | 39 |

The middle cost was 0.99%, almost all of it trading fees. The middle price impact was 0.005%, and the largest was 7.9%.
Other costs were zero, apart from app fees of about 1%. A full 30 day report for one real wallet measured 72 of its 72
swap transactions in 29 seconds.

### The final test

The rules are written at the top of `tools/final_test.py`, and were committed on 2 December 2026 before any of its data
existed. The sample is 800 transactions from pools and wallets that were not used during development: 6 trades from each
of the first 5 pools on 6 of CoinGecko's pool pages and 20 more Orca pools, their wallets, and up to 4 transactions per
wallet. A transaction goes in the first half if the first byte of the SHA-256 of its id is even. The second half
stayed sealed until the code was final, on 2 December 2026, after pump.fun's curve was added.

1. **Price before equals the price after the previous trade.** For each pool in a measured swap, we find the latest
   earlier transaction that traded in that pool, read the pool's numbers after it, and compare them with the numbers
   before our swap. This uses a different transaction, and no CoinGecko data. Pass: at least 100 comparisons, a middle
   difference of at most 0.10%, and at least 95% within 0.10%.
2. **CoinGecko and the records agree.** Pass: at most 1% of the records read list different amounts.
3. **Every cost adds up.** Pass: all of them.
4. **Coverage:** the share of transactions measured, and why the rest were not. Reported, not passed or failed.
5. **Speed:** full 30 day reports for the first 5 wallets in the first half with at most 200 transactions. Pass: each
   under 120 seconds.

**Results for the first half, 2 December 2026.** The collection found 769 transactions from 197 wallets (fewer than
800, because the wallets ran out). The first half has 374 of them.

| Check | Result | Pass |
|---|---|---|
| 1. Price before equals the price after the previous trade | 159 comparisons, and all 159 were exactly equal. For 9 pools, no earlier trade could be found | **Yes** |
| 2. CoinGecko and the records agree | 308 records read, and none differ | **Yes** |
| 3. Every cost adds up | 165 of 165 | **Yes** |
| 4. Coverage | 165 of 374 measured (44.1%), using 146 PumpSwap pools, 14 pump.fun curves and 8 Orca pools, on 16 different days | Reported |
| 5. Speed | First run failed: one report took 218.5 seconds. After the changes in section 11, the second run took 9.4, 19.5, 88.4, 14.5 and 4.7 seconds. With pump.fun's curve added, a third run took 10.7, 22.7, 84.4, 13.6 and 4.9 seconds | **Yes**, on the second and third runs |

These include pump.fun's launch curve, added after the first check. Before it, the same half had 151 swaps measured, and
all 147 comparisons in check 1 were exactly equal. The earlier trades for the new curves were found with
`tools/final_test.py previous 1`, in the same way as for the other pools.

Check 1 is the strongest: a pool's numbers just before our swap matched, exactly, the numbers just after the previous
trade in that pool, read from a different transaction and with no CoinGecko data.

Why the other 209 transactions in the first half were not measured:

| Reason | Transactions |
|---|---:|
| CoinGecko lists a trade, but the wallet did not pay one token and receive another | 56 |
| A service we cannot read yet | 34 |
| Money was also sent to or from the wallet separately | 31 |
| It traded the same tokens both ways in one transaction | 27 |
| An account deposit was paid by one wallet and returned to another | 26 |
| The pools do not form one path from the token paid to the token received | 23 |
| Another account was opened or closed | 6 |
| A pump.fun curve priced in a token other than SOL | 3 |
| SOL moved as well as two tokens, too small to measure, or tokens created or destroyed | 3 |

We looked at the first half to understand these. "Both ways" used to be counted under "the pools do not form one path";
it now has its own reason, which changes no result.

**Results for the second half, 2 December 2026.** It stayed sealed until the code was final, so these 395 transactions
were never used to make or change a rule.

| Check | Result | Pass |
|---|---|---|
| 1. Price before equals the price after the previous trade | 159 comparisons, and all 159 were exactly equal: 137 on PumpSwap, 17 on pump.fun and 5 on Orca. For 11 pools, no earlier trade could be found | **Yes** |
| 2. CoinGecko and the records agree | 302 records read, and none differ | **Yes** |
| 3. Every cost adds up | 165 of 165 | **Yes** |
| 4. Coverage | 165 of 395 measured (41.8%), using 143 PumpSwap pools, 21 pump.fun curves and 6 Orca pools, on 14 different days | Reported |

Why the other 230 transactions in the second half were not measured:

| Reason | Transactions |
|---|---:|
| CoinGecko lists a trade, but the wallet did not pay one token and receive another | 60 |
| It traded the same tokens both ways in one transaction | 36 |
| The pools do not form one path from the token paid to the token received | 33 |
| A service we cannot read yet | 33 |
| Money was also sent to or from the wallet separately | 23 |
| An account deposit was paid by one wallet and returned to another | 22 |
| Another account was opened or closed | 16 |
| Too small to measure | 4 |
| SOL moved as well as two tokens, tokens created or destroyed, or a pump.fun curve priced in another token | 3 |

**Both halves together:** 318 comparisons in check 1, and every one was exactly equal. 610 records agreed with CoinGecko,
330 costs added up, and 330 of 769 transactions were measured (42.9%).

## 14. Mistakes we found and fixed

We kept a record of every mistake, because each one changed a rule.

- **A SOL price 101% too high.** In our first sample, one wallet paid an account deposit and another wallet got it back,
  so the SOL amount was wrong. These transactions are now refused as "deposit moved". This sample shaped the fix, so it
  does not prove it works on its own.
- **A trade's own price.** A trade's price is worked out from its own amounts, so it can never show a cost. We never use
  it.
- **Old candles.** Our first check of how far back candles go used today's busiest pools, which can be very new, and
  found almost no older candles. We kept that result, committed new rules that use pools people used at the time, and
  only then ran the new check.
- **The PumpSwap extra amount.** We first read `virtual_quote_reserves` from the end of the record and as an unsigned
  number. The published layout says to read from the start, and it is signed. Fixed.
- **49 bytes instead of 41.** We skipped too many bytes after the buy's volume fields, in both the code and the test that
  builds records. Real records caught it, because the pool balances no longer matched Solana.
- **Money going elsewhere.** One Orca swap sent 99.9% of the output to another account. Any swap with more than 5% going
  elsewhere is now refused.
- **Slow reports.** A 30 day report took 166 seconds, because Solana's public server refused about half of our requests.
  With two servers, and asking the other when one refuses or says it is missing, the same report took 29 seconds.
- **Free servers do not keep old transactions.** The first speed test failed: a 30 day report took 218.5 seconds,
  because PublicNode only keeps about a day of transactions, so almost every one came from Solana's own server, which
  refused most quick requests. We now ask it at most once a second, wait the 10 seconds it asks for after a refusal,
  and never read transactions through services we cannot measure. The same report then took 88.4 seconds.
- **The final test's collection crashed twice**, before anything was saved, so no results were seen. The first time, a
  server refused a request for older history that the other server could answer. The second time, an earlier
  transaction's log had been cut short. If an earlier transaction cannot be read, we cannot tell whether it traded in
  the pool, so that comparison is now dropped rather than made against an older trade. The rules and checks did not
  change.

## 15. Market movement, price limits and what to do next

Added on 7 December 2026. These answer three questions the cost alone does not: did the price move before my swap, was
my swap protected, and what should I change?

### Market movement

People decide to swap when their app shows a price. The swap lands a few seconds later. Market movement is how much
worse (or better) the pool's price was just before the swap than about 10 seconds (25 slots) earlier, because of other
people's trades. It is not a fee, so it is never part of the cost.

How it is measured (`movement.py`):

1. `getSignaturesForAddress` lists the transactions that used the pool before the swap, newest first, in the order they
   ran: up to 1,000 at a time, because a busy pool can have more than 160 in 10 seconds.
2. The latest earlier trade in the pool must leave it exactly as the swap found it. A liquidity change keeps the price,
   so a difference of under one part in a billion still counts. Anything else means there is no answer.
3. The price 10 seconds earlier is the price after the last trade at least 25 slots before the swap.
4. Trades in the same block, just before the swap, are read too. If they pushed the price against the trader, the report
   says by how much and who made them, from their own records. Bots sometimes do this on purpose, but traders also do
   it by chance, so the report never says why.

The one assumption is that the trader saw the price about 10 seconds before the swap. The 10 largest single pool swaps
in a report are checked, for up to a minute, because old transactions are slow to read from free servers. In dollars,
market movement is shown as a share of what was paid, so it is never more than the swap itself, even when a new token's
price jumps several times over in seconds.

**Tested on 7 December 2026** with 80 single pool swaps from the final test's sample, spread across the three
services. 59 were measured. 18 were in pools too busy to look back 10 seconds within the reading limits, 2 in pools too
new, and 1 had an earlier transaction that could not be read. In none of the 80 did the latest earlier trade fail to
leave the pool exactly as the swap found it, which is the check that Solana's order can be trusted.

| Service | Measured | Price moved 2% or more against the trader | Middle movement | Pushed in the same block (0.1% or more) |
|---|---:|---:|---:|---:|
| PumpSwap | 27 of 37 | 8 | 0.18% | 4 |
| pump.fun's curve | 25 of 34 | 9 | 0.59% | 3 |
| Orca | 7 of 9 | 0 | 0.01% | 0 |

On new tokens, prices often move several percent in the seconds before a swap, and in 7 of the 59 measured swaps, trades
in the same block pushed the price against the trader.

### Price limits

The trader's limit (the slippage setting) is the worst price at which the swap would still go through. PumpSwap's records
hold it: a buy's most to pay, or, for an amount to spend, the fewest tokens to get; a sale's least to receive. For
pump.fun's curve, it is in the instruction the wallet called (`idl/pump.json`: `buy`, `buy_v2`, `buy_v3` with a most to
pay; `buy_exact_sol_in`, `buy_exact_quote_in_v2`, `buy_exact_quote_in_v3` with a fewest tokens; `sell`, `sell_v2`,
`sell_v3` with a least SOL). The instruction must be the one the record names, for the same amounts. Orca's limits are
not read yet.

A limit is only shown when the wallet's transaction called the pool's program directly. Routers check their own limit
and pass the pool another. In the final test's sample:

| PumpSwap trades | Real limit | 98% or more | Exactly the amount traded |
|---|---:|---:|---:|
| Called directly (375) | 276 | 98 | 1 |
| Through another program (185) | 34 | 131 | 20 |

Every one of the 567 limits was kept, which shows the fields are read correctly. For pump.fun, the 9 direct trades we
could still fetch also kept their limits, and 2 of them had no limit at all.

### What to do next

`advice.py` turns each swap's numbers into suggestions, with one rule each, written down before we looked at any
wallet's results:

| Suggestion | Rule |
|---|---|
| Trade less at once in small pools | Price impact of 1% or more. It also gives the amount that would have moved the pool by 1%: for a simple pool and for pump.fun's curve, price impact is t / (R + t) for an amount t, so the swap's own impact gives the pool's amount R exactly. For Orca it is close while the price stays in one range. |
| Use a deeper pool | Price impact of 0.5% or more, and CoinGecko lists another pool for the same two tokens today with at least 3 times the money and at least $10,000 |
| Set a tighter price limit | The swap would still have gone through at a price 10% or more worse |
| Watch for trades just before yours | Trades in the same block pushed the price 0.1% or more against the swap |
| The price was moving fast | Market movement of 2% or more against the trader |
| Check your trading app's fee | 0.5% or more of the swap went somewhere other than the pool |

The summary shows the three worth most: money already lost first, then risks and suggestions. Every number in a swap's
working is labelled Exact, CoinGecko or Assumption.

## 16. What a tighter limit would have done

`replay.py` replays a swap with tighter price limits: had the limit been 0.5%, 1%, 2% or 3% from the price the
trader's app showed, would the swap have gone through?

**How a limit works.** The app shows what a swap should give, from the pool's price at that moment, with the swap's own
price impact already in it. The limit lets the swap run only if, when it runs, it gives at most that share less, or
costs at most that share more. So only other people's trades in between can make a swap fail.

**What the replay needs.**

1. What the trader fixed, from the instruction their wallet called: the tokens wanted (a buy with a most to pay), or
   the amount spent or sold (with a least to receive). In the pool's own units, before fees. So only swaps that called
   PumpSwap or pump.fun directly are replayed. A router checks one limit for its whole route, and may have priced other
   pools too. Orca's price moves in steps, and its record does not show the steps.
2. The pool when the trading app worked out the price. The pool's records give it exactly for any moment, from the same look
   back as market movement: just before the swap's block (before any trades in that block), and about 10 seconds
   earlier.

For each moment, the trade is worked out on that pool. PumpSwap and pump.fun's curve both keep tokens x quote the
same, so with T tokens and Q of the quote token in the pool, a buy of t tokens costs Q x t / (T - t), spending a buys
T x a / (Q + a) tokens, and selling a tokens gives Q x a / (T + a). "Needed" is how much worse the real trade was than
that: the smallest limit that lets it through. Fees are at the same rates at both moments, so they cancel out.

**Which moment the trading app used.** The trader's own limit (exact, from the record or the instruction) works out to a
setting at each moment: (1 + needed) x (1 + room) - 1 for a most to pay, or 1 - (1 - needed) x (1 - room) for a
least to receive. Apps use settings like 1% or 5%. When the setting is exactly 0.1%, 0.2%, 0.3% or a multiple of 0.5% up
to 50% (to within 0.0001%) at one moment and not the other, that moment is the price the trading app used, and the replay uses
it alone. Settings above 50% are left out, because a limit of 100% (no limit at all) says nothing about the moment.
When neither or both match with different prices, both moments are shown, and a setting where they disagree "depends
on how old your trading app's price was". When only one moment can be replayed (the trades in the swap's block could not be
read, or the pool was too small for the trade at the other moment) and the limit does not show that it was the app's
price, every setting is "not known": the other moment could have said anything. The page still says what the one moment
would give, as what would have happened if the app had used that price.

We wrote this rule after looking at real swaps, not before. First, a probe compared the two moments on 125 direct
PumpSwap swaps: the moment just before the block gave an exactly round setting far more often than the moment 10
seconds earlier (39 against 16 within 0.001%). Most apps work from a fresh price, but not all, so neither moment on its
own would be right. The rule was then run on the first 150 direct PumpSwap swaps with a limit in the final test's
sample (cached reads):

| Result | Swaps |
|---|---:|
| Could not look back far enough | 19 |
| Replayed | 131 |
| The limit showed the moment: just before the block | 24 (22, plus 2 where nobody traded in between) |
| The limit showed the moment: 10 seconds earlier | 1 |
| Neither moment, so both are shown | 100 |
| Only one moment could be replayed, and the limit did not show it | 6 |

| Limit | Went through | Refused | Depends | Not known |
|---:|---:|---:|---:|---:|
| 0.5% | 87 | 11 | 27 | 6 |
| 1% | 94 | 8 | 23 | 6 |
| 2% | 105 | 4 | 16 | 6 |
| 3% | 109 | 4 | 12 | 6 |

A review of the code found that the first version reported those 6 swaps as definitely refused, from the one moment it
could see. They are now "not known".

One example from the sample shows why the moment matters: a limit of exactly 5.0000% from the price just before the
block, and trades in that same block that made the swap 3.41% worse before it ran. Every setting from 0.5% to 3% would
have refused it.

A refused swap is a missed trade, never money saved: the trader keeps what they paid with, Solana usually still charges
the network fee, and nobody can know what the price did next. And the replay uses the trades that really happened.
With a different limit, other traders might have acted differently, so it never claims what they would have done.

The needed limit is shown rounded up to 0.01%, so it always agrees with the results: a swap that needed 1.0001% shows
1.01%, and a 1% limit refused it.

## 17. Where did I get better execution?

The report compares a trader's own swaps like for like. Swaps are grouped by the token paid and the token received
(so each direction is its own group) and by size in US dollars, in steps of ten times ($1 to $10, $10 to $100, and so
on), because price impact grows with size. Within a group, each pool, or each route through several pools, is one
place the trader got a price.

A place is compared only with at least 3 swaps in the group, and a group only when two places have that many. For each
place the report shows the number of swaps, their first and last dates, and the median share of the swap that went to
fees, price impact and other costs. These are exact, from the pools' own records. Medians are used so one odd swap does
not decide a group. The place with the lowest median total cost is named, unless the difference is too small to show
at 0.01%. Market movement is shown apart, as a median of the swaps where it was measured, because other people's trades
caused it, not the pool.

CoinGecko's liquidity for each single pool is shown with the time CoinGecko gave it. It is today's figure: context,
never proof of how deep the pool was at the time of a swap. Dollar sizes use CoinGecko's prices, as in section 9.

How often it has something to compare: we searched CoinGecko's trades for 150 wallets from the final test's sample.
Only 1 had 3 or more trades of the same pair, direction and size in each of two pools we can read, and its report
measured none of them, because every one of its transactions also used a trading service we cannot read yet. So for
most wallets the section says there is not enough to compare, and why. The rule was set before looking, and it was not
loosened to make the section fill up.

## 18. Replaying swaps routed by Jupiter

A swap through Jupiter calls Jupiter's program once. Its instruction holds Jupiter's own quote for the whole route
(`quoted_out_amount`) and the trader's limit (`slippage_bps`). Jupiter runs every trade in the route, then checks one
thing: that the route delivered at least the quote less the limit. If not, it fails with error 6001, "Slippage
tolerance exceeded", and nothing is traded. So a tighter limit would not have changed the trades, only that check, and
the replay needs no guess about when the trading app checked the price and no pool math. It works for any route, split or
not, through any pools.

What we read, all from the swap's own transaction:
- The quote, the limit and the platform fee rate from the instruction, using the layouts in Jupiter v6's IDL, which its
  program publishes on Solana (`docs/idl/jupiter.json`). The older instructions put the amounts last and the newer
  "v2" ones first, so the route plan between them never needs to be read.
- What the route delivered, from Jupiter's records of each trade (`SwapEvent` and `SwapsEvent`): the amounts received
  in the token the route ends in, from trades that did not start in it.
- Whether Jupiter took its platform fee: an app can set a fee rate that Jupiter does not charge. When it is charged,
  Jupiter's instruction transfers exactly the delivered amount times the rate, rounded down, from the account that
  collected the route's output to the fee account the instruction passes, right after its named accounts. We look for
  that transfer between those two accounts and take it off. A transfer of the same size between other accounts is not
  the fee. If those two accounts exchange another amount, or one of the older instructions sets a fee (no swap in our
  sample paid one that way), the swap is not replayed. Of the 71 swaps in our sample with a fee rate, 33 paid it
  exactly this way and 38 paid none.

Because the replay needs no pool math, it also covers swaps whose cost we cannot measure: a route split between
pools, or through pools we cannot read yet. Swaps through services we cannot read are never read for their cost, so
after the rest of the report, the newest 40 of them are read only for this, for at most 45 seconds. A route must trade
the same two tokens as the swap CoinGecko lists, or its limit is not that swap's.

A swap is not replayed if its transaction calls Jupiter's route more than once, if another wallet or program ran the
route, if it asks for an exact amount out, if Jupiter's records are missing, or if the route did not deliver at least
its own quote less its limit: it went through, so that would mean we misread it.

The check on 141 real routed swaps from Solana (December 2026, from the busiest PumpSwap, Orca and pump.fun pools on
CoinGecko). We studied the first 90 to work out the rules above, then wrote the module and ran it on all 141:

| Result | Swaps |
|---|---:|
| Replayed | 126 (12 of them split between pools) |
| Run by another wallet or program | 12 |
| Calling Jupiter's route more than once | 3 |

| What the route delivered, against the destination account's change | Swaps |
|---|---:|
| Exactly equal | 59 |
| Exactly equal, though another instruction also used that account | 15 |
| Different, only where another instruction also moved that account | 6 |
| Account closed in the same transaction (wrapped SOL), so no witness | 43 |
| A loop back to the token it started in (arbitrage), so no witness | 3 |

Every replayed swap delivered at least its quote less its limit. The cached copy of each transaction gives the same
answer as the full one for all 141. Jupiter's quotes were fresh: the median route delivered exactly its quote, and the
worst delivered 1.16% less. So tight limits rarely refused these swaps:

| Limit | Went through | Refused |
|---:|---:|---:|
| 0.5% | 124 | 2 |
| 1% | 125 | 1 |
| 2% | 126 | 0 |
| 3% | 126 | 0 |

These were mostly busy traders and bots in a single day, so they say how fresh Jupiter's quotes are, not what any one
trader should set.
