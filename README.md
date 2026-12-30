# DhanHQ v2 Trading Workspace

The active runner is now the async NSE cash-equity trader for **BHARTIARTL**
and **RELIANCE** using the [DhanHQ v2 API](https://docs.dhanhq.co/api/v2/).
Historical index/option modules remain in this workspace as isolated legacy
research; the default launcher no longer starts them.

## Active BHARTIARTL / RELIANCE cash-equity runner

Start with `run_equity_trader.bat`, or run `py -3.13 equity_trader.py`.
The default is PAPER execution with the DhanHQ v2 live feed. `--mock-feed` is
for synthetic-feed smoke checks only; it does not place broker orders.
`--check` validates configuration without connecting to Dhan. The runner
subscribes only to the NSE cash-equity instruments resolved for BHARTIARTL and
RELIANCE and sends live order requests only with `--live` plus every existing
fail-closed LIVE guard.

Each symbol owns a separate asyncio worker, bounded tick queue, candle builder,
strategy, position, and persisted state. Dhan SDK blocking feed/order calls and
atomic state writes are kept off the event loop. Overflow drops that symbol's
oldest queued tick; other symbols retain their own queue. Signals are long-only
cash entries on EMA/RSI momentum; VWAP is computed when verified volume permits
but is not an entry prerequisite. Equity market hours default to 09:15-15:20 IST,
entries stop at the separately configurable 15:00 cutoff, and square-off is
attempted at the configurable 15:20 time using only a fresh observed quote.
There are no options expiry, weekly cutoff, strike, or midday-break rules.

New settings are listed in `.env.example`. Live entry requires both
`EQUITY_MAX_NOTIONAL_<SYMBOL>` and `EQUITY_MAX_RISK_<SYMBOL>` for each symbol;
these intentionally have no default INR amounts. Share quantity is the minimum
of notional budget divided by quote price and per-trade risk divided by
configured stop risk. PAPER is capped at `EQUITY_PAPER_MAX_SHARES` (default 1).
The configurable percentage stop currently defaults to 0.5%, target is 2x that
distance, trailing is disabled, and re-entry cooldown defaults to 60 seconds;
review these values before any session. An unresolved LIVE order or persisted
LIVE position blocks restart pending operator/broker reconciliation.

State and event reports are written under `artifacts/equities/`:
`bhartiartl_state.json`, `reliance_state.json`, and matching `*_events.jsonl`.
Application logs use `LOG_FILE` (default `logs/trading.log`). These paths are
workspace-relative unless configured otherwise.

Pre-market checks:

1. Synchronize Windows time and ensure a current Dhan access token is available;
   never print or paste the token. The PAPER live-feed startup below is the
   target-specific token and WebSocket check.
2. Confirm `.env` has `EQUITY_TRADING_MODE=PAPER`,
   `EQUITY_FEED_MODE=LIVE`, and the intended equity hours/stop settings.
3. Run `py -3.13 equity_trader.py --check`, then start PAPER from
   `run_equity_trader.bat`; confirm both security IDs resolve and the log reports
   a connected DhanHQ v2 feed for the two NSE cash equities.
4. Confirm no stale/pending position state exists under
   `artifacts/equities/`. Do not select LIVE unless both per-symbol INR limits
   are explicitly set and all pre-existing LIVE guards are validated.

The legacy BANKNIFTY options launcher is archived as
`run_trader_BANknifty_legacy.bat`. `run_trader_BANknifty.bat` now forwards to
the cash-equity launcher. Directly invoking `main.py` or `paper_live.py` still
uses legacy options code; do not use those entry points for the equity session.

## Legacy options research (not the active runner)

The sections below document pre-existing options research and reporting tools.
Their option-chain/expiry assumptions remain intentionally outside the active
cash-equity runner and have not been migrated or removed.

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

Run `py -3.13 bb_review.py artifacts\BANKNIFTY\bb_paper` (use this workspace's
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

- **BANKNIFTY Scalping** - Uses BANKNIFTY option contracts by default
- **Async Event-Driven Architecture** - Efficient processing with asyncio queues
- **Indicator Strategy** - Combines EMA, RSI, and candle-derived session VWAP
- **Real-Time Candle Building** - Constructs OHLCV candles from tick data
- **WebSocket Market Feed** - Live streaming data via DhanHQ WebSocket
- **Risk Management** - Configurable stop-loss, targets, and trailing stops
- **Paper Trading Mode** - Test strategies without risking real money
- **Rate Limit Handling** - Throttles order, quote, and option-chain requests

## Mode 8 market-data check

Mode 8 is read-only and does not enable LIVE guards or place orders. It checks
the configured index and futures in the scrip master, expiry and option metadata,
spot and futures REST quotes, futures volume, and executable option depth for
the configured quantity. Futures and option last-trade timestamps must be at
most 30 seconds old; checks can therefore fail outside active trading even with
valid credentials. Spot-quote freshness, WebSocket delivery, depth update times,
and real execution remain UNVERIFIED. Broker calls use shared REST pacing and
may wait for other processes.

## Read-only multi-index trade analytics

Double-click [run_trade_report.bat](run_trade_report.bat) to scan all three
indexes and generate a formatted Excel workbook (`.xlsx`) plus Markdown for all
recorded history. No new CSV reports are exported. It sets the working
directory automatically and keeps the result window open. Optional CLI filters
are forwarded, for example `.\run_trade_report.bat --date 2026-12-04`.

The reporter requires Python 3.13 and `openpyxl` (included in `requirements.txt`).
For a reporting-only installation, run
`py -3.13 -m pip install "openpyxl>=3.1.5"` once; no bot/API dependencies are needed.
Run the standalone reporter from this BANKNIFTY project:

```powershell
py -3.13 scripts\generate_trade_report.py --date 2026-12-04
py -3.13 scripts\generate_trade_report.py --start-date 2026-12-01 --end-date 2026-12-04 --index NIFTY
py -3.13 scripts\generate_trade_report.py --index ALL --output-dir artifacts\reports
```

With no date arguments, all recorded history is scanned. Default inputs are the
BANKNIFTY, NIFTY and SENSEX workspace artifact directories listed in the script.
Filters use entry date in IST; no credentials/configuration/trading modules are
imported, no APIs are called, and no workers are started. Source artifacts and
their `live_orders_enabled` flags are never modified. Timestamped Excel and
Markdown files are created exclusively under
`artifacts\reports` (already gitignored), or the requested output directory.
Rejection counts cover only attributable artifact runner logs; workspace
`logs\trading.log` and other logs are not scanned, so total rejection coverage
is unverified even when a count is shown.

Every batch invocation automatically builds the workbook from freshly scanned
artifacts, without a separate conversion step or CSV intermediate. Existing
reports are preserved. The 17 tabs include a dashboard with charts, performance,
fees, diagnosis, re-entries, stop quality, optimization experiments, exit reasons,
strike/time/hold breakdowns, per-index/setup performance, data quality, two ledgers
and an equity curve.
Excel uses native numeric values and IST datetimes, filters and frozen panes;
source text is literal rather than executable formulas. Empty filters produce
header-only ledgers. Missing observations stay `NOT_OBSERVED`, and cumulative
estimated net/drawdown stays `UNVERIFIED` after any unknown-cost trade.
Use `.\run_trade_report.bat --date YYYY-MM-DD` for a daily workbook; double-click
without arguments for all history across all three indexes. Individual trading
launchers do not run this reporting utility or generate unified workbooks.

The report includes portfolio/per-index gross and estimated net performance,
fee components, gross realized drawdown/loss streaks, stop overshoot, entry
spreads, ITM/ATM, session/hold buckets, observation coverage and a combined
chronological closed-trade ledger. JSON session ledgers and trade-level CSVs
are accepted; aggregate research results are not fills. Identical copied rows
are deduplicated by recorded index, security ID, timestamps, quantity and
prices. Index attribution comes only from trade/session metadata or an explicit
index artifact subfolder, never the containing workspace name. Unidentifiable
legacy records and malformed rows are explicitly listed as excluded.

`ESTIMATED_DHAN_2026_SCHEDULE` implements the requested, **user-supplied** April
2026+ schedule: INR 40 round-trip brokerage; 0.15% sell-premium STT; exchange
0.03503% NSE / 0.00325% BSE on both legs; SEBI 0.0001% both legs; 0.003%
buy-side stamp; 18% GST on brokerage + exchange + SEBI. Decimal half-up rounding
uses whole rupees for STT/stamp and paise for exchange, SEBI and GST. GST uses
the rounded taxable components; total charges sum those displayed components.
These rates/assumed two orders are not broker-contract-note verification.
Earlier-than-April trades have fee estimates marked `UNVERIFIED`.

Broker fees/net remain `UNVERIFIED` unless the input explicitly records
`broker_confirmed=true` or `fee_status`/`fees.status=BROKER_CONFIRMED`; raw reported
net is retained separately. Estimated net is always a separate comparative
calculation. Missing MFE/MAE and indicators are `NOT_OBSERVED`, not reconstructed
from quotes or trailing peaks. Nominal stop distance is taken only from recorded
`entry_controls.stop_points`, `stop_loss_points` or `initial_stop_loss`, never a
possibly mutated legacy `stop_loss` or current `.env`.

Wins/losses, profit factor, expectancy, realized drawdown and consecutive losses
are gross-based, with estimated net expectancy also supplied. Drawdown and
streaks use exit chronology starting at zero equity. Session windows are
start-inclusive/end-exclusive; hold buckets are <15, [15,30), [30,45), [45,60],
and >60 minutes. Open positions are counted as a data limitation, never priced
or included in realized results. Rejection logs, when present and attributable,
are summarized separately and never converted into fills. Incomplete log records
are flagged `UNVERIFIED` without hiding later complete events.

The test bootstrap disables real `.env` loading and redirects the token cache
before collection, so report/full-suite validation does not load real credentials.

### Loss diagnosis and opt-in PAPER experiments

PAPER LIVE DATA startup retries transient profile and instrument-master failures
up to four times with bounded backoff. An interrupted or exhausted startup exits
nonzero and logs the index, endpoint, attempt and error type without credentials.
For flat sessions, historical warm-up waits until 09:16 IST for the first
completed candle, then retries transient or invalid history up to four times.
Readiness requires valid, fresh session bars before the session deadline; an
in-flight request can still run until its HTTP timeout. Resumed open positions
skip this warm-up so protective monitoring can begin. Quotes and option chains
are fetched on demand; this runner does not initialize a WebSocket feed.

Reports include **Loss Root-Cause & Optimization Diagnosis**: fee-consumed gross
winners, fee/payoff breakeven, stop overshoot, same-index/same-strike re-entries,
session losses and descriptive spread/LTT-age associations. Overshoot is already
inside gross losses; overlapping subsets must not be added as independent costs.
Missing tick-level latency, depth-update times and matched rejection/request
traces remain `NOT_OBSERVED` / `UNVERIFIED`. No causal or profit guarantee is made.

All three projects support these optional controls. `PAPER_LIVE_EXIT_PRIORITY`
defaults on as a protective-loop safety setting; optional filters remain off:

| Control | Default | Scope |
| --- | --- | --- |
| `PAPER_LIVE_LOSS_COOLDOWN_SECONDS` | `0` | Disabled at zero; otherwise pause new entries after any gross loss, log `LOSS_COOLDOWN_ACTIVE` with remaining seconds, and preserve protective exits. Persisted history survives resume. |
| `PAPER_LIVE_WEEKLY_ENTRY_CUTOFF_IST` | `11:00` | For NIFTY/SENSEX only, blocks new positions and scale-ins after the cutoff through 11:30 IST in the morning window, including monthly expiries; protective exits and the afternoon window remain active. BANKNIFTY and FINNIFTY are excluded. |
| `PAPER_LIVE_MAX_SPREAD_POINTS` | `0` | Absolute entry spread cap; both enabled point and bps caps must pass. Never blocks protective sells. |
| `PAPER_LIVE_EXIT_PRIORITY` | `true` | Skip chart REST requests and scale-ins while holding; prioritize protective exits without bypassing global pacing or quote validation. Set false only as an explicit opt-out. Evaluation order does not guarantee zero slippage; tick slippage is `NOT_OBSERVED` unless logged. |
| `PAPER_LIVE_ITM_STEPS` | `0` | Existing ATM baseline; positive steps select lower CE/higher PE available strikes. At chain boundaries steps clamp, but the result must be ITM. |
| `PAPER_LIVE_EXPIRY_ITM_STEPS` | `0` | Optional expiry-day ITM steps; `0` keeps the normal `PAPER_LIVE_ITM_STEPS`. |
| `PAPER_LIVE_SKIP_EXPIRY_DAY` | `false` | When enabled, blocks new entries for the active expiry day; protective exits continue. |
| `PAPER_LIVE_REQUIRE_TREND_ALIGNMENT` | `true` | Preserves current close/EMA9/VWAP alignment; PAPER-only A/B switch. |
| `PAPER_LIVE_PREVIOUS_BAR_BREAKOUT` | `false` | Optional entry filter: completed CE signal close above the previous completed bar high, or PE close below its low. |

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
The workbook's Setup Breakdown groups recorded entry setups per index and reports
gross win rate, estimated net averages/expectancy/cost/drawdown, spread, stop-loss
frequency and `(L + C) / (W + L)` cost-adjusted breakeven. Estimated fees are not
broker-confirmed; missing setup/market telemetry remains `NOT_OBSERVED`.

Existing same-contract stop cooldown, consecutive-loss limit, `MAX_DAILY_LOSS`,
stop-losses and entry windows remain intact. Caps are per workspace/index, not
an account-wide portfolio loss circuit breaker. Entry windows never gate exits.
New simulated entries record actual signal close/EMA9/VWAP/RSI and control
settings; historical missing indicators are not backfilled.

Candidate **PAPER-only, out-of-sample** comparisons: loss cooldown 600/900 seconds,
consecutive-loss limit 2, narrower entry windows, ATM versus ITM 1/2, and bps caps
15/25/40 or point caps 0.5/1/2. Test one change at a time against the same
documented baseline across multiple days, including estimated fees.
These are experiments, not calibrated profitable settings. No actual `.env`
files, guards or workers are changed automatically.

### Next-session PAPER readiness and experiment runbook

About 15 minutes before market open, from the BANKNIFTY project run:

```powershell
py -3.13 scripts\paper_preflight.py
```

Only run it yourself when local use of the already-saved Dhan credentials is
authorized. It checks each project's effective PAPER/LIVE flags, identity and
fund-limit response, index and futures master records, broker expiry list,
option chain and CE/PE contract metadata including actual lot sizes. It uses
fixed Dhan endpoints, performs no login or token renewal, does not submit
orders, and does not start trading workers. All three projects must resolve the
same writable shared pacer directory. The pre-flight may create/update pacer
lock/state files and a temporary writability probe; it does not write credentials,
config, trade artifacts or trading logs. Its output omits credentials and raw
broker responses. A failed or unavailable check means **NOT READY**; a PASS
does not establish market liquidity, a future successful fill, profitability,
or an active session's `live_orders_enabled` flag. Option chains may be
unavailable before open; recheck when data is available. The literal
last-Tuesday BANKNIFTY expiry selector may not recognize holiday-shifted expiry.

Record each workspace's existing PAPER settings as the baseline, without
recording credentials. Keep `TRADING_MODE=PAPER`, `PAPER_TRADING=true`,
`LIVE_TRADING_MODE=false`, `ALLOW_LIVE_ORDERS=false`,
`LIVE_FEED_VALIDATED=false` and `LIVE_ORDER_GUARD_VALIDATED=false`. Preserve
existing stop, target, trailing stop, loss caps and cooldowns. Do not loosen a
guard to establish a baseline: the NIFTY example already specifies a
consecutive-loss limit of 2. Active overrides must be checked by the operator.
No setup command changes actual environment files.

The hard entry windows are `PAPER_LIVE_TRADING_WINDOWS=09:25-11:30,13:30-14:20`
(end-exclusive); settings may narrow, not widen, those limits. Existing
positions continue exit evaluation through the 15:00 IST safety cutoff. The
20-minute base hold can extend up to 40 minutes only while each observed
executable bid remains above entry; unavailable or rejected quotes can delay
an exit.

For Session 1, use these common PAPER values and verify
`PAPER_LIVE_EXIT_PRIORITY=true` (the default). Do not change any other setting
unless it is explicitly part of the controlled experiment:

```text
TRADING_MODE=PAPER
PAPER_TRADING=true
LIVE_TRADING_MODE=false
ALLOW_LIVE_ORDERS=false
LIVE_FEED_VALIDATED=false
LIVE_ORDER_GUARD_VALIDATED=false
PAPER_LIVE_TRADING_WINDOWS=09:25-11:30,13:30-14:20
PAPER_LIVE_EXIT_PRIORITY=true
```

If priority or other values already differ, record that fact; do not describe
the session as a single-variable change unless it actually is one. On later
sessions, return to the same **safe** baseline and vary one control per test:
`PAPER_LIVE_ITM_STEPS=1`, then `PAPER_LIVE_MAX_SPREAD_POINTS=1.0`, then
`PAPER_LIVE_MAX_CONSECUTIVE_LOSSES=2` only where that tightens an otherwise
disabled limit. If a stricter limit is already active, retain it rather than
relaxing it for a test; a 2-loss trial is not a new experiment where already 2.
Collect multiple comparable sessions; rejected opportunities can be counted,
but their counterfactual P&L is `UNVERIFIED`. MFE, MAE and tick-level slippage
are `NOT_OBSERVED` unless recorded; broker-confirmed fees are `UNVERIFIED`.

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

This separate paper-only runner resolves BANKNIFTY's index ID and current
futures contract from Dhan's scrip master, then uses completed futures candles for
EMA/RSI and candle-derived session VWAP, and simulates BANKNIFTY option
entries and exits using the selected contract's displayed ask and bid depth. It never submits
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

BANKNIFTY monthly expiry selection uses the last-Tuesday date present in
Dhan's current expiry list (for example, `2026-12-29`); the selected option's
expiry, strike, option type, lot units, and tick size are checked against the
scrip master. BANKNIFTY is subscribed on `IDX_I`; option and futures contracts
are resolved in `NSE_FNO`. The paper-live quantity uses the selected contract's
master lot units. `LOT_SIZE`, `TICK_SIZE`, and `STRIKE_INTERVAL` are safe fallback
settings for the main mock-paper flow and do not override live contract metadata.

Session reports are written under `artifacts/<INDEX_SYMBOL>/`, keeping NIFTY
and BANKNIFTY sessions separate. They include losing as well as winning trades
and gross simulated P&L. Quote depth timestamps, actual fills,
brokerage, taxes and additional slippage are not verified or modeled, so net
profitability is unknown. A position that cannot be priced at shutdown remains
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
PAPER_LIVE_ITM_STEPS=0
PAPER_LIVE_REQUIRE_SIGNAL_TRANSITION=false
PAPER_LIVE_EXIT_FUTURE_TOLERANCE_SECONDS=0.0
PAPER_LIVE_ENTRY_START_TIME=
PAPER_LIVE_ENTRY_END_TIME=
PAPER_LIVE_TRADING_WINDOWS=09:25-11:30,13:30-14:20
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

`PAPER_LIVE_ITM_STEPS` is a non-negative integer, default `0` (ATM); `1` or `2`
select shallow ITM contracts in PAPER LIVE DATA only (menu 6/7). Starting at
the nearest available same-side strike to option-chain spot, calls step lower
and puts step higher through the sorted chain, including irregular gaps.
The selector clamps at the chain boundary, but rejects with a structured warning
if a positive offset cannot select a strictly ITM strike. ATM ties retain the
chain's existing order. Selected contracts still require scrip-master validation
for expiry, strike, side and metadata, and all existing entry/risk guards.
Structured selection/quote-rejection logs and saved trades record the requested
steps and spot reference. This is strike-based, not delta-based selection.
The separate PAPER/LIVE engine is unchanged. Local `.env` is not changed;
setting this value requires a clean session restart, never a mid-session reload.

Zero disables each other numeric filter. The cooldown applies to the same contract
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
Entry quotes continue to reject any future-dated last-trade time. Protective
exit quotes can optionally tolerate a small clock skew with
`PAPER_LIVE_EXIT_FUTURE_TOLERANCE_SECONDS`; it defaults to `0.0` and is capped
at `2.0` seconds. Future-dated values beyond the configured tolerance and stale
quotes remain rejected. During exit-quote rate limits, retries are deferred
with bounded backoff instead of sleeping through multiple retries; polling
continues at no more than one quote request per second.

### PAPER LIVE DATA step trail

`PAPER_LIVE_STEP_TRAIL_ENABLED=true` (default) enables the option-premium trail
for BANKNIFTY positions in menu 6/7. Before a verified full-quantity executable
sell bid reaches entry +25 points, the initial stop remains 20 points below
entry. At +25, the stop arms at entry +20; at +30 it rises to +25. After
activation, the stop remains 5 points below the highest verified bid and only
ratchets upward (for example, a +29.9 peak raises it to +24.9). Activation and
trail distance can be set with
`PAPER_LIVE_TRAILING_ACTIVATION_POINTS` and
`PAPER_LIVE_TRAILING_STEP_POINTS`; both must be positive and activation must
be at least one step. The default target (+40), initial stop (-20), 30-minute
hold, 15:00 IST cutoff, quantity, and all quote-validity/depth checks remain
in force. No new market-data requests or scaling into positions are added.

The cutoff/forced exit, initial stop, target, and max-hold checks retain their
existing priority; otherwise a bid at/below the active floor exits with reason
`TRAILING_STOP`. A jump straight to the target exits as `TARGET`, not as a trail
step. A gap through the floor exits at the verified executable bid, **not** at
a fabricated floor price. Quote sampling/request latency can miss intratick
peaks and delay exits; no locked-in profit or exact fill is guaranteed.

Peak bid and floor are saved in the position's `step_trail` and survive resume.
Legacy open positions without trail history begin tracking at the next valid
quote; older persisted trailing-stop state is migrated without loosening its
floor. Set `PAPER_LIVE_STEP_TRAIL_ENABLED=false` to stop new arming/ratcheting.
Any already-persisted floor remains enforceable so disabling the feature
cannot loosen an existing stop. If the new toggle is unset, the legacy
`PAPER_LIVE_TRAILING_STOP_ENABLED` environment variable is still honored. The
unrelated main bot's `TRAILING_STOP_ENABLED` setting is not used by this rule.

`PAPER_STEP_TRAIL` JSON events log `TRAIL_ARMED`, `TRAIL_STEPPED`, and
`TRAILING_STOP`, with security ID, side, strike, entry price, observed peak,
trigger bid, floor, quantity, lot size, lots, and IST timestamp. `exit_price`
is null for arm/step events and the actual simulated bid fill for trail exits.
Closed trades retain that state and `net_pnl=null`; fees are still not modeled.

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

Two further opt-in entry refinements (also disabled by default):

```text
PAPER_LIVE_REQUIRE_SIGNAL_TRANSITION=false
PAPER_LIVE_ATR_STOP_MULTIPLIER=0
PAPER_LIVE_ATR_TARGET_MULTIPLIER=0
```

With the transition gate on, a new entry requires the signal state of the
latest completed candle to differ from the previous completed candle's state,
suppressing repeated entries while an already-established state persists.
The ATR multipliers replace the fixed stop/target points with multiples of
the futures 14-period one-minute average true range; both must be set
together, entries are skipped when ATR is not yet computable, and the
futures-point ATR is applied directly to the option premium without a delta
adjustment (an unmodeled approximation). Exits are never blocked by either
control, and indicator math is unchanged.

DhanHQ v2 request limits used here: Data APIs are kept below 5 requests/second
and 100,000/day, market-quote requests below 1/second, option-chain requests
below 1 per 3 seconds per underlying (and within the 10-unique-scrips
per 8 seconds limit), and order requests below 10/second. Quote, historical
data, and option-chain requests are spaced; `429`/`RL001` responses back off.
The expiry list is cached, not executable quotes. These limits are
process-local, not account-wide: other clients can still exhaust the shared
quota. No fees or additional slippage are assumed. These controls do not
establish profitability, and changing them requires restarting the paper
runner after its current session is safely stopped or finished.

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

Run `run_trader.bat` and select **6. PAPER LIVE DATA** for the Dhan-data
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
INDEX_SYMBOL=BANKNIFTY
INDEX_SECURITY_ID=
INDEX_EXCHANGE_SEGMENT=IDX_I
LOT_SIZE=30
TICK_SIZE=0.05
STRIKE_INTERVAL=100
STOP_LOSS_POINTS=20.0
TARGET_POINTS=40.0
TRAILING_ACTIVATION_POINTS=25.0
TRAILING_STEP_POINTS=5.0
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

Menu option 9 runs `scripts\validate_token.py` for all three workspaces. It
requires PAPER guards and matching shared lock directories before any refresh.
It serializes option-9 authentication attempts, atomically updates each local
token and the account-scoped shared state, and checks profiles, funds, master
contracts and option chains. Shared state contains an access token and must be
protected as a credential. Other authentication paths do not use this lock.
The last successful shared token takes precedence over a differing local token;
after rejection, a newly updated local token may be verified and adopted.
Rejected renewal requires waiting at least 65 seconds before retrying PIN/TOTP
generation. The check does not verify quote freshness or place orders. It
updates child-process environments, not the shell that launched the menu.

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

During a paper session, HTTP 401, HTTP 400/403 with `DH-901`, or confirmed
invalid/expired-token `DH-906` responses trigger at most one controlled recovery
and retry with a different token. Other parameter/subscription errors remain
errors. The rejected token is never sent again. If recovery is unavailable,
polling pauses with one notice:
`Access token expired/rejected - update DHAN_ACCESS_TOKEN in .env or wait for 65s auto-login cooldown`.
Recovery first reuses memory/disk credentials or a manually updated local
`.env`; automated generation shares the 65-second startup/renewal cooldown.
The lock and cooldown are per process, not shared across independent bots.
Market-feed POST requests use the SDK's `access-token`, `client-id`, and
`Content-Type: application/json` headers with JSON instrument payloads.
Missing prices never fabricate a closed paper position or authorize real orders.

For unattended recovery, configure `DHAN_PIN` and the authenticator's Base32
`DHAN_TOTP_SECRET` locally. The secret generates a fresh code on every attempt
and takes precedence over a stale `DHAN_TOTP_CODE`; leave the latter empty.
An explicitly entered current code overrides both. Valid Dhan credentials and
TOTP setup remain required; authentication cannot be bypassed.
`python auth.py --totp` loads the project `.env` without overriding existing
environment variables and uses the configured secret when present. Without a
secret or configured code, it prompts for a current code.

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
| `LOT_SIZE` | `30` | BANKNIFTY fallback lot size; live contract quantity uses scrip-master lot units |
| `TICK_SIZE` | `0.05` | BANKNIFTY fallback tick size; live contract metadata is verified from the scrip master |
| `STRIKE_INTERVAL` | `100` | BANKNIFTY fallback strike spacing |
| `NUM_LOTS` | `2` | Number of lots per trade |
| `STOP_LOSS_POINTS` | `20.0` | Stop loss in points |
| `TARGET_POINTS` | `40.0` | Target profit in points |
| `TRAILING_ACTIVATION_POINTS` | `25.0` | Gain required before the trailing stop activates |
| `TRAILING_STEP_POINTS` | `5.0` | Distance below the option high-water mark after activation |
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

- **Stop Loss** - 20 option points below the filled entry price
- **Target** - 40 option points above the filled entry price
- **Trailing Stop** - Arms when verified option price reaches entry +25; then trails 5 points below its high-water mark and never widens

## 🔒 Risk Management

- Maximum 1 position at a time
- Fixed stop-loss and target levels
- Daily loss limit enforcement
- Rate limit compliance (DhanHQ v2 order API: at most 10 requests/second)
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

This bot uses the official [DhanHQ Python SDK](https://github.com/dhan-oss/DhanHQ-py) and DhanHQ v2 documentation:

- [DhanHQ v2 API Documentation](https://docs.dhanhq.co/api/v2/)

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
