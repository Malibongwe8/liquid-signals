# Trading Signal Engine

A small, config-driven engine that watches a fixed universe of markets and
pushes **live trade signals** (candlestick chart + Entry / TP / SL) to Telegram.
Every signal also opens a **paper trade** that is settled against later candles,
so the system reports a running win-rate and a daily summary.

Everything that changes the behaviour lives in [`config.json`](config.json) —
edit that file, not the code, to change the markets or the strategy.

---

## Universe

| Group          | Instruments                                             | Data source            | When        |
| -------------- | ------------------------------------------------------- | ---------------------- | ----------- |
| Crypto         | BTCUSD, ETHUSD, ETHBTC                                  | Yahoo Finance          | Always (24/7) |
| Metals         | XAUUSD (`GC=F`)                                         | Yahoo Finance          | Mon–Fri     |
| FX majors (7)  | EUR/USD, GBP/USD, USD/JPY, USD/CHF, USD/CAD, AUD/USD, NZD/USD | Yahoo Finance     | Mon–Fri     |
| FX minors (15) | EUR/GBP, EUR/JPY, GBP/JPY, EUR/CHF, EUR/AUD, EUR/CAD, GBP/CHF, GBP/AUD, AUD/JPY, AUD/NZD, CAD/JPY, CHF/JPY, NZD/JPY, EUR/NZD, GBP/NZD | Yahoo Finance | Mon–Fri |
| Cash indices   | US30 (`^DJI`), US100 (`^NDX`)                            | Yahoo Finance          | Mon–Fri     |
| Volatility     | Volatility 25/50/75/100 (`R_25`/`R_50`/`R_75`/`R_100`)  | Deriv WebSocket API    | Always (24/7) |

Each instrument is scanned on every timeframe in `timeframes`
(**5m / 15m / 30m / 1h / 4h / 1d** by default, in `config.json`).

### Weekend universe (crypto only)

Because FX and stock indices are closed at the weekend, the engine scans a
reduced universe on `schedule.weekend_days` (UTC `Sat`/`Sun`):

* items flagged `"weekend": true` (BTCUSD, ETHUSD, ETHBTC, Volatility 25/50/75/100) are **always** scanned;
* items flagged `"weekend_only": true` (ETHUSD, ETHBTC) are **skipped** Mon–Fri and
  only appear at the weekend;
* everything else (FX, indices) is skipped at the weekend.

### Groups (signal filter)

You can restrict scanning to a **group** of instruments, defined in
`config.json` under `groups`:

| Group | Label              | Members                                                  |
| ----- | ------------------ | -------------------------------------------------------- |
| `A`   | All pairs open     | every instrument (the default)                           |
| `B`   | Majors currencies  | the 7 FX majors                                          |
| `C`   | Metals + crypto    | XAUUSD, BTCUSD, ETHUSD, ETHBTC                           |
| `D`   | Volatility indices | Volatility 25, 50, 75, 100 (also in `telegram.default_pairs`) |

The active group is set in `groups.active`, and can be switched live without
restarting anything:

* **Telegram** — `/group` shows the list and the active group; `/group a|b|c|d`
  switches it (operator only); groups are the keys under `groups.definitions` (A/B/C/D).
* **CLI** — `python forex_signal.py --groups` lists them;
  `python forex_signal.py --group c` switches (and pushes it to the live loop).

The choice is stored in `control.json` (like the pause flag) so it survives
across chained runs. A group filter is applied **after** the weekend rule, so on
weekends group C still resolves to the crypto that actually trades
(BTCUSD/ETHUSD/ETHBTC). Picking an explicit group (B/C) also scans its
`weekend_only` members on weekdays, i.e. `/group c` gives all four members.

> Group A keeps the smart default: FX/indices/volatility + BTCUSD on weekdays,
> crypto and the Deriv volatility indices at the weekend. Groups B, C and D
> scan exactly what they list.

## Strategy

* **Direction** starts from the SMA *regime*: `fast > slow` → **BUY**, `fast < slow` → **SELL**.
  With `invert: true` (the default) every signal is **faded** — the engine sends
  the opposite side of the regime (purple 💜 style), because backtests showed the
  mean-reversion side has positive expectancy while the trend side is ~0.
* **RSI exhaustion filter** (new, 2026-12-25): a faded **BUY** is skipped while
  RSI(14) ≤ `skip_buy_rsi_below` (30) and a faded **SELL** while RSI(14) ≥
  `skip_sell_rsi_above` (70) — i.e. the bot no longer fades a move that is already
  spent. Skipped crossovers are still recorded in the state so they don't re-fire.
  Backtested on GBPUSD/USDCAD/GBPJPY/BTCUSD (5m/15m/30m/1h, ~2.6k signals):
  win-rate 37.7% → 38.7%, expectancy **+0.07R → +0.10R** per trade, positive in
  both halves of the sample (train +0.11R / test +0.09R on the 1h set). Override
  per asset class, or set either key to `null` to switch that side off.
* **Trend alignment filter** (new, 2026-12-25, `trend_sma: 200`): a faded
  **BUY** is taken only while price is **above** the 200-bar SMA, a faded
  **SELL** only while price is **below** it — fade the short-term swing *with*
  the long-term trend (buy dips in an uptrend, sell rallies in a downtrend).
  Skips the counter-trend fades that the fade setting was losing on.
* **Cooldown** (new, 2026-12-25, `cooldown_bars: 50`): after a trade on an
  instrument+timeframe closes, new signals on that key are skipped for the next
  50 bars of its timeframe, so every signal starts from a fresh regime instead
  of re-entering the move that just stopped out. `0` disables it (crypto uses
  `0`: the trend filter alone tested better there).
* **S/R override** (`strategy.default.direction_from_sr`, default `false`):
  when on, the direction is set by where price sits — nearer the **resistance**
  → **BUY**, nearer the **support** → **SELL**. It ships **off**: a ~1.1k-signal
  backtest showed this rule *lowers* performance (win-rate 35% vs 37%, expectancy
  +0.02R vs +0.11R vs the regime). Set it to `true` to experiment; when it
  applies the caption reads `Basis: S/R — price nearer …`.
* **Levels** are ATR-scaled:
  * `entry = latest close`
  * initial `SL = entry − sl_atr × ATR` (BUY) / `entry + sl_atr × ATR` (SELL)
  * `target = entry + tp_atr × ATR` (BUY) / `entry − tp_atr × ATR` (SELL)
* **Exit** is chosen per asset class by `exit_at_tp`:
  * `exit_at_tp: true` (FX default since 2026-12-25) — the trade closes when
    price touches the **target** (a win) or the initial **SL** (a loss). No
    trailing. The FX target was tightened from `tp_atr 2.0` to `1.25` in the
    win-rate pass of 2026-12-25, and then to **0.5** the same day (creator's
    choice for a higher hit rate): with the trend + cooldown filters the FX
    win-rate is **86.9%** at **+0.042R** per trade, against 72.8% at +0.092R
    with the 1.25 target — each 0.5-ATR win is only +0.20R against a −1R loss,
    so a small win-rate gain costs about half the expectancy. Set `tp_atr`
    back to 1.25 for the best expectancy. Watchlist items may also list
    `exclude_timeframes` (e.g. `["30m"]`) to skip timeframes that backtested
    negative for that pair: GBPUSD drops 5m and 30m, GBPJPY drops 30m (those
    three were underwater at the 0.5 target), which lifts FX to **88.5%** at
    **+0.062R** per trade; the 30m cuts rest on small samples (~60 days of
    lower-timeframe data).
  * `exit_at_tp: false` — **trailing stop** (chandelier): the stop starts at the
    initial SL and follows the best price reached since entry by
    `trail_atr × ATR`; `tp_atr` is only the reference level drawn on the chart.
    Earlier the crypto block used this (BTCUSD trailing +0.17R/trade at 39.6%
    win); on 2026-12-25 the creator chose to drop the trailing stop for crypto
    too, so `strategy.spot` now exits at the target (symmetric 2.5×ATR TP/SL):
    BTCUSD backtest 53.6% win at +0.072R per trade — a higher hit rate, about
    half the expectancy of the trail. Smaller fixed targets test negative on
    BTCUSD (0.5 ATR: 83% win, −0.003R), so the 2.5 ATR symmetric target stays.

  Combined result for the 4-pair basket with the 0.5 ATR FX target and the
  `exclude_timeframes` cut (`python backtest.py --split 2025-10-01`, 1,639
  signals): win-rate **72.0%** (FX only **88.5%**, +0.062R), expectancy
  **+0.098R** per trade, total +161R; train 79.1% / +0.106R, test 69.8% /
  +0.096R. Before the cut the same backtest on 1,868 signals gave 72.9% /
  +0.080R (FX 86.9% / +0.042R) — the basket win-rate dips a little because the
  low-win BTC trailing trades are now a bigger share. With the 1.25 target the
  backtest gave 62.5% / +0.116R on 1,772 signals (FX 72.8% / +0.092R). The
  filters cut the number of signals (2,973 → ~1,090 FX) and lifted the
  hit-rate on the ones that stay.
* A message is sent **only when the regime changes** for an instrument+timeframe
  (state dedup), so the channel is not spammed with the same bias every loop.
* The chart highlights the strongest **resistance** (red) and **support**
  (green): horizontal pivot clusters above/below price, drawn as a shaded zone
  plus a line labelled with how many times the level was tested (`3x` = strong).

> Why (2026-12-03): a fixed take-profit capped the winners while the tight ATR
> stop was taken out by noise, so the book ran below the break-even win-rate.
> Backtested over ~1,600 signals (9 instruments × 4 timeframes), the trailing
> exit moved expectancy from ≈ −0.01R to ≈ +0.24R per trade on that sample.
> Re-checked 2026-12-25 on the current 4-pair basket: for the fade signals the
> fixed target at `tp_atr = 2.0` with `sl_atr = 2.5` gives a far higher hit-rate
> (58% vs 39%) at a smaller average win, so it is now the FX default; crypto also
> moved to a target exit later that day (symmetric 2.5 ATR, see above).

> **Win-rate tuning:** a following backtest (~1.3k signals) showed the *initial
> stop* was still too tight and was the main source of losing trades. Widening
> it from `sl_atr = 1.5` to `2.5` lifts the win-rate from **30% → 36%** while
> keeping expectancy positive on every class (the wider stop is hit by noise
> far less often, so more trades survive to be trailed into profit). The
> trade-off is a slightly lower average R per win; set `sl_atr` back toward
> `1.5` if you prefer fewer, larger wins.

## Loss reversal (reversal trade) — currently OFF

> Disabled in `config.json` (`"enabled": false`) on 2026-12-25: with the fade
> strategy the reversal goes the same way as the trend that just stopped the
> fade out, and backtests showed it *lowers* expectancy (+0.05R vs +0.10R per
> trade) and win rate. The code is kept — set `"enabled": true` to experiment.

When a paper trade closes as a **loss** (its SL/trailing stop was hit), the
engine fires the **opposite** signal once — a stop-and-reverse:

* **Entry** is where the loss closed (the old stop);
* **direction flips** (a stopped-out BUY becomes a SELL, and vice-versa);
* **range is unchanged**: the reversal's SL and target sit the *same distance*
  away as the lost trade's, just mirrored (SL distance scaled by
  `reentry.sl_mult`, `1.0` = same range).

Tune it in `config.json`:

```json
"reentry": { "enabled": true, "sl_mult": 1.0, "max": 1 }
```

`max` caps reversals per position (`1` = a single reversal; a reversal that also
loses is not reversed again), so **each signal reverses at most once**. Each
reversal is linked to its parent (`reentry_of`) so the chain is visible in the
ledger.

To make a reversal easy to spot, it is styled **purple** 💜: the Telegram caption
is prefixed/suffixed with 💜 (Telegram bot messages cannot carry font colours),
and the chart carries a **purple banner** — `REVERSAL (previous SL hit)` —
reading "REVERSAL — opposite side, same range".

> Backtest (~1.2k signals, current SL 2.5 / trail 3.0 ATR): originals win **39%**
> (exp +0.16R); reversals after a loss win **37%** (exp +0.12R); combined **38%**
> (+0.14R). The reversal is a small positive-expectancy addition, not a
> win-rate booster.

## Files

| File                    | Role                                                         |
| ----------------------- | ------------------------------------------------------------ |
| `config.json`           | Watchlist, timeframes, strategy parameters, poll interval    |
| `forex_signal.py`       | Engine: analyse → render chart → send → open paper trade     |
| `feeds.py`              | Market-data layer (Yahoo OHLC, Binance, Deriv WebSocket)     |
| `backtest.py`           | Offline replay of the scanner on Yahoo history (win-rate / expectancy) |
| `telegram.py`           | Telegram Bot API client (sendMessage / sendPhoto)            |
| `tradebook.py`          | Paper-trade ledger, settlement, win-rate, daily report       |
| `secrets.json`          | **git-ignored** local credentials (token + chat id)          |
| `.github/workflows/`    | Scheduled runs on GitHub Actions                             |

Runtime files created at run time (and git-ignored): `forex_state.json`,
`paper_trades.json`, `control.json`, `telegram_offset.json`, `subscribers.json`,
`charts/`.

## Credentials

The Telegram token/chat id are **never committed**. Resolution order:

1. env vars `TELEGRAM_TOKEN` / `TELEGRAM_CHAT_ID` (used by GitHub Actions),
2. `secrets.json` (local, git-ignored),
3. the blank `telegram` block in `config.json`.

## Running locally

```bash
pip install -r requirements.txt
python forex_signal.py            # one scan (sends any new signals)
python forex_signal.py --seed     # seed state on first run (no message flood)
python forex_signal.py --test     # send one test chart to Telegram
python forex_signal.py --report   # send the daily win-rate report
python forex_signal.py --watch    # loop every poll_seconds
python forex_signal.py --help     # list every command
```

## Controls & stats

You can drive the running system from **Telegram** (just message the bot) or
from the **CLI** on any machine.

### From Telegram

The runner polls the bot on every scan and replies in-chat, so these work
any time the loop is live:

| Message      | What it does                                             |
| ------------ | ------------------------------------------------------- |
| `/start`     | **Join the signal list** — you receive every signal from then on |
| `/filter`    | Show my personal filter (pairs, timeframes, USD-only)   |
| `/pairs`     | Choose the pairs **I** receive (see below)              |
| `/tf`        | Choose the timeframes **I** receive (see below)         |
| `/usd`       | Toggle "USD pairs only" for me                          |
| `/status`    | Run state (PAUSED/RUNNING) + active group + win-rates   |
| `/group`     | Show the groups; `/group a\|b\|c` switches the scan group |
| `/daily`     | Today's closed-trade stats                              |
| `/weekly`    | Last 7 days stats                                       |
| `/monthly`   | Last 30 days stats                                      |
| `/positions` | List the currently open paper positions                 |
| `/pause`     | Stop sending signals (the loop keeps running so you can resume) |
| `/resume`    | Start sending signals again                             |
| `/menu`      | List the commands                                       |

### Who receives signals

Signals are broadcast to the **owner** (the configured chat id) **and to every
subscriber** in `subscribers.json`. Anyone who messages the bot `/start` is
added to that list and starts receiving signals immediately — no restart needed
(the runner polls for commands on every scan). `subscribers.json` is runtime
state, carried between runs in the GitHub cache and never committed.

Only the **owner** may `/pause` and `/resume`; a subscriber trying it is told
"Only the operator can…" Anyone who has not joined gets "Send /start to join the
signal list." `/pause` only **mutes** signals and paper trades — the loop stays
alive precisely so `/resume` still reaches it. Run
`python forex_signal.py --setup-bot` once to register the `/` menu in the
Telegram client (the workflow also does this on every run).

### Personal signal filter (per subscriber)

Every subscriber can pick **which signals reach them** — independently of what
the engine scans. The filter is applied at delivery time, so a signal that is
sent to the channel can still be skipped for a subscriber who does not want it.

A subscriber who has **never set** a filter receives the configured default
pairs (`telegram.default_pairs` in `config.json` — currently
**GBPUSD, USDCAD, USDJPY**). Set your own with `/pairs`, or clear the filter
entirely with `/pairs all` to receive **everything**.

| Command                    | Effect                                                        |
| -------------------------- | ------------------------------------------------------------- |
| `/filter`                  | Show your current filter (pairs, timeframes, USD-only)        |
| `/pairs`                   | Show your pairs                                               |
| `/pairs EURUSD XAUUSD`     | Receive **only** these pairs (replaces the list)              |
| `/pairs add BTCUSD`        | Add one pair (`+` works too)                                  |
| `/pairs rm EURUSD`         | Remove a pair (`remove`/`del`/`-` work too)                   |
| `/pairs all`               | Reset — receive every pair                                    |
| `/tf`                      | Show your timeframes                                          |
| `/tf 1h 4h 1d`             | Receive **only** these timeframes (30m/4h/1d aliases accepted)|
| `/tf add 30m`              | Add a timeframe                                               |
| `/tf rm 5m`                | Remove a timeframe                                            |
| `/tf all`                  | Reset — receive every timeframe                               |
| `/usd`                     | Toggle **USD pairs only** (a bare `/usd` flips it)            |
| `/usd on` / `/usd off`     | Set USD-only explicitly                                       |

Timeframes are canonicalised, so `30min`→`30m`, `4hr`→`4h`, `daily`→`1d`,
`60m`→`1h`. Pairs are canonicalised too (`eur/usd`→`EURUSD`). The options are
**5m, 15m, 30m, 1h, 4h, 1d**. Filters live in `subscribers.json` per chat id and
survive across runs (carried in the GitHub cache).

> Example: `/pairs EURUSD XAUUSD` + `/tf 1h 4h 1d` + `/usd off` means you only
> get EURUSD or XAUUSD signals on the 1h, 4h or 1d timeframes.

### From the CLI

| Command      | What it does                                                        |
| ------------ | ------------------------------------------------------------------- |
| `--status`   | Run state (PAUSED/RUNNING) + open positions + today/7d/30d/all-time |
| `--daily`    | Today's closed-trade stats (wins/losses, win-rate, net R)           |
| `--weekly`   | Last 7 days stats                                                   |
| `--monthly`  | Last 30 days stats                                                  |
| `--positions`| List the currently open paper positions                             |
| `--groups`   | List the scan groups (A/B/C)                                        |
| `--group X`  | Scan only group X (A=all, B=majors, C=metals+crypto)                |
| `--pause`    | Stop sending signals everywhere                                     |
| `--resume`   | Start sending signals again                                         |
| `--setup-bot`| Register the Telegram `/` command menu                              |

`--pause` writes the `control.json` flag **and** dispatches it to the live
GitHub loop via the `gh` CLI (your local flag alone would not reach the runner).
`--resume` dispatches the opposite and the loop unmutes on its next poll. The
machine running these two needs `gh` authenticated:

```bash
gh auth login        # one-off (or export GH_TOKEN=<token>)
```

If `gh` is missing or not logged in, `--pause`/`--resume` still toggle the local
flag and print a clear message that the GitHub side was not changed.

```bash
python forex_signal.py --pause     # mute
python forex_signal.py --status    # confirm: STATUS PAUSED
python forex_signal.py --resume    # unmute
python forex_signal.py --group c   # scan only XAUUSD/BTCUSD/ETHUSD/ETHBTC
```

`--group X` works the same way as `--pause`: it writes the local flag and
dispatches `group:X` to the live loop (which applies it on its next poll). On
the runner the Telegram `/group` command sets it directly.

## Running on GitHub

The workflow [`.github/workflows/signals.yml`](.github/workflows/signals.yml)
runs **continuously and automatically**: one job stays alive for ~55 minutes
scanning every 5 minutes, then queues the next job, and so on forever. It also
sends the daily report at ~21:00 Asia/Shanghai.

Set three repository secrets first
(**Settings → Secrets and variables → Actions**):

| Secret              | Value                                                        |
| ------------------- | ------------------------------------------------------------ |
| `TELEGRAM_TOKEN`    | your bot token                                               |
| `TELEGRAM_CHAT_ID`  | your chat id                                                 |
| `GH_PAT`            | a token that can re-trigger the workflow (see below)         |

**Why a self-chaining loop instead of a plain cron?** GitHub's scheduled
triggers are unreliable — they are frequently delayed or dropped entirely, and
a job cannot re-trigger itself with the default `GITHUB_TOKEN`. So each job ends
by dispatching the next run through `GH_PAT`; a `concurrency` group makes that
next run queue behind the current one, giving a gap-free 5-minute cadence with
no overlaps. The hourly `schedule` is kept only as a backup kicker. This needs a
**public** repository, where GitHub-hosted Actions minutes are free/unlimited.

`GH_PAT` must be able to start workflows:

* **Classic** token with the `repo` + `workflow` scopes, or
* **Fine-grained** token with **Actions: read and write** on this repository.

The regime state and paper-trade ledger are carried between runs with a rolling
`actions/cache` entry, so nothing is committed back to git on every run.

> If the chain ever stops (e.g. `GH_PAT` expires), the hourly schedule will
> restart it; otherwise run `python forex_signal.py --resume` to kick it, or use
> **Run workflow** in the Actions tab.


## Adding or changing instruments

Append an entry to `watchlist` in `config.json`:

```json
{ "asset_class": "forex",     "group": "minors", "base": "EUR", "quote": "TRY" }
{ "asset_class": "index",     "group": "cash",   "name": "US500", "symbol": "^GSPC" }
{ "asset_class": "spot",      "group": "crypto", "name": "SOLUSD", "symbol": "SOL-USD", "decimals": 2 }
{ "asset_class": "spot",      "group": "crypto", "name": "ETHBTC", "symbol": "ETH-BTC", "decimals": 6, "weekend": true, "weekend_only": true }
{ "asset_class": "synthetic", "group": "volatility", "name": "Volatility 75", "symbol": "R_75" }
```

`asset_class` selects the feed: `forex` / `index` / `spot` use Yahoo Finance
(carrying a Yahoo `symbol`, or `base`+`quote` for FX); `synthetic` uses the
Deriv WebSocket API and carries the Deriv `symbol` (e.g. `R_10`). Add
`"weekend": true` to keep an instrument in the weekend (crypto) universe, and
`"weekend_only": true` to show it *only* at the weekend.

## Backtesting

`backtest.py` replays the scanner bar-by-bar on Yahoo Finance history with the
live `config.json` (SMA regime → fade → RSI filter → ATR levels → exit by target
or trailing stop), applying each asset class's own block (`forex` / `spot`):

```bash
python backtest.py                                   # watchlist pairs x config timeframes
python backtest.py --timeframes 1h --split 2025-10-01   # 2y of 1h data, train/test split
python backtest.py --pairs GBPUSD,BTCUSD --timeframes 5m,1h
```

It prints trades, win-rate and expectancy in R per pair+timeframe and in total.
Yahoo serves 5m/15m/30m for only ~60 days, so those results are a small sample —
read differences of a few hundredths of R as noise; the 1h series covers ~2 years.

## Tuning the strategy

Edit `strategy.default` in `config.json` (`fast`, `slow`, `atr_period`,
`sl_atr`, `tp_atr`, `trail_atr`, `exit_at_tp`). To give one asset class its own
values, add a block with the same name (`spot` already overrides the exit for
crypto), e.g.:

```json
"strategy": {
  "default": { "fast": 10, "slow": 30, "atr_period": 14, "sl_atr": 2.5, "tp_atr": 3.0, "trail_atr": 3.0, "direction_from_sr": true },
  "synthetic": { "fast": 8, "slow": 21 }
}
```

Blocks are merged over `default`, so you only specify what differs.

A watchlist item may carry `"exclude_timeframes": ["30m"]` to skip timeframes
for that pair only (the scanner and `backtest.py` both honour it).

## Notes

* Signal logic is for **research/paper trading** — no live orders are placed.
* Deriv exposes synthetic indices only over WebSocket; the client in
  `feeds.py` speaks the required minimum of RFC 6455 with no dependencies and
  honours an HTTP(S) proxy when one is set. Some cloud IP ranges are blocked by
  Deriv/Cloudflare — if `R_*` instruments time out the scan simply skips them.
