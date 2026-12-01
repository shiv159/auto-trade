# Paper-First Algo Trader Application Plan

> For agentic workers: REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Build a recoverable, single-container paper-trading application with a local backtester and replaceable demo strategies.

**Architecture:** A single NiceGUI/FastAPI process owns one asyncio market-data and execution engine. Shared deterministic strategy state machines consume closed candles; paper execution and risk checks are independent of strategy logic. SQLite persists orders, positions, candles, PnL, and restart state. Local backtesting runs outside Docker and adapts the same strategy interface to Backtesting.py.

**Tech Stack:** Python 3.11+, NiceGUI, aiosqlite, Polars, pandas, PyArrow, Backtesting.py, SQLite, Docker.

**Spec:** User request in the Codex conversation dated 2026-12-01; no separate repository spec file exists.

## Global Constraints

- `local_backtest/` runs locally and is excluded from the Docker image; `strategies/` is shared by the app and backtester.
- EMA 9/21 and a simple ORB are demonstration strategies for application behavior, not validated trading systems; do not claim profitability or exact Pine parity.
- Use a clearly labeled synthetic symbol `NIFTY_FUT_SIM`, 5-minute candles, Asia/Kolkata sessions, and INR display defaults. The mock contract uses point value 1, tick size 0.05, and quantity step 1; these are simulation values, not a claim about current exchange contract specifications.
- Signals are target positions: BUY = long, SELL = short, EXIT = flat, HOLD = unchanged. An opposite target closes the old side and opens the new side at the same next valid paper fill, with each fill and fee recorded.
- Manual OFF blocks new entries and cancels pending entry orders while existing paper positions remain monitored for protective stops and exits. KILL is the explicit immediate flatten action. Daily-loss lock flattens and persists OFF.
- Paper defaults: ₹1,000,000 virtual capital, 0.50% risk per trade, 1.00% maximum session loss, ₹20 per order, and 10 ticks slippage. Instrument point value, tick size, and quantity step remain configurable; reject orders if required instrument inputs are invalid.
- The engine runs once per process, independent of browser sessions. New installs start OFF; a valid persisted PAPER state resumes after restart. LIVE is unavailable until a broker is selected and implemented.
- `USE_MOCK_FEED=true` enables deterministic accelerated ticks that exercise entries, exits, fees, risk limits, and recovery without external services.
- Default mock replay runs at 60x market time (one simulated minute per real second), emits four deterministic ticks per real second, and resumes from the persisted cursor.
- A symbol may have at most one open paper position; pyramiding is disabled. The EMA demo uses a configurable 0.50% protective stop; the ORB demo uses the opposite opening-range boundary. Demo strategies do not place profit targets.
- Changes to strategy selection are disabled while a position is open. Risk changes apply to new entries; lowering the daily-loss threshold immediately rechecks the current session.
- Store timestamps in UTC and derive session dates and ORB boundaries in Asia/Kolkata. Reject naive timestamps unless the user explicitly supplies a timezone.
- Use Polars lazy scans for historical CSV/Parquet normalization and validation, then convert once to pandas for Backtesting.py. Do not convert per tick or per candle in the app.

## Review Focus

- Duplicate or out-of-order ticks: one finalized candle and one strategy decision per symbol/timeframe/candle key.
- Candle boundaries: 5-minute candles align to 09:15 IST and never combine data across sessions.
- Risk sizing: protective stop, instrument multiplier, tick size, and quantity step all participate in sizing; invalid settings prevent entry.
- Recovery: a restarted PAPER engine resumes only after database, strategy-state version, and feed cursor validate.
- Feed/database failure: pause new entries, keep the mode visibly paused, persist the error, and avoid falsely reporting a position as closed.

---

### Task 1: Shared strategy contract and demo strategies

**Files:**
- Create: `strategies/base.py`
- Create: `strategies/ema_crossover.py`
- Create: `strategies/orb_demo.py`
- Create: `strategies/__init__.py`
- Test: `tests/strategies/test_demo_strategies.py`

**Interfaces:**
- `Candle`: immutable `symbol`, `timeframe`, UTC-aware `timestamp`, `open`, `high`, `low`, `close`, and `volume` values.
- `Signal`: enum values `BUY`, `SELL`, `EXIT`, `HOLD`.
- `StrategyDecision`: `signal`, human-readable `reason`, and optional protective `stop_price` and `target_price`.
- `StrategyContext`: current position side/quantity/average price, session date, and last mark price.
- `Strategy` protocol: `on_candle(candle: Candle, context: StrategyContext) -> StrategyDecision`, `dump_state() -> dict[str, object]`, and `restore_state(state: dict[str, object]) -> None`.
- Strategy implementations perform no I/O and use no wall clock; identical candle/context inputs produce identical decisions and state transitions.
- EMA demo uses 9/21 EMA crosses, a configurable 0.50% demo protective stop, and an end-of-session EXIT. ORB demo uses the first 15 minutes’ high/low, enters on a later close beyond that range while flat, uses the opposite range edge as its stop, and exits at session end. ORB is a small example, not a port of the Pine strategy.

- [ ] Step 1: Write failing tests for EMA cross-up/down, HOLD, stop output, end-of-session EXIT, and target-position reversals; write ORB opening-range and breakout tests.
- [ ] Step 2: Run `pytest tests/strategies/test_demo_strategies.py -q`; confirm the new tests fail because the contract and strategies are missing.
- [ ] Step 3: Implement the dataclasses, enum, protocol, and deterministic demo strategies with versioned serializable state.
- [ ] Step 4: Run `pytest tests/strategies/test_demo_strategies.py -q`; confirm all signal and state tests pass.

### Task 2: SQLite persistence, ledger, and recovery snapshot

**Files:**
- Create: `app/database.py`
- Test: `tests/app/test_database.py`

**Interfaces:**
- `Database.initialize() -> None` creates schema and applies `PRAGMA user_version` migrations.
- `Database.load_runtime_snapshot() -> RuntimeSnapshot` restores mode, selected strategy/version/config, wallet, open positions, daily baseline/PnL, feed cursor, and strategy state.
- `RuntimeSnapshot` contains saved mode, config/version, active positions and orders, session baseline/PnL, last candle key, mock cursor, and strategy snapshot; `ExecutionResult` contains persisted order/fill plus updated wallet and position records.
- `Database.record_candle(candle) -> bool` inserts by unique symbol/timeframe/timestamp and returns false for an already stored candle.
- `Database.apply_paper_execution(decision, order, fill, wallet_delta, position_delta) -> ExecutionResult` atomically records the signal key, order, trade/fill, wallet, and position changes.
- Persist `trades`, `wallet`, `system_state`, `positions`, `orders`, `candles`, `signals`, and `system_events`; add foreign keys and unique constraints for candle and signal idempotency.
- Use SQLite WAL, foreign keys, explicit transactions, and a configurable database path under the mounted data directory.

- [ ] Step 1: Write failing database tests for first-run initialization, unique candle/signal keys, atomic fill updates, and restored PAPER state.
- [ ] Step 2: Run `pytest tests/app/test_database.py -q`; confirm failures against the empty implementation.
- [ ] Step 3: Implement schema, versioning, typed persistence methods, and atomic transactions.
- [ ] Step 4: Run `pytest tests/app/test_database.py -q`; confirm restart snapshots and duplicate prevention pass.

### Task 3: Mock feed, candle builder, paper broker, and risk engine

**Files:**
- Create: `app/broker_live.py`
- Create: `app/broker_paper.py`
- Create: `app/engine.py`
- Test: `tests/app/test_engine.py`
- Test: `tests/app/test_broker_paper.py`

**Interfaces:**
- `Mode` is `OFF`, `PAPER`, or `LIVE`; LIVE always returns an unavailable result in this release.
- `Tick` contains symbol, UTC-aware timestamp, price, and traded volume. `MockFeed.ticks() -> AsyncIterator[Tick]` emits a deterministic fixed-seed 60x replay (four ticks per real second) and a persistent cursor; the fixture includes entry, exit, stop, and daily-loss scenarios.
- `CandleBuilder.add_tick(tick: Tick) -> Candle | None` emits only finalized 5-minute candles aligned to 09:15 IST. Late ticks are logged and ignored after finalization.
- `OrderIntent` contains signal key, symbol, target side, quantity, stop price, and reason. `Order` contains ID, side, quantity, status, timestamps, and linked fills; `Fill` contains timestamp, price, quantity, fee, and slippage; `Trade` contains entry/exit fills and realized PnL.
- `PaperBroker.submit_market(intent) -> Order`, `on_tick(tick) -> list[Fill]`, `cancel(order_id) -> Order`, and `flatten_all(reason) -> list[Trade]` update SQLite through the atomic execution method.
- Entry orders fill on the next valid mock tick. Protective stops are checked on each tick. Cancel and fill operations are serialized so one order cannot both cancel and fill.
- `TradingEngine.start()`, `set_mode(mode)`, `select_strategy(strategy_id)`, and `kill_switch()` serialize control changes with candle processing.
- Entry sizing is `floor((equity * risk_per_trade_pct) / (abs(entry_price - stop_price) * point_value) / quantity_step) * quantity_step`; zero or invalid size rejects the entry and emits a system event.
- Check realized plus unrealized PnL on every tick. At the configured session loss, persist OFF first, cancel pending orders, flatten at the latest valid mark with configured slippage/fees, and log the result.
- Feed failure pauses entries and reports `PAPER PAUSED`; the engine resumes only when ticks recover. KILL persists OFF before flattening and remains OFF after restart.
- `broker_live.py` exposes a typed broker protocol but no live implementation. LIVE selection and token submission fail closed with a visible unavailable status.

- [ ] Step 1: Write failing tests for tick aggregation, session boundaries, late/duplicate ticks, sizing, fees/slippage, opposite-side reversal, daily-loss flattening, kill switch, and feed pause/recovery.
- [ ] Step 2: Run `pytest tests/app/test_engine.py tests/app/test_broker_paper.py -q`; confirm the expected failures.
- [ ] Step 3: Implement mock ticks, candle builder, paper broker, position sizing, risk checks, and serialized engine controls.
- [ ] Step 4: Run the focused engine and broker tests; confirm each specified scenario passes.

### Task 4: Local Polars loader and Backtesting.py adapter

**Files:**
- Create: `local_backtest/run_backtest.py`
- Test: `tests/local_backtest/test_run_backtest.py`

**Interfaces:**
- CLI: `python local_backtest/run_backtest.py --strategy ema|orb-demo [--data PATH] [--timezone ZONE]`.
- `load_ohlcv(path: Path | None, timezone: str | None) -> pandas.DataFrame` uses Polars `scan_csv`/`scan_parquet`, validates schema and values, normalizes timestamps to UTC, and returns a sorted pandas frame with Backtesting.py `Open`, `High`, `Low`, `Close`, and `Volume` columns. Naive timestamps require an explicit `--timezone`.
- If input is 1-minute data, aggregate to 5-minute candles anchored at 09:15 Asia/Kolkata: first open, maximum high, minimum low, last close, summed volume; drop incomplete bars. Accept 5-minute data directly and reject unsupported frequencies.
- If `--data` is omitted, generate fixed-seed synthetic candles in code with enough sessions for the demo indicators and mark every report as synthetic.
- Backtesting.py’s `Strategy.next()` adapter feeds only the current visible candle into the shared strategy state machine. Map entry decisions to sized long/short orders with the decision’s protective stop; EXIT closes to flat and an opposite target closes/reopens. Configure commission and slippage from the app’s paper defaults. Report Sharpe, maximum drawdown, win rate, net PnL, data source, and fill-model note; do not assert profitability thresholds.

- [ ] Step 1: Write failing tests for CSV/Parquet loading, timezone validation, OHLCV validation, 1-minute resampling, synthetic sample generation, and printed metrics.
- [ ] Step 2: Run `pytest tests/local_backtest/test_run_backtest.py -q`; confirm failures before implementation.
- [ ] Step 3: Implement the Polars ingestion pipeline, one-time pandas conversion, Backtesting.py adapter, and CLI output.
- [ ] Step 4: Run the focused backtest tests and `python local_backtest/run_backtest.py --strategy ema`; confirm the command completes and reports all metrics.

### Task 5: NiceGUI authentication and dashboard controls

**Files:**
- Create: `app/main.py`
- Test: `tests/app/test_ui_smoke.py`

**Interfaces and behavior:**
- Start one engine task from application lifespan, not from a browser page callback. Use a one-second NiceGUI timer only to refresh each connected dashboard.
- Require `APP_PASSWORD` and `SESSION_SECRET`; reject missing/default secrets at startup. Use signed secure sessions, login throttling, and redact secrets from logs.
- Provide OFF/PAPER/LIVE selector with LIVE disabled, strategy selector for EMA/ORB demos, virtual capital, per-trade risk %, and daily-loss % controls.
- Show “Mock Feed” status when mock data is connected; show live balance and daily broker token as unavailable/disabled in this version.
- Manual OFF prevents entries and cancels pending entries while keeping open positions’ protective stop and end-of-session management active. KILL persists OFF first and flattens; if persistence fails, latch OFF in memory and report the failure rather than resuming entries.
- Show today’s realized/unrealized PnL, paper balance, active position, win rate, executed trades, and bounded recent logs. KILL runs the engine kill switch and confirms OFF plus flatten status.

- [ ] Step 1: Write failing UI smoke checks for login, disabled LIVE/token controls, dashboard render, mode/strategy selection, and kill switch.
- [ ] Step 2: Run `pytest tests/app/test_ui_smoke.py -q`; confirm failures against the current UI.
- [ ] Step 3: Implement authentication, singleton engine lifecycle, controls, live refresh, trade table, logs, and kill-switch wiring.
- [ ] Step 4: Run the UI smoke checks and manually confirm the accelerated mock feed produces visible updates.

### Task 6: Docker packaging and deployment configuration

**Files:**
- Create: `Dockerfile`
- Create: `requirements.txt`
- Create: `.env.example`
- Create: `README.md`
- Test: `tests/deployment/test_container_smoke.py`

**Behavior:**
- Use a Python 3.11 slim image, non-root runtime user, one server worker, health endpoint, and persistent `/data` SQLite volume.
- Copy only `app/` and `strategies/`; never copy `local_backtest/`, local data, or `.env` into the image.
- Pin compatible dependencies. Include NiceGUI, aiosqlite, Polars, pandas, PyArrow, Backtesting.py, and pytest in the requested shared requirements file.
- `.env.example` documents required app/session secrets, database path, mock-feed flag/speed, initial capital, risk limits, fees, slippage, point value, tick size, and quantity step without real credentials.
- Set `USE_MOCK_FEED=true` in the example environment so a fresh paper deployment visibly runs without external credentials.
- README documents local setup, demo backtest invocation, Docker volume/env setup, health check, and VPS TLS/WebSocket proxy requirements.
- Document TLS termination and WebSocket proxying at the VPS reverse proxy; no real broker or live order claim in this release.

- [ ] Step 1: Write a container smoke check for startup, health endpoint, persistent database path, and mock-feed mode.
- [ ] Step 2: Run the deployment smoke check; confirm it fails before the container setup.
- [ ] Step 3: Implement Dockerfile, environment example, health endpoint, and deployment instructions.
- [ ] Step 4: Build and run the container with a mounted data volume; confirm restart retains PAPER state and the health endpoint remains available.

## Final Acceptance

- Both demo strategies are selectable and exercise BUY, SELL, EXIT, and HOLD; strategy quality or profitability is not claimed.
- A duplicate candle cannot create a second strategy decision or paper entry.
- Loss-limit breach and KILL persist OFF, cancel pending orders, and flatten paper positions with a recorded fill and fee.
- A healthy restart resumes saved PAPER state and mock cursor; invalid state/feed pauses entries and is visible in the UI.
- Local backtesting runs with synthetic data, CSV, and Parquet; the Docker image runs the app without the local backtest module.
- Dashboard refreshes without page reload, authentication blocks unauthenticated access, and secrets never appear in persisted logs.

## Implementation Status (2026-12-01)

The planned implementation is present in the workspace. Verification completed: 15 focused pytest checks pass; both `ema` and `orb-demo` synthetic backtest CLI commands complete and report all requested metrics; the NiceGUI app passed browser login, dashboard, and kill-switch checks; the Docker image built, reported healthy, ran in PAPER mode, and retained PAPER mode across a container restart using its named `/data` volume. The container UI login also passed without browser console errors or NiceGUI storage permission errors.

The review boundary remains unchanged: strategies are examples, and LIVE mode plus real broker token/order integration remain unavailable until a broker is selected and implemented.

## Post-Review Follow-up (2026-12-02)

The implementation now registers both NIFTY ORB variants in the PAPER dashboard and uses the same 1-minute strategy cadence in the app and local runner. ORB state is versioned and fully serialized; restart recovery restores the strategy and ledger but deliberately starts OFF. Strategy decisions, optional paper order intents, and strategy checkpoints are persisted atomically. Paper executions now write entry/exit fills, reference prices, and slippage cost in the same transaction as trade, position, wallet, and order updates; protective stops and targets are checked on ticks. Local backtest defaults now use the paper account's capital, risk, fees, slippage, lot size, point value, daily-loss lock, and configurable margin requirement. The runner prints the historical data hash and can write a JSON run manifest.

The paper feed is still synthetic. Real-time market data, broker-specific contract metadata, and broker order placement/reconciliation remain follow-up work. LIVE stays unavailable. Verification was not rerun during this follow-up.
