# Algo Trader

A single-process Python application with a local historical backtester and a shared NIFTY ORB strategy implementation. The dashboard lets you select either ORB variant and run it against the deterministic mock feed in PAPER mode. That feed is synthetic. No real-time market-data adapter or broker order adapter is implemented; `LIVE` and broker token submission fail closed.

## Local setup

Requires Python 3.11 or newer.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit `.env`: set a unique `APP_PASSWORD` and `SESSION_SECRET` (at least 32 random characters). The example uses a local `./data` SQLite path; Docker overrides it with `/data/trader.sqlite3`. Run a local backtest with a `--report .\reports\<run>.json` manifest, then start the app with `python -m app.main` and open `http://localhost:8080`. The synthetic feed starts in OFF mode. Select the same ORB strategy and review the report and simulation settings; PAPER is enabled only when the report's strategy, source, and material settings match. For HTTPS deployments set `COOKIE_SECURE=true`.

## Local historical backtesting

`local_backtest/` is local tooling and is not copied into the app Docker image. The two supplied Pine ORB versions are shared Python strategy classes. Both the app and backtester use 1-minute candles. `FUTURES` evaluates the underlying futures series. `OPTION_PROXY` scales underlying price changes by the configured delta; it is not an option-premium backtest and does not model volatility, expiry, or changing Greeks.

Every strategy comparison and future strategy change follows [`docs/backtesting-protocol.md`](docs/backtesting-protocol.md), with shared chronological periods defined in [`local_backtest/experiment_splits.json`](local_backtest/experiment_splits.json). Do not tune strategies on the locked final-test period.

```powershell
python local_backtest/run_backtest.py --strategy orb-base --groww-symbol NSE-NIFTY-29Jan26-FUT --start 2026-01-01 --end 2026-01-29 --execution-mode FUTURES --report .\reports\orb-base-jan26.json
python local_backtest/run_backtest.py --strategy orb-extra --groww-symbol NSE-NIFTY-29Jan26-FUT --start 2026-01-01 --end 2026-01-29 --execution-mode FUTURES --report .\reports\orb-extra-jan26.json
python local_backtest/run_backtest.py --strategy orb-extra --groww-symbol NSE-NIFTY-29Jan26-FUT --start 2026-01-01 --end 2026-01-29 --execution-mode OPTION_PROXY --report .\reports\orb-extra-proxy-jan26.json
python local_backtest/run_backtest.py --strategy orb-base --data .\candles.parquet --execution-mode FUTURES --report .\reports\orb-run.json
```

Set `GROWW_ACCESS_TOKEN` in `.env` before downloading uncached dates. Groww 1-minute chunks are cached under `data/historical/.cache/groww/` and reused across strategy runs; cached chunks are verified and can be read without an API token. Use `--refresh-data` only to explicitly re-fetch and replace the requested cached chunks. The combined output is written under `data/historical/` by default. Use a dated futures contract symbol; a multi-expiry continuous series needs an explicit roll/stitch policy. The strategy uses volume for VWAP/RVOL and fails closed when it is absent. CSV/Parquet columns are `timestamp,open,high,low,close,volume`; naive timestamps use `--timezone` (default Asia/Kolkata). Polars validates the data and it converts once to pandas for Backtesting.py. Backtest and paper settings share the `.env` defaults for capital, risk, fees, slippage, lot size, tick size, point value, and margin requirement. Backtests print the data SHA256 and can write a JSON run manifest with data, strategy-source, and runner hashes. They use next-bar fills and model tick slippage with a relative spread. Paper orders fill on the next available mock tick with a fixed tick offset. Instrument lot size, margin, and contract metadata are simulation inputs here, not current exchange specifications.

The dashboard reads the newest valid FUTURES manifest for the selected strategy from `reports/` (`BACKTEST_REPORT_DIR` can point elsewhere); if none exists, it shows the newest valid manifest and its mismatch. PAPER can start only after the selected strategy, strategy source, account/risk settings, and execution assumptions match that manifest. `OPTION_PROXY` reports cannot authorize the underlying PAPER simulator. A matching report establishes provenance, not future performance; backtest next-bar fills and paper next-tick fills still differ.

## Docker deployment

Build and run from the repository root:

```powershell
docker build -t algo-trader:local .
docker volume create algo-trader-data
$reportPath = (Resolve-Path .\reports).Path
docker run -d --name algo-trader --restart unless-stopped `
  --env-file .env `
  -e DATABASE_PATH=/data/trader.sqlite3 `
  -e NICEGUI_STORAGE_PATH=/data/nicegui `
  -e BACKTEST_REPORT_DIR=/reports `
  --mount "type=bind,source=$reportPath,target=/reports,readonly" `
  -p 8080:8080 `
  -v algo-trader-data:/data `
  algo-trader:local
docker inspect --format='{{.State.Health.Status}}' algo-trader
```

Keep `.env` outside source control and use unique secrets. Keep `/data` on a persistent volume; SQLite WAL and ledger state live there. The container uses one worker because the engine is a process singleton. `USE_MOCK_FEED=true` exercises the paper UI without external services. `MOCK_SPEED=60` advances one market minute per second. The synthetic symbol `NIFTY_FUT_SIM`, INR display, lot size, tick size, point value, quantity step, and `MARGIN_REQUIREMENT` are simulation defaults, not current exchange or broker specifications.

For Docker PAPER preflight, mount the host `reports/` directory read-only at `/reports` and set `BACKTEST_REPORT_DIR=/reports`; generate a manifest there before starting the container. The backtester remains local and is not copied into the image.

For VPS access, terminate TLS at a maintained reverse proxy and forward HTTP plus WebSocket upgrades to port 8080. Configure secure cookies, restrict dashboard access at the network layer, back up the database consistently, and monitor container health. Never publish the app directly over plaintext Internet.

## Operational notes

- New installs start OFF with no strategy selected. Select an ORB variant and a matching local FUTURES backtest report before using PAPER.
- Restarts recover the selected strategy checkpoint, positions, fills, and feed cursor, but start in OFF so you can review the recovered state before resuming.
- OFF cancels pending entries and leaves open positions under stop supervision; KILL flattens and persists OFF.
- Daily loss limit persists OFF and attempts to flatten at the most recent mock mark.
- If mock feed processing fails, the engine reports a pause/error and makes no claim of a live broker connection.
- Paper positions, orders, and fills are simulated. No real market-data stream, broker integration, daily token authentication, live order placement, or live balance is implemented.
