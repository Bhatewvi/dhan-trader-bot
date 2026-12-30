# 🏦 SENSEX Scalping Bot

A high-frequency scalping bot for SENSEX options using the [DhanHQ API v2](https://docs.dhanhq.co/api/v2/). Instrument IDs, BSE F&O contracts, lot sizes, ticks, strikes and expiries are resolved from Dhan's instrument master and option-chain APIs.

## Isolated 5-minute Bollinger PAPER research

`bb_paper.py` is an independent runner, disabled by `PAPER_BB_ENABLED=false`.
It does not replace or hook into the existing trader. Its read-only Dhan adapter
rejects order endpoints. It resolves this workspace's real `IDX_I` index spot
contract and validates current-day one-minute `INDEX` candles before aggregating
complete five-minute bars from 09:15 IST. Missing, duplicate, stale or incomplete
minutes fail closed; no ticks or closing fills are synthesized.

- Bands: SMA20 +/- 2 population standard deviations (`ddof=0`).
- Reversal: close above upper -> buy PE; below lower -> buy CE. Exit PE on close
  below SMA20, CE on close above SMA20.
- Breakout: close above upper -> buy CE; below lower -> buy PE. Exit CE on close
  below SMA50, PE on close above SMA50. Equality is not a trigger.
- Each setup has one separate PAPER position; opposite setups may coexist.
  Signals while holding are logged/skipped; no same-bar re-entry after exit.
  Any later outside-band close may signal again (a fresh crossing is not required).
- Existing entry windows, weekly cutoff, expiry/ITM selection, spread caps,
  lots, daily loss, loss cooldown, loss-streak and available trade-count controls
  apply to this research ledger. Fixed option stops/targets and configured base/
  promising max-hold exits remain eligible before MA exits. No pyramiding.
  These research caps are NOT a shared portfolio cap with the original trader.
- `PAPER_BB_HISTORICAL_WARMUP=true` fetches prior-session spot minutes from the
  preceding seven calendar days through the existing paced Dhan adapter. Only
  complete 375-minute sessions qualify; up to 100 closed 5m bars seed SMA20/SMA50.
  `WARMUP_HISTORICAL` never triggers trades. `WARMUP_READY` records count,
  readiness-observation times and last historical bar. Fetch/validation failures
  log `WARMUP_DEGRADED`, block entries and abort nonzero after three attempts
  (one for `--check`), while protective monitoring remains eligible.
  Current-day validated bars are tagged `LIVE_STREAM` (transport is REST polling).
  An enabled runner started before 09:20 IST warms up, then waits for the first
  completed five-minute bar while preserving protective exit checks.
  Disabling warm-up restores current-day-only readiness at 10:55/13:25.
- PAPER entries use observed executable option asks; exits use observed sell
  depth, never a theoretical underlying closing price. Entry spread caps do not
  block sells. The earlier configured end or 15:00 IST overrides the video EOD rule.
  Shutdown also requests flattening. Missing bids retain `OPEN_POSITION_UNPRICED`
  with an operator alert, entry freeze and nonzero exit; prior-day open positions
  require operator reconciliation. Active runners stop before fetching more bars
  at cutoff. Read-only checks may observe later bars as `POST_CUTOFF_OBSERVATION`,
  never as active trading or a confirmed flatten; their status is `OBSERVATION_ONLY`.
- State and JSONL events are isolated under `artifacts/<INDEX>/bb_paper/`.
  Atomic state, an OS lock and resume checks prevent duplicate positions.
  Sampled executable-bid excursions are reported separately from unobserved
  tick MFE/MAE/slippage. Fees and contract-note components remain `UNVERIFIED`;
  net P&L is null. Printed `PAPER_EXIT` gross P&L is not a broker-confirmed fill.

Read-only check (does not enable the runner or create positions):
`py -3.13 bb_paper.py --check`.
To deliberately run the separate PAPER strategy in PowerShell, set
`$env:PAPER_BB_ENABLED="true"` and run `py -3.13 bb_paper.py`.
`--max-cycles 1` bounds an enabled check; unlike `--check`, it can create PAPER
positions if valid live signals and all gates pass, then attempts flattening.
Do not restart the original worker for this module; it has no integration hook.
Synchronize Windows time first; future-dated quotes remain rejected.

### Optional BB-only shared risk and fee review

The original trader is deliberately outside this coordinator. Leave
`PAPER_BB_SHARED_RISK_ENABLED=false` unless explicitly testing all three BB runners.
Supply the same absolute `PAPER_BB_RISK_DIR` and explicit `PAPER_BB_STARTING_EQUITY`,
`PAPER_BB_GAP_BUFFER_POINTS`, `PAPER_BB_SLIPPAGE_BUFFER_POINTS`,
`PAPER_BB_ENTRY_FEE_PER_LOT`, `PAPER_BB_EXIT_FEE_PER_LOT` in each workspace.
No balance query or capital-tier override is used. Slippage is an assumed total
points-per-unit buffer, not observed tick slippage. Fees are round-trip entry plus
exit assumptions per lot, not broker-verified charges.

Initialize each trading date once with `py -3.13 bb_risk.py --init`; this does
not reset same-day halts or unresolved positions. All three BB participants must
publish within 30 seconds; even a stopped participant becomes stale. SQLite
`BEGIN IMMEDIATE` transactions reserve before local persistence. Missing, stale,
busy, mismatched, corrupt or orphaned state blocks entries, not sell monitoring.
An interrupted reservation requires explicit reconciliation, never automatic release.
No shared-risk live runtime claim is made by unit-test results.

Daily net is closed gross minus estimated fees/slippage plus executable-bid
unrealized minus estimated open fees/slippage. Reaching
`-min(5000, 0.01 * starting_equity)` latches the day's entry halt. Combined risk is
`sum(max(0, bid - stop + gap + slippage) * qty + estimated_exit_fees)` and cannot
exceed either `0.005 * equity` or the remaining daily-loss budget on reservation.
Existing stricter per-index controls and configured lots remain unchanged;
an oversized reservation is rejected, never resized upward.

Run `py -3.13 bb_review.py artifacts\SENSEX\bb_paper` (use this workspace's
index name). It excludes `checks`, counts live-evaluation/closed-trade days rather
than empty startups, and reports progress toward 20 sessions / 100 closed trades.
Optional `--reconciliation local-fees.json` accepts
`{"trades":[{"trade_id":"<report ID>","source_document":"<local reference>","fees":
{"brokerage":0,"stt":0,"exchange":0,"sebi":0,"stamp_duty":0,"gst":0}}]}`.
Enter actual allocated charges, including STT, not example zeroes. Every component
must be supplied and nonnegative; unknown/duplicate IDs fail. Operator-supplied
charges remain explicitly not independently verified. Modeled costs and
fee-reconciled PAPER net are separate; broker-confirmed net remains null because
PAPER fills are not broker fills. No fee schedule is guessed.

Research caution: reversals can repeatedly fade a strong trend; breakouts can
whipsaw in midday ranges. MA50 exits lag, and fixed risk/hold exits make this a
safety-constrained variant, not an exact video replication. Opening volatility,
afternoon reversals and expiry theta/gamma/spread changes must be evaluated
separately. Compare out-of-sample net expectancy after verified costs, not win
rate alone. No profitability claim is made.

![Python](https://img.shields.io/badge/Python-3.10+-blue.svg)
![License](https://img.shields.io/badge/License-MIT-green.svg)
![Status](https://img.shields.io/badge/Status-Development-orange.svg)

## ⚠️ Disclaimer

**This software is for educational purposes only. Trading in financial markets involves substantial risk of loss. Past performance is not indicative of future results. Use at your own risk.**

---

## 📋 Features

- **High-Frequency Scalping** - Optimized for quick entry/exit on SENSEX options
- **Async Event-Driven Architecture** - Efficient processing with asyncio queues
- **Indicator Strategy** - Combines EMA, RSI, and candle-derived session VWAP
- **Real-Time Candle Building** - Constructs OHLCV candles from tick data
- **WebSocket Market Feed** - Live streaming data via DhanHQ WebSocket
- **Risk Management** - Configurable stop-loss, targets, and trailing stops
- **Paper Trading Mode** - Test strategies without risking real money
- **Rate Limit Handling** - Spaces requests within DhanHQ v2 rate limits

## Mode 8 market-data check

Mode 8 is read-only and does not enable LIVE guards or place orders. It checks
the configured index and BSE futures in the scrip master, expiry and option
metadata, spot and futures REST quotes, futures volume, and executable option
depth for the configured quantity. Futures and option last-trade timestamps
must be at most 30 seconds old; checks can therefore fail outside active trading
even with valid credentials. Spot-quote freshness, WebSocket delivery, depth
update times, and real execution remain UNVERIFIED. Broker calls use shared REST
pacing and may wait for other processes.

## Opt-in PAPER forensic controls

PAPER LIVE DATA startup retries transient profile and instrument-master failures
up to four times with bounded backoff. An interrupted or exhausted startup exits
nonzero and logs the index, endpoint, attempt and error type without credentials.
For flat sessions, historical warm-up waits until 09:16 IST for the first
completed candle, then retries transient or invalid history up to four times.
Readiness requires valid, fresh session bars before the session deadline; an
in-flight request can still run until its HTTP timeout. Resumed open positions
skip this warm-up so protective monitoring can begin. Quotes and option chains
are fetched on demand; this runner does not initialize a WebSocket feed.

The [configuration template](.env.example) documents these optional controls:

- `PAPER_LIVE_LOSS_COOLDOWN_SECONDS=0`: any gross loss can pause all new entries
  in this index, including other strikes; persisted trade history survives resume.
  When active, entry skips log `LOSS_COOLDOWN_ACTIVE` and remaining seconds;
  protective exits continue. Separate from the existing same-contract
  `PAPER_LIVE_STOP_COOLDOWN_SECONDS`.
- `PAPER_LIVE_MAX_SPREAD_POINTS=0`: entry-only absolute spread cap. Both enabled
  point/bps caps must pass; protective sells are never spread-gated.
- Entry quote telemetry uses explicit `ALLOW`, `REJECT_INVALID_BOOK`,
  `REJECT_STALE_QUOTE`, `REJECT_SPREAD`, or `REJECT_DEPTH` decisions; no quote
  decision is used to suppress protective exits.
- `PAPER_LIVE_REQUIRE_TREND_ALIGNMENT=true`: preserves existing close/EMA9/VWAP
  alignment; toggle only for a PAPER A/B test.
- `PAPER_LIVE_PREVIOUS_BAR_BREAKOUT=false`: optional completed-bar filter; CE close
  must exceed the prior completed bar high, PE close must be below its low.
- `PAPER_LIVE_EXIT_PRIORITY=true`: default; skip chart REST requests while
  holding and suppress scale-ins so the loop prioritizes protective quotes.
  Setting it false is an explicit opt-out. Protective quotes retain freshness,
  executable-depth checks, and global pacing. This changes evaluation order, not execution quality:
  zero slippage is not guaranteed, and tick slippage is `NOT_OBSERVED` unless logged.
- `PAPER_LIVE_WEEKLY_ENTRY_CUTOFF_IST=11:00`: after this time through 11:30 IST,
  block new positions and pyramid scale-ins during the morning window for SENSEX
  options (including monthly expiry); existing positions keep their protective
  exits, and the afternoon entry window is unaffected.
- `PAPER_LIVE_ITM_STEPS=0`: ATM baseline; positive steps move CE lower / PE higher
  on available same-side strikes. Boundaries clamp, but the result must be ITM.
- `PAPER_LIVE_EXPIRY_ITM_STEPS=0`: optional expiry-day ITM steps; `0` keeps the
  normal `PAPER_LIVE_ITM_STEPS`.
- `PAPER_LIVE_SKIP_EXPIRY_DAY=false`: when enabled, blocks new entries for the
  active expiry day; protective exits continue.

### VIX and market-regime telemetry

PAPER LIVE DATA observes India VIX on a background timer at 60-second intervals
through the shared paced Dhan REST client. Quotes older than 180 seconds are
tagged `STALE`; missing or invalid values remain `ERROR` with no fallback value.
The default `VIX_FILTER_ENABLED=false` and `REGIME_FILTER_ENABLED=false` preserve
entries while recording `ALLOW` or `WOULD_BLOCK:<reason>`. VIX bands are 11.5,
18 and 22, with a 15% day-open spike threshold. Complete five-minute bars produce
20th-percentile ATR/BB-width compression and a 0.5-ATR EMA9/VWAP extension
diagnostic. These checks apply only to new entries; protective exits and session
flattening do not consult the regime guard.

### Put-call ratio (PCR) telemetry

PAPER LIVE DATA observes near-ATM open-interest PCR in a background thread every
60 seconds, using the shared paced Dhan REST client. NIFTY and BANKNIFTY use ATM
plus/minus 5 strikes; SENSEX uses ATM plus/minus 6. `PCR_FILTER_ENABLED=false` keeps entry behavior
unchanged and records `pcr_decision=ALLOW_SHADOW` plus the observer verdict in
`pcr_shadow_decision`, with observed PCR,
15-minute delta, age, status, and strike window. Decisions are recorded as
`ALLOW_SHADOW` plus `pcr_shadow_decision` (`WOULD_BLOCK_BEARISH_CE`,
`WOULD_BLOCK_OVERBOUGHT_CE`, `WOULD_BLOCK_BULLISH_PE`,
`WOULD_BLOCK_OVERSOLD_PE`, `NEUTRAL_PRICE_ACTION`, or `UNAVAILABLE_<STATUS>`).
The 15-minute delta remains
unavailable until enough observations exist. Data older than 180 seconds is
`STALE`; missing, rate-limited, or invalid data never gets a fallback value.

The optional directional gate can be enabled for PAPER entries with
`PCR_FILTER_ENABLED=true`. It uses near-ATM OI PCR and its 15-minute delta:
CE entries are flagged below 0.85 or above 1.50 when delta is below -0.05; PE
entries are flagged above 1.15 or below 0.65 when delta is above +0.05. The
0.90 through 1.05 neutral range allows. `PCR_FAIL_CLOSED_ON_UNAVAILABLE=true`
blocks optional PCR-gated entries when data is stale, rate-limited, disabled, or
in error; setting it false records `NO_BLOCK_STALE`. PCR only gates new entries;
protective exits and session flattening do not consult it. A missing signal is
recorded as `NO_SIGNAL`.

Paper entries and exits record the broker-listed contract's DTE, expiry-day flag,
weekday, and observed entry indicators. Missing historical expiry context is
`NOT_OBSERVED`. Each index process has a transient-data circuit breaker; while
open it skips non-protective data requests, but protective option quotes remain eligible.
After three exhausted transport cycles it opens for 15 seconds, doubling to a
60-second cap with jitter on failed recovery probes. A half-open probe replaces
the HTTP session. A successful option quote does not reset the data circuit.
Protective quotes still share account-wide REST pacing and can wait for an
in-flight request; the circuit does not guarantee non-blocking exits.

Existing stops, `MAX_DAILY_LOSS`, consecutive-loss/daily-trade limits, expiry-day
controls and entry windows remain intact. Caps apply per workspace/index, not
account-wide. New entries record actual close/EMA9/VWAP/RSI and control settings;
missing historical observations are not backfilled. PAPER-only candidates include
cooldown 600/900 seconds, loss streak limit 2 and windows
`09:25-11:30,13:30-14:20`; compare one change at a time against the unchanged
baseline across multiple out-of-sample days, including skipped winners and
estimated fees. ITM/spread filters are not proven profitability fixes.
No actual `.env`, live guards or workers are changed automatically. The test
bootstrap disables real credential loading before collection.

Use BANKNIFTY's unified reporter for loss diagnoses and cross-index comparisons.
LTT age is not HTTP latency; missing matched error timelines and broker fees are
`UNVERIFIED`, and absent ticks/MFE/MAE remain `NOT_OBSERVED`. No profit guarantee.

## 🏗️ Architecture

```
┌─────────────────┐    ┌─────────────────┐    ┌─────────────────┐
│  Market Feed    │───▶│  Candle Builder │───▶│  Alpha Engine   │
│  (Producer)     │    │  (Aggregator)   │    │  (Strategy)     │
└─────────────────┘    └─────────────────┘    └─────────────────┘
                                                       │
                                                       ▼
┌─────────────────┐    ┌─────────────────┐    ┌─────────────────┐
│  Position Mgr   │◀───│  Order Manager  │◀───│  Signal Queue   │
│  (Risk)         │    │  (Executor)     │    │  (Consumer)     │
└─────────────────┘    └─────────────────┘    └─────────────────┘
```

## 📁 Project Structure

```
dhan-trader-bot/
├── main.py           # Core orchestrator and trading engine
├── auth.py           # OAuth authentication (run: python auth.py)
├── strategy.py       # Dual momentum scalping strategy
├── indicators.py     # Technical indicators (EMA, RSI, VWAP, ATR)
├── candle_builder.py # Real-time OHLCV candle construction
├── order_manager.py  # Order execution and position management
├── market_feed.py    # DhanHQ WebSocket market data handler
├── config.py         # Configuration and environment settings
├── models.py         # Data models and structures
├── utils.py          # Helper utilities and logging
└── requirements.txt  # Python dependencies
```

## 🚀 Quick Start

### Prerequisites

- Python 3.10 or higher
- DhanHQ trading account with API access
- TA-Lib C library (for technical indicators)

### 1. Clone the Repository

```bash
git clone https://github.com/vishwamartur/dhan-trader-bot.git
cd dhan-trader-bot
```

### 2. Install TA-Lib C Library

**Windows:**
Download and install from [TA-Lib Windows](https://github.com/mrjbq7/ta-lib#windows)

**macOS:**
```bash
brew install ta-lib
```

**Linux (Ubuntu/Debian):**
```bash
sudo apt-get install ta-lib
# Or build from source:
wget http://prdownloads.sourceforge.net/ta-lib/ta-lib-0.4.0-src.tar.gz
tar -xzf ta-lib-0.4.0-src.tar.gz
cd ta-lib/
./configure --prefix=/usr
make
sudo make install
```

### 3. Install Python Dependencies

```bash
pip install -r requirements.txt
```

### 4. Authenticate with Dhan

**Option A: Easy OAuth Login (Recommended)**

```bash
python auth.py
```

This opens your browser for Dhan login. After authentication, your token is saved automatically.

```bash
# Check authentication status
python auth.py --status

# Logout (remove saved token)
python auth.py --logout
```

**Option B: Environment Variables**

Set environment variables if you prefer manual configuration:

```bash
# Linux/macOS
export DHAN_CLIENT_ID="your_client_id"
export DHAN_ACCESS_TOKEN="your_access_token"

# Windows (PowerShell)
$env:DHAN_CLIENT_ID="your_client_id"
$env:DHAN_ACCESS_TOKEN="your_access_token"
```

Or create a `.env` file:
```
DHAN_CLIENT_ID=your_client_id
DHAN_ACCESS_TOKEN=your_access_token
```

### 5. Run the Bot

**Paper Trading Mode (Recommended for Testing):**
```bash
python main.py
```

**Live Dhan data with simulated orders:**
```powershell
python paper_live.py
```

This separate paper-only runner uses completed SENSEX futures candles on
`BSE_FNO` for EMA/RSI and candle-derived session VWAP, and simulates SENSEX option
entries and exits using the displayed ask and bid depth. It never submits
broker orders. It requires a Dhan data subscription and valid credentials, and
runs until **15:00 IST every trading day**, or the configured trading end time
if earlier; use `--duration-minutes 5` for a bounded run. New entries are blocked
at and after 15:00, including when a quote request crosses the cutoff. At cutoff,
any open simulated position is force-exited using a verified sell-side quote
and recorded as `DAILY_CUTOFF`. Unavailable/stale quotes or insufficient depth
leave the position explicitly unpriced, never falsely closed. Request latency
can delay the exit; the system cannot guarantee an execution exactly at 15:00
or retroactively close a position. This hard cutoff applies only to PAPER LIVE
DATA (menu 6/7), not mock PAPER or LIVE.
The futures-based strategy is different from the index strategy.
It rejects incomplete session history, stale last-trade timestamps, and
insufficient displayed liquidity.

Option expiry selection uses Dhan's current SENSEX expiry list rather than a
hard-coded weekday, so broker-provided holiday adjustments are honored. SENSEX
weekly expiries are typically Thursdays, but the broker expiry list is
authoritative. Index IDs resolve from `IDX_I`; options and futures use
`BSE_FNO`. The selected option contract's lot units, tick size, expiry, strike
and CE/PE type are read from the instrument master. Contract metadata, not a
fixed setting, determines lot size.

Session reports are written under `artifacts/<INDEX_SYMBOL>/`. They include losing as well as winning trades
and gross simulated P&L. Quote depth update times, broker fills, brokerage,
taxes and additional slippage are `NOT_OBSERVED`; live quote validity and net
profitability remain `UNVERIFIED`. A position that cannot be priced at shutdown remains
open in the report rather than being assigned a fabricated exit. Resume such a
same-day session by starting the runner again. It restores the day's report,
open position, and realized loss limit. It waits until 09:15 IST if started
before the open, and rejects weekends or starts at/after the earlier of
15:00 IST and the configured close.
The runner does not know the exchange holiday calendar: missing or stale data
blocks entries. An OS lock prevents concurrent new runners. On Windows, the
runner also checks for older paper processes before recovering their reports;
if a process is active or cannot be inspected, recovery is blocked. Avoid
starting older versions concurrently: they do not participate in the lock.
Recovery preserves the existing report and records its previous status and
owner in `recovery_history`. Previous-day unpriced positions or multiple
same-day reports require manual reconciliation; they are never silently
discarded.

Entry filters apply only to `PAPER LIVE DATA` and do not affect protective exits:

```text
PAPER_LIVE_STOP_COOLDOWN_SECONDS=0
PAPER_LIVE_MAX_CONSECUTIVE_LOSSES=0
PAPER_LIVE_MAX_SPREAD_BPS=0
PAPER_LIVE_ENTRY_START_TIME=
PAPER_LIVE_ENTRY_END_TIME=
PAPER_LIVE_TRADING_WINDOWS=09:25-11:30,13:30-14:20
PAPER_LIVE_MAX_TRADES_PER_DAY=0
PAPER_LIVE_EXPIRY_DAY_MODE=same
PAPER_LIVE_EXPIRY_DAY_MAX_SPREAD_BPS=0
```

`PAPER_LIVE_TRADING_WINDOWS` (default `09:25-11:30,13:30-14:20`) is a
comma-separated list of IST (`Asia/Kolkata`) `HH:MM-HH:MM` windows, each start
inclusive and end exclusive, ascending and non-overlapping. New entries are
allowed only inside a window, so the default skips pre-09:25 opening noise,
the 11:30-13:30 lull (including the 11:45-13:15 midday consolidation, where
breakout signals tend to chop and stop out) and entries at or after 14:20. The
check runs before any expiry-list, option-chain or quote request, so blocked
periods spend no DhanHQ rate-limit budget, and a single notice is printed per
blocked period. It only gates entries: open positions keep evaluating stop,
target, step trail, max hold and the 15:00 cutoff. An empty or malformed
value fails at startup rather than allowing unrestricted entries.
Pause notices show the effective windows after start/end overrides and the
session cutoff, and the next eligible opening (not just the next raw window).
`PAPER exit:` prints the completed trade's gross P&L on screen; fees remain unverified.

`PAPER_LIVE_ENTRY_START_TIME` / `PAPER_LIVE_ENTRY_END_TIME`, when set, further
narrow these windows. The unused `NO_TRADE_MIDDAY_START`/`END` settings do not
gate entries; use `PAPER_LIVE_TRADING_WINDOWS`.

Configured windows are intersected with these hard limits: they may narrow
but never widen them. A valid configuration with no overlap blocks all entries.

The default `MAX_POSITION_HOLD_MINUTES=20` and
`PAPER_LIVE_PROMISING_HOLD_MAX_SECONDS=2400` allow a promising position to
extend beyond 20 minutes, up to 40 minutes, only while each observed executable
bid is strictly above entry. At or below entry after the base hold, or at the
40-minute ceiling, the next valid quote triggers `MAX_HOLD`. Stop, target and
trailing exits remain active. Set the extension to `0` to disable it; other
nonzero values must be at least the base hold and at most 2400 seconds.
An 11:20 entry has its base checkpoint at 11:40 and ceiling at 12:00. Quotes
are polled, not continuous; missing/rejected data can delay an exit.
Existing environment values override the new hold defaults and are not changed
automatically. In particular, an existing extension value of `0` disables it.
These settings do not guarantee profitability.
The configured session end may be earlier, but never later than 15:00 IST.
At the deadline the runner attempts to price and close any open paper position;
an unavailable valid quote can prevent a simulated close and is reported.

Zero disables each numeric filter. `PAPER_LIVE_MAX_TRADES_PER_DAY` counts
saved trades whose entry is on the current IST date. `PAPER_LIVE_EXPIRY_DAY_MODE`
applies when the nearest broker-listed option expiry is today: `same` trades the
expiring contract, `next_expiry` trades the next listed expiry (lot size is read
from that contract's Scrip Master row), and `skip` blocks new entries. Exits of
open positions are unaffected. `PAPER_LIVE_EXPIRY_DAY_MAX_SPREAD_BPS` replaces
the entry spread cap on such days (0 keeps `PAPER_LIVE_MAX_SPREAD_BPS`); it applies
in every expiry-day mode. While a position is open, exits are polled every
2 seconds (Market Quote limit is 1 request/second); otherwise every 5 seconds. The cooldown applies to the same contract
after a stop; the consecutive gross-loss cap stops further entries for the
session once reached. Both use the saved trade history after resume. Spread
is measured in basis points of the best-bid/ask midpoint, using the current
quote; entry requires sufficient displayed ask depth. The optional IST times
must be `HH:MM`: the start is inclusive and the end exclusive. Invalid values
fail at startup. Existing 30-second last-trade-age and depth checks still
apply to entries and exits; last-trade age does not establish book freshness.
New trades record the observed best bid, best ask, spread and local quote
observation time and entry-filter settings; these are not exchange depth-update
timestamps.

### PAPER LIVE DATA step trail

`PAPER_LIVE_STEP_TRAIL_ENABLED=true` (default) enables the option-premium trail
only in menu 6/7. Once the verified option bid reaches entry +20 points, the
stop activates 5 points behind the observed favorable high-water mark and
ratchets upward only; it never widens. The target (+25) and initial stop (-15),
30-minute hold,
15:00 IST cutoff, quantity, and all quote-validity/depth checks remain in force.
No new market-data requests or scaling into positions are added.

The cutoff/forced exit, initial stop, target, and max-hold checks retain their
existing priority; otherwise a bid at/below the active floor exits with reason
`TRAILING_STOP`. A jump straight to the target exits as `TARGET`, not as a trail
step. A gap through the floor exits at the verified executable bid, **not** at
a fabricated floor price. Quote sampling/request latency can miss intratick
peaks and delay exits; no locked-in profit or exact fill is guaranteed.

Peak bid and floor are saved in the position's `step_trail` and survive resume.
Legacy open positions without trail history begin tracking at the next valid
quote; no historical peak is assumed. Set `PAPER_LIVE_STEP_TRAIL_ENABLED=false`
to stop new arming/ratcheting. Any already-persisted floor remains enforceable
so disabling the feature cannot loosen an existing stop. The unrelated main
bot's `TRAILING_STOP_ENABLED` setting is not used by this rule.

`PAPER_STEP_TRAIL` JSON events log `TRAIL_ARMED`, `TRAIL_STEPPED`, and
`TRAILING_STOP`, with security ID, side, quantity, IST timestamp, entry price,
observed peak bid, trigger bid, floor, and current gain in option points.
`exit_price` is null for arm/step events and the actual simulated bid fill
for trail exits. Closed trades retain that state and `net_pnl=null`; fees
are still not modeled.

LTT and spread rejections produce `PAPER_QUOTE_REJECTED` JSON warnings in the
console and application log (`logs/trading.log` by default, overridable with
`LOG_FILE`). Records include the security ID, order/option side and strike
when known, observed LTT, IST reference time, signed LTT age, future delta,
displayed bid/ask, spread in points/bps, and applicable limits. Missing data
is labeled `MISSING`/`NOT_OBSERVED`; uncomputable or malformed values are
`UNVERIFIED`, not guessed. Only selected fields are logged, never full API
responses or credentials.

Repeated rejections for the same security ID, order side and reason are logged
at most once per 60 seconds; the next emitted record counts suppressed repeats.
All rejected quotes still fail validation, including exit quotes with invalid
LTTs. The spread cap remains entry-only. No extra API calls are made. Tests
redirect the application log to a temporary file before importing the bot.
Already-running processes will retain their old logging until a later restart;
editing these files does not hot-reload or restart them.

An optional entry-state filter is disabled by default:

```text
PAPER_LIVE_REQUIRE_SIGNAL_TRANSITION=false
```

With the transition gate on, a new entry requires the signal state of the
latest completed candle to differ from the previous completed candle's state,
suppressing repeated entries while an already-established state persists.
This filter does not change indicator or exit math. Stop-loss, target, trail
activation, and trail distance are configurable as option-premium points with
`STOP_LOSS_POINTS=15`, `TARGET_POINTS=25`,
`TRAILING_STOP_ACTIVATION_POINTS=20`, and
`TRAILING_STOP_DISTANCE_POINTS=5`. The main option manager uses the same
premium-only risk rules.

The runner spaces quote, historical-data and option-chain requests and retries
`RL001` with backoff; it caches the expiry list, not executable quotes. These
limits are process-local, not account-wide: other clients can still exhaust
the shared quota. No fees or additional slippage are assumed. These controls
do not establish profitability, and changing them requires restarting the
paper runner after its current session is safely stopped or finished.

### DhanHQ v2 instrument and API mapping

The [DhanHQ v2 instrument guide](https://docs.dhanhq.co/api/v2/instruments)
identifies `SEM_LOT_UNITS`/`LOT_SIZE`, `SEM_TICK_SIZE`/`TICK_SIZE`,
`SEM_EXPIRY_DATE`/`SM_EXPIRY_DATE`, `SEM_STRIKE_PRICE`/`STRIKE_PRICE`, and
`SEM_OPTION_TYPE`/`OPTION_TYPE` as contract metadata. The [v2 Annexure](https://docs.dhanhq.co/api/v2/annexure)
maps `IDX_I` to index values and `BSE_FNO` to BSE futures and options. The
[Option Chain API](https://docs.dhanhq.co/api/v2/option-chain) supplies the
active expiry's option security IDs; selected IDs are checked against the
instrument master before a paper position is created.

The [v2 rate limits](https://docs.dhanhq.co/api/v2/rate-limits) are respected:
Data APIs at most 5 requests/second and 100,000/day, Market Quote at most 1
request/second, Option Chain at most 1 request per 3 seconds per
underlying and 10 unique scrips per 8 seconds, and Order APIs at most
10 requests/second. `RL001` is retried with backoff. These local throttles do
not coordinate other clients using the same account.

**Live order accounting (offline-tested only; live execution UNVERIFIED):**
`MAX_ORDERS_PER_SECOND` is clamped to at most 10. Each live order carries a
unique `correlationId`; an unacknowledged placement is looked up via
`GET /v2/orders/external/{correlationId}` before it is treated as absent.
Order state is reconciled through `GET /v2/orders/{orderId}` (`orderStatus`,
`filledQty`, `remainingQuantity`, `averageTradedPrice`) and fills through
`GET /v2/trades/{orderId}` (`ORDER_RECONCILE_ATTEMPTS` polls,
`ORDER_RECONCILE_INTERVAL_SECONDS` apart). Positions open and close only on
confirmed fill quantity/price; an unfilled entry is cancelled. An exit stays
`PENDING_EXIT` until confirmed, is reconciled instead of re-sent, and keeps
any unfilled quantity open after rejection, cancellation, or a partial fill.
Unresolved orders block new entries. Option exits run only on the option
contract's own ticks, never on index/futures ticks. Order placement itself is
never auto-retried, to avoid duplicate orders.

`python live_order_check.py` prints a read-only Stage A plan: the next-expiry
deep-OTM SENSEX CE (at least 3% OTM), its Scrip Master lot size, and a limit
price of half the bid. Only with `--confirm`, during market hours and after
explicit operator approval, does it place exactly one 1-lot `BUY` `LIMIT`
`INTRADAY` order with a unique `correlationId`. It then polls
`GET /v2/orders/{id}` and `/v2/orders/external/{correlationId}`, cancels the
order, and verifies `CANCELLED` and flat positions. It never edits `.env`, so
all LIVE guards stay false. A log is saved to
`artifacts/SENSEX/live_order_check_*.json`.

**Live Trading Mode (not validated; do not use):**
```bash
python main.py --live
```

`--live` requests live mode, but real order execution remains blocked until every
fail-closed `.env` guard and valid credential check passes.

**Test API Connection:**
```bash
python main.py --test-connection
```

## ⚙️ Configuration

### Windows launcher

Run `run_trader_SENSEX.bat` and select **6. PAPER LIVE DATA** for the Dhan-data
simulation. Its hard cutoff is 15:00 IST (or `TRADING_END_TIME` if earlier); keep the
window open and the computer awake. Other menu choices run the original mock
paper flow, paper wind-down, live mode, API connection test, or test suite.

`TRADING_END_TIME` can shorten the session but cannot extend it past 15:00 IST,
even when an existing environment still says `15:30`. Entries are checked
again after fetching their quote. The paper-live runner attempts square-off
at its deadline and records `DAILY_CUTOFF` exits at 15:00 IST or
`SESSION_CUTOFF` exits at an earlier configured close, using actual valid quote
depth and execution time, never a backdated fill. Unavailable or stale quotes
leave an explicit `OPEN_POSITION_UNPRICED` report rather than a fabricated
closure, and the runner exits nonzero so operators can reconcile it.
Network delays can delay square-off; an exact fill time is not
guaranteed. The original paper flow has a dedicated cutoff timer, independent
of its minute heartbeat, and allows closing sells even after its daily entry
loss limit. Live-order guards are unchanged.

Run `paper_status.bat` to display the PIDs, status and start time of verified
paper-live processes for this workspace. It does not start or stop them.
`UNKNOWN` means a process could not be identified reliably, including an
older invocation using a relative script path.

Live mode still requires the explicit `LIVE` confirmation and all fail-closed
environment guards. The launcher never enables live guards automatically.

Select **8. LIVE READINESS CHECK** for a read-only validation of credentials,
profile match, funds and order-list API access, instrument master, and a
futures quote. It never places, modifies, or cancels orders and never changes
any guard. Real order placement, live WebSocket feed stability, and
order-guard behavior under real executions remain `UNVERIFIED` until a human
deliberately enables every `.env` guard and authorizes a real order; this
check cannot and does not certify profitability.

Select **7. Restart PAPER LIVE DATA** and type `RESTART` to force-stop verified
runners for this script and resume the saved same-day paper report. From CMD
in the project directory, the equivalent is:

```cmd
.venv\Scripts\python.exe -u "%CD%\paper_live.py" --restart
```

Restart is Windows-only and forceful: the old process cannot finalize its
session. The last saved report and any simulated open position are preserved
and recovered; an interrupted update may not have reached the report. Restart
refuses to stop runners whose absolute script path cannot be verified, including
older relative-path invocations. Stop those with Ctrl+C in their own window.
It does not delete reports or enable live orders.

Paper-live market-data errors include the request category (`data`, `chain`,
or `quote`), HTTP status when available, and a validated broker error code.
Empty/non-JSON responses are rejected, never used as prices. Temporary
HTTP 408/429/5xx failures and malformed successful responses get at most three
attempts with backoff; HTTP 401/403 errors identify token/access checks instead
of being retried within the request. Response bodies and credentials are not
printed. Persistent broker or network failures still require restoring access;
the runner does not substitute mock prices or relax execution checks.
For DH-906, Dhan's message can have different meanings. For a confirmed invalid
market-data token during a session, the runner attempts non-interactive PIN/TOTP
login, verifies the profile, and resumes with the refreshed data client without
closing an open paper position. Failed recovery pauses polling without resending
the rejected token; one safe operator notice is printed. Automated attempts are
at least 65 seconds apart, including failed attempts and startup.
Unpriced open positions remain preserved for recovery. Other DH-906 failures stop with a
safe reason; check the Data API subscription, exchange segment and requested
instrument with Dhan. No mock prices or real orders are used.

### Runtime modes via `.env`

Copy `.env.example` to `.env` for local configuration. `.env` is ignored by Git.
Environment variables take precedence over saved authentication values.

```powershell
Copy-Item .env.example .env
```

Supported execution modes:

- `TRADING_MODE=PAPER` - uses the existing mock feed and simulated order flow.
- `TRADING_MODE=PAPER_END` - disables new entries, optionally closes/open settles paper
  positions, flushes only the active candle state, and writes a structured paper summary.
- `TRADING_MODE=LIVE` - fail-closed live mode. It is blocked unless every live guard is
  explicitly enabled.

The safe `.env.example` defaults are:

```text
TRADING_MODE=PAPER
PAPER_TRADING=true
LIVE_TRADING_MODE=false
ALLOW_LIVE_ORDERS=false
LIVE_FEED_VALIDATED=false
LIVE_ORDER_GUARD_VALIDATED=false
FEED_MODE=PAPER
```

Live mode additionally requires:

```text
LIVE_TRADING_MODE=true
ALLOW_LIVE_ORDERS=true
LIVE_FEED_VALIDATED=true
LIVE_ORDER_GUARD_VALIDATED=true
FEED_MODE=LIVE
WS_SUBSCRIPTION_MODE=LIVE
```

and a valid `DHAN_CLIENT_ID` and `DHAN_ACCESS_TOKEN`.

### Opt-in paper profit-only pyramiding

Pyramiding is disabled by default. When enabled, PAPER mode may add at most
`PAPER_LIVE_PYRAMID_MAX_LEGS - 1` scale-in leg. A scale-in is blocked unless
the executable bid is above the current blended tranche average by the configured
minimum profit plus an estimated fee cushion. It is blocked during midday chop,
after `PAPER_LIVE_PYRAMID_CUTOFF_TIME_IST`, and whenever protective exit
evaluation has set `EXIT_PENDING`. Protective exits remain independent and win
over pending scale-ins. The stop is ratcheted only upward, never widened.
Entry windows, the session deadline and these cutoff gates are rechecked after
the quote arrives; a delayed quote cannot authorize a now-ineligible scale-in.

Pyramid telemetry is stored in the paper report as tranche state, quantity,
blended average, and `NOT_OBSERVED` scale-in fill/slippage markers. Broker
confirmation and actual incremental fees remain `UNVERIFIED`.

### Shared Dhan REST request gate

All three projects use the same `dhan_rate_limiter.py` protocol. By default,
`%USERPROFILE%\.dhan_trader_bot` contains `dhan_api.lock` and
`dhan_rate_state.json`. Optional `DHAN_SHARED_LOCK_DIR=` in `.env.example` is
blank by default; an override must be the same absolute directory for every bot
under the same Windows user. No credentials or account IDs are stored there.

Missing or corrupt pacing state blocks requests. For first use, or after an
operator has reconciled missing state and stopped uncoordinated Dhan clients,
initialize it once from any one workspace, using that workspace's configured
shared directory:

```powershell
.\.venv\Scripts\python.exe -c "import config; from dhan_rate_limiter import initialize_shared_rate_state; initialize_shared_rate_state(); print('Shared pacing state initialized')"
```

Initialization takes the shared lock and starts conservative pacing intervals;
it sends no requests and refuses to overwrite an existing file, including a
corrupt one. Investigate existing invalid state rather than silently resetting
it. This lock cannot coordinate clients using a different directory.

An OS file lock (`msvcrt.locking` on Windows, `flock` on POSIX) covers each
complete HTTP request/response, but is released while waiting for a pacing slot.
Callers reacquire the gate and recheck the slot before sending; retry backoff
also occurs outside the lock, and each retry reacquires the gate. Atomic shared
timestamps enforce at least 1.15s for all `marketfeed/*`, 0.25s for `charts/*`,
and 0.15s for `orders*`. Option-chain requests, including expiry lists, are
spaced at least 3.15s per segment and underlying regardless of expiry, and all
option-chain calls are spaced at least 0.81s globally. Requests without a
recognizable underlying use a conservative shared 3.15s fallback. Other REST
calls use 0.15s. Every participating process must run the updated limiter.
Intervals are conservatively measured from completion; slow responses cannot
shorten spacing. Corrupt/unwritable state blocks requests instead of disabling
the gate. Monotonic time is used, with epoch fallback after a clock reset.
This serialized gate does not provide strict exit priority; an in-flight HTTP
request may still delay another index. It cannot
coordinate external clients or different lock directories; account-wide ceilings
across those clients are unverified.

SDK clients, paper-data transports, authentication REST, and instrument-master
downloads share the gate. WebSocket traffic is not REST and is unchanged.
Read-only SDK requests recover connection resets/10054, connection errors,
protocol errors and timeouts by closing the old session and creating a fresh
one, with at most two retries and 0.5s/1.5s backoff plus up to 0.1s jitter.
Each retry is paced under the same lock. Adapter retries and API redirects are
disabled. HTTP 400/auth errors are not transport retries; existing controlled
token recovery and the 65-second login cooldown remain in effect. HTTP 429/5xx
retain their existing bounded application backoff through the shared gate.

Order writes and token-generation/renewal are never automatically replayed after
an ambiguous connection failure: reconciliation or controlled login is required.
PAPER mode, simulated fills, and all LIVE guards remain unchanged. Existing
workers must load this code before they participate; no workers are restarted
automatically. Live broker recovery and account-wide performance remain
`UNVERIFIED` until observed with paper-only live data.

### Token lifecycle

Menu option 9 runs the BANKNIFTY workspace's `scripts\validate_token.py` for
all three workspaces. It requires PAPER guards and matching shared lock
directories before any refresh. It serializes option-9 authentication attempts,
atomically updates each local token and the account-scoped shared state, and
checks profiles, funds, master contracts and option chains. Shared state contains
an access token and must be protected as a credential. Other authentication
paths do not use this lock. The last successful shared token takes precedence over
a differing local token; after rejection, a newly updated local token may be
verified and adopted. Rejected renewal requires waiting at least 65 seconds
before retrying PIN/TOTP generation. The check does not verify quote freshness
or place orders, and cannot update the shell that launched the menu.

The authentication module supports:

- JWT `exp` and explicit `expiryTime` introspection.
- Active-token renewal through `GET /v2/RenewToken`.
- Explicit expired-token rejection instead of unsafe renewal retries.
- Bounded transient retries for transport, `429`, and `5xx` failures.
- TOTP access-token generation through `POST /app/generateAccessToken` with
  Dhan's required query parameters. These include credentials and must not be logged.
- Profile verification through `GET /v2/profile`, requiring a matching client ID.
- Process-wide single-flight token caching and login/renewal locking.
- A monotonic minimum 65-second gap between token-generation/renewal attempts,
  including failed attempts; fast data retries never bypass this cooldown.
- Atomic `.dhan_token.json` persistence.
- Optional atomic `DHAN_ACCESS_TOKEN` update in `.env` when
  `DHAN_PERSIST_TOKEN_TO_ENV=true`; duplicate assignments are collapsed.

Renewed credentials are stored atomically in `.dhan_token.json`. This file and
`.env` are git-ignored. Live CLI preflight checks token lifecycle only after all
live mode guards pass.

Live token operations do not change `TRADING_MODE`, live order authorization,
feed validation, or order-guard validation.
`ensure_access_token(allow_fresh_totp=True)` can generate a token when one is
missing and credentials are configured; the default does not generate one.

If Dhan rejects the token at `paper_live.py` startup, the paper runner
automatically generates, verifies, and saves a fresh token when `DHAN_PIN` and
either `DHAN_TOTP_SECRET` or a current `DHAN_TOTP_CODE` are configured. Network,
rate-limit, and server failures use the existing startup retry window.
The paper runner never prompts for PIN/TOTP, including from the batch launcher.
A successful login is saved and the paper session continues without restarting.
Missing or rejected login credentials produce safe operator instructions.
A genuinely expired token needs a fresh login; `--renew` cannot
revive it. This recovery never places orders.
Profile responses reporting an invalid or expired token, including HTTP 400,
also trigger this recovery. Other profile failures show a safe HTTP status and
recognized error code; they do not bypass verification or expose response bodies.

During a paper session, HTTP 401, HTTP 400/403 with `DH-901`, or confirmed
invalid/expired-token `DH-906` responses trigger at most one controlled recovery
and retry with a different token. If recovery is unavailable, polling pauses:
`Access token expired/rejected - update DHAN_ACCESS_TOKEN in .env or wait for 65s auto-login cooldown`.
Recovery first reuses memory/disk credentials or a manually updated local
`.env`; automated generation shares the 65-second startup/renewal cooldown.
The lock and cooldown are per process, not shared across independent bots.
Market-feed POST requests use the SDK's `access-token`, `client-id`, and
`Content-Type: application/json` headers with JSON instrument payloads.

For unattended recovery, configure `DHAN_PIN` and the authenticator's Base32
`DHAN_TOTP_SECRET` locally. The secret generates a fresh code on every attempt
and takes precedence over a stale `DHAN_TOTP_CODE`; leave the latter empty.
An explicitly entered current code overrides both. Valid Dhan credentials and
TOTP setup remain required; authentication cannot be bypassed.

`LIVE_FEED_VALIDATED` and `LIVE_ORDER_GUARD_VALIDATED` must represent real operator
verification, not placeholders. Live LTT decoding, volume semantics, Dhan Scrip Master
IDs, WebSocket behavior, reconnect behavior, and queue-overflow behavior remain
`UNVERIFIED` or `NOT_OBSERVED` until proven.

PAPER_END settings:

```text
PAPER_END_FLATTEN_POSITIONS=true
PAPER_END_FINALIZE_METRICS=true
PAPER_END_SAVE_SUMMARY=true
PAPER_END_SUMMARY_PATH=artifacts/paper_end_summary.json
TRADING_START_TIME=09:15
TRADING_END_TIME=15:00
```

PAPER_END summaries contain modeled paper P&L only. Fees and slippage are marked
`NOT_OBSERVED` unless measured locally. No live orders are routed in PAPER_END.

CLI overrides still cannot bypass live guards:

```powershell
python main.py --paper
python main.py --paper-end
python main.py --live
```

Edit `config.py` to customize:

| Parameter | Default | Description |
|-----------|---------|-------------|
| `PAPER_TRADING` | `True` | Enable/disable paper trading |
| `INDEX_SYMBOL` | `SENSEX` | Underlying resolved from Dhan's instrument master |
| `INDEX_EXCHANGE_SEGMENT` | `IDX_I` | Index segment |
| `OPTION_EXCHANGE_SEGMENT` | `BSE_FNO` | SENSEX options segment |
| `FUTURES_EXCHANGE_SEGMENT` | `BSE_FNO` | SENSEX futures reference segment |
| `STRIKE_INTERVAL` | `100` | Main bot ATM strike rounding; option contract metadata remains authoritative |
| `NUM_LOTS` | `2` | Number of lots per trade |
| `STOP_LOSS_POINTS` | `15.0` | Stop loss in option-premium points |
| `TARGET_POINTS` | `25.0` | Target in option-premium points |
| `TRAILING_STOP_ACTIVATION_POINTS` | `20.0` | Option-premium favorable move to activate trailing |
| `TRAILING_STOP_DISTANCE_POINTS` | `5.0` | Option-premium distance behind high-water mark |
| `MAX_DAILY_LOSS` | `5000.0` | Maximum daily loss (INR) |
| `CANDLE_TIMEFRAME_SECONDS` | `60` | Candle period (1 min) |
| `EMA_PERIOD` | `9` | EMA indicator period |
| `RSI_PERIOD` | `14` | RSI indicator period |

## 📊 Strategy Overview

The bot uses these indicators:

1. **EMA Position** - Close above/below the 9-period EMA
2. **RSI Filter** - RSI > 60 for longs, RSI < 40 for shorts
3. **Session VWAP Position** - Close above/below candle-derived session VWAP

### Entry Conditions

| Signal | Conditions |
|--------|------------|
| **LONG** | Close > EMA(9), close > session VWAP, RSI > 60 |
| **SHORT** | Close < EMA(9), close < session VWAP, RSI < 40 |

Only completed candles enter indicators. Session VWAP is computed from candle
typical prices and explicitly incremental observed volumes; it is an estimate,
not trade-by-trade VWAP. It resets by IST date and retains session totals even
after the 100-candle history rolls over. Missing or unverified volume, an
observed missing candle, or a start after the 09:15 candle makes session VWAP
unavailable, blocking signals for that session. Missing candles are reported
and skipped; no synthetic replacement or historical recovery is performed.

PAPER currently uses a random mock feed: its ticks and volumes are synthetic,
not evidence of Dhan data quality or real fills. Live parser input must have a
timezone-aware exchange time or epoch, a matching subscription, and a fresh,
positive LTP. DhanHQ 2.2.0 converts its LTT to a time-only string, so those SDK
messages are rejected rather than assigned a guessed date. SDK volume
semantics and the configured instrument identity remain unverified; live
volume is therefore not used as verified incremental volume. The existing
SDK feed loop and reconnect behavior have not been validated; do not enable
LIVE trading.

### Exit Conditions

- **Stop Loss** - Fixed points below entry
- **Target** - Fixed points above entry
- **Trailing Stop** - Dynamic stop adjustment as price moves favorably

## 🔒 Risk Management

- Maximum 1 position at a time
- Fixed stop-loss and target levels
- Daily loss limit enforcement
- Rate limit compliance (10 order API requests/second; data/quote/option-chain requests are separately throttled)
- Graceful shutdown with position closing

## 📝 Logging

Logs are written to `logs/trading.log` with the following format:
```
2024-01-21 09:30:15 | INFO | 📊 Tick processor started
2024-01-21 09:30:15 | INFO | 🧠 Signal processor started
2024-01-21 09:30:15 | INFO | 💰 Order executor started
```

## 🛠️ Development

### Running Tests
```bash
python -m pytest tests/
```

### Code Structure

- **Async Queues** - Tick, Candle, and Signal queues for decoupled processing
- **Event-Driven** - Callbacks for candle completion and signal generation
- **Graceful Shutdown** - Signal handlers for clean termination

## 📚 API Reference

This bot uses the official [DhanHQ Python SDK](https://github.com/dhan-oss/DhanHQ-py):

- [DhanHQ API Documentation](https://dhanhq.co/docs/v2/)
- [WebSocket Market Feed](https://dhanhq.co/docs/v2/live-market-feed/)
- [Order Placement](https://dhanhq.co/docs/v2/orders/)

## 🤝 Contributing

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/amazing-feature`)
3. Commit changes (`git commit -m 'Add amazing feature'`)
4. Push to branch (`git push origin feature/amazing-feature`)
5. Open a Pull Request

## 📄 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## 📧 Contact

- GitHub: [@vishwamartur](https://github.com/vishwamartur)

---

**Made with ❤️ for algorithmic traders**
