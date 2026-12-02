from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from dataclasses import asdict, replace
from datetime import date, datetime, timezone
from importlib.metadata import version as package_version
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import polars as pl
from backtesting import Backtest, Strategy as BtStrategy
from dotenv import load_dotenv

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from local_backtest.groww_data import download_groww_1m
from strategies import Candle, Signal, Strategy, StrategyContext


IST = ZoneInfo("Asia/Kolkata")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def load_ohlcv(path: Path | None, timezone_name: str | None = None) -> pd.DataFrame:
    if path is None:
        raise ValueError("A real historical OHLCV data file is required for this backtest")
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)
    lazy = pl.scan_parquet(path) if path.suffix.lower() in {".parquet", ".pq"} else pl.scan_csv(path, try_parse_dates=True)
    names = lazy.collect_schema().names()
    lookup = {n.lower(): n for n in names}
    required = ["timestamp", "open", "high", "low", "close", "volume"]
    missing = [n for n in required if n not in lookup]
    if missing:
        raise ValueError(f"Missing OHLCV columns: {', '.join(missing)}")
    frame = lazy.select([pl.col(lookup[n]).alias(n) for n in required]).collect()
    if frame.is_empty(): raise ValueError("OHLCV input contains no rows")
    ts_dtype = frame.schema["timestamp"]
    if ts_dtype == pl.String:
        frame = frame.with_columns(pl.col("timestamp").str.to_datetime(strict=False))
        ts_dtype = frame.schema["timestamp"]
    if not isinstance(ts_dtype, pl.Datetime):
        raise ValueError("timestamp must be parseable as a datetime")
    if ts_dtype.time_zone is None:
        if not timezone_name:
            raise ValueError("Naive timestamps require --timezone, e.g. --timezone Asia/Kolkata")
        try: zone = ZoneInfo(timezone_name)
        except Exception as exc: raise ValueError(f"Unknown timezone {timezone_name}") from exc
        frame = frame.with_columns(pl.col("timestamp").dt.replace_time_zone(timezone_name).dt.convert_time_zone("UTC"))
    else:
        frame = frame.with_columns(pl.col("timestamp").dt.convert_time_zone("UTC"))
    frame = (frame.with_columns(pl.col("timestamp").dt.convert_time_zone("Asia/Kolkata").alias("local"))
        .with_columns((pl.col("local").dt.hour().cast(pl.Int16)*60+pl.col("local").dt.minute().cast(pl.Int16)).alias("minute_of_day"))
        .filter((pl.col("minute_of_day") >= 555) & (pl.col("minute_of_day") < 930))
        .drop("local", "minute_of_day"))
    frame = frame.with_columns([pl.col(c).cast(pl.Float64, strict=True) for c in required[1:]])
    if frame.null_count().to_numpy().sum():
        raise ValueError("OHLCV input contains null timestamps or values")
    invalid = frame.filter(pl.any_horizontal([~pl.col(c).is_finite() for c in required[1:]])|
                           (pl.col("open")<=0)|(pl.col("high")<=0)|(pl.col("low")<=0)|(pl.col("close")<=0)|
                           (pl.col("volume")<0)|(pl.col("high")<pl.max_horizontal("open","close","low"))|
                           (pl.col("low")>pl.min_horizontal("open","close","high")))
    if invalid.height: raise ValueError(f"Invalid OHLCV values in {invalid.height} row(s)")
    frame = frame.sort("timestamp").unique(subset=["timestamp"], keep="last")
    times = frame.get_column("timestamp").to_list()
    if len(times) > 1:
        deltas = [int((b-a).total_seconds()) for a,b in zip(times,times[1:])]
        if any(d <= 0 for d in deltas): raise ValueError("Timestamps must be strictly increasing")
        same_session = [delta for a, b, delta in zip(times, times[1:], deltas)
                        if a.astimezone(IST).date() == b.astimezone(IST).date()]
        if not same_session or any(delta % 60 for delta in same_session) or not any(delta == 60 for delta in same_session):
            raise ValueError("These Pine strategies require 1-minute OHLCV candles")
    pdf = frame.select("timestamp","open","high","low","close","volume").to_pandas()
    pdf["Timestamp"] = pd.to_datetime(pdf.pop("timestamp"), utc=True)
    pdf = pdf.set_index("Timestamp").sort_index()
    pdf.columns = ["Open", "High", "Low", "Close", "Volume"]
    return pdf


def run_backtest(data: pd.DataFrame, strategy_factory, *, execution_mode: str = "FUTURES",
                 initial_capital: float = 1_000_000, slippage_ticks: int = 10, tick_size: float = 0.05,
                 fee_per_order: float = 20.0, risk_per_trade_pct: float = 0.5,
                 point_value: float = 1.0, margin_requirement: float = 0.10,
                 max_daily_loss: float = 10_000, max_daily_loss_pct: float = 1.0,
                 lot_size: int | None = None) -> tuple[object, Backtest]:
    """Run a strategy on its required 1-minute bars with Pine-like costs."""
    load_dotenv()
    if execution_mode not in {"OPTION_PROXY", "FUTURES"}:
        raise ValueError("Execution mode must be OPTION_PROXY or FUTURES")
    def make_logic() -> Strategy:
        instance = strategy_factory()
        if lot_size is not None:
            if lot_size <= 0:
                raise ValueError("Lot size must be positive")
            instance.config = replace(instance.config, lot_size=lot_size)
        return instance

    strategy_probe = make_logic()
    logic_config = getattr(strategy_probe, "config", None)
    delta = float(getattr(logic_config, "option_delta", 0.55)) if execution_mode == "OPTION_PROXY" else 1.0
    lot_size = int(getattr(logic_config, "lot_size", 65))
    fixed_lots = int(getattr(logic_config, "fixed_lots", 1))
    max_lots = int(getattr(logic_config, "max_lots", 5))
    max_risk = float(getattr(logic_config, "max_risk_inr", 3000.0))
    sizing_mode = str(getattr(logic_config, "sizing_mode", "Fixed Lots"))
    if not 0 < delta <= 1 or lot_size <= 0 or fixed_lots <= 0 or max_lots <= 0:
        raise ValueError("Invalid Pine sizing or option-delta configuration")
    if (not math.isfinite(initial_capital) or initial_capital <= 0 or fee_per_order < 0 or
            slippage_ticks < 0 or tick_size <= 0 or risk_per_trade_pct <= 0 or
            point_value <= 0 or not 0 < margin_requirement <= 1 or
            max_daily_loss <= 0 or not 0 < max_daily_loss_pct <= 100):
        raise ValueError("Invalid capital, risk, instrument, or execution settings")
    scale = delta * point_value
    bt_data = data.copy()
    for col in ("Open", "High", "Low", "Close"):
        bt_data[f"Raw{col}"] = data[col]
        bt_data[col] = data[col] * scale
    class SharedStrategy(BtStrategy):
        def init(self):
            self.logic: Strategy = make_logic()
            self._session_date = None
            self._session_baseline = initial_capital
            self._session_locked = False
            self._session_exit_submitted = False

        def next(self):
            ts = self.data.index[-1]
            ts = ts.to_pydatetime() if hasattr(ts,"to_pydatetime") else ts
            session_date = ts.astimezone(IST).date()
            if session_date != self._session_date:
                self._session_date = session_date
                self._session_baseline = float(self.equity)
                self._session_locked = False
                self._session_exit_submitted = False
            loss_limit = min(max_daily_loss, self._session_baseline * max_daily_loss_pct / 100)
            if float(self.equity) <= self._session_baseline - loss_limit:
                self._session_locked = True
            if self._session_locked:
                if self.position and not self._session_exit_submitted:
                    self.position.close()
                    self._session_exit_submitted = True
                return
            candle = Candle("NIFTY","1m",ts,self.data.RawOpen[-1],self.data.RawHigh[-1],self.data.RawLow[-1],self.data.RawClose[-1],self.data.Volume[-1])
            position = self.position
            avg_entry = float(self.trades[-1].entry_price) / scale if position and self.trades else None
            ctx = StrategyContext("LONG" if position.is_long else "SHORT" if position.is_short else None,
                                  abs(int(position.size)) if position else 0,
                                  avg_entry,ts.astimezone(IST).date(),float(self.data.Close[-1]),
                                  ts.astimezone(IST).hour == 15 and ts.astimezone(IST).minute >= 15)
            decision = self.logic.on_candle(candle,ctx)
            stop = decision.stop_price * scale if decision.stop_price is not None else None
            target = decision.target_price * scale if decision.target_price is not None else None
            long_position = decision.signal == Signal.BUY or (position and position.is_long)
            scaled_tick = tick_size * scale
            if stop is not None:
                ticks = stop / scaled_tick
                stop = (math.floor(ticks + 1e-10) if long_position else math.ceil(ticks - 1e-10)) * scaled_tick
            if target is not None:
                ticks = target / scaled_tick
                target = (math.ceil(ticks - 1e-10) if long_position else math.floor(ticks + 1e-10)) * scaled_tick
            if decision.signal == Signal.EXIT:
                if self.position: self.position.close()
            elif decision.signal in {Signal.BUY, Signal.SELL} and not self.position:
                risk_points = abs(candle.close - (decision.stop_price or candle.close))
                risk_one_lot = risk_points * delta * point_value * lot_size
                risk_budget = min(max_risk, float(self.equity) * risk_per_trade_pct / 100)
                lots_at_risk = int(risk_budget // max(risk_one_lot, 1e-12))
                wanted_lots = (min(max_lots, fixed_lots)
                               if sizing_mode == "Fixed Lots" else max_lots)
                lots = min(wanted_lots, lots_at_risk)
                if lots < 1:
                    return
                quantity = lots * lot_size
                if decision.signal == Signal.BUY:
                    self.buy(size=quantity, sl=stop, tp=target)
                else:
                    self.sell(size=quantity, sl=stop, tp=target)
            elif position:
                for trade in self.trades:
                    if stop is not None: trade.sl = stop
                    if target is not None: trade.tp = target
    reference_price = float(data["Close"].median())
    if not reference_price > 0:
        raise ValueError("Backtest data has an invalid reference price")
    engine = Backtest(bt_data,SharedStrategy,cash=initial_capital,margin=margin_requirement,
                      commission=(fee_per_order,0.0),spread=slippage_ticks*tick_size/reference_price,
                      exclusive_orders=True,trade_on_close=False,finalize_trades=True)
    return engine.run(),engine


def main() -> None:
    load_dotenv()
    parser=argparse.ArgumentParser(description="Download Groww 1-minute candles and backtest a NIFTY ORB strategy")
    parser.add_argument("--strategy", choices=("orb-base","orb-extra"), required=True)
    parser.add_argument("--data",type=Path)
    parser.add_argument("--timezone",default="Asia/Kolkata")
    parser.add_argument("--groww-symbol", help="Dated Groww symbol, e.g. NSE-NIFTY-25Jun26-FUT")
    parser.add_argument("--start", type=date.fromisoformat, help="Inclusive start date YYYY-MM-DD")
    parser.add_argument("--end", type=date.fromisoformat, help="Inclusive end date YYYY-MM-DD")
    parser.add_argument("--output",type=Path,help="Where to write the combined local candle file")
    parser.add_argument("--refresh-data", action="store_true",
                        help="Explicitly re-fetch requested Groww chunks instead of using the verified local cache")
    parser.add_argument("--report", type=Path, help="Write a reproducible JSON run manifest")
    parser.add_argument("--execution-mode",choices=("OPTION_PROXY","FUTURES"),default="FUTURES")
    args=parser.parse_args()
    if args.groww_symbol:
        if not args.start or not args.end: parser.error("--groww-symbol requires --start and --end")
        if args.data: parser.error("Pass --data to reuse a local file, or --groww-symbol to download; do not pass both")
        target = args.output or Path("data/historical") / f"{args.groww_symbol.replace('-', '_')}_{args.start}_{args.end}.parquet"
        frame = download_groww_1m(args.groww_symbol,args.start,args.end,target,refresh=args.refresh_data)
        data_path = target
        print(f"Loaded {frame.height:,} candles from Groww data/cache into {target}")
    else:
        if not args.data: parser.error("Provide --data or --groww-symbol with --start and --end")
        data_path = args.data
    data=load_ohlcv(data_path,args.timezone)
    from strategies.nifty_orb import NiftyOrbBaseStrategy, NiftyOrbExtraFiltersStrategy
    strategy_class = NiftyOrbBaseStrategy if args.strategy == "orb-base" else NiftyOrbExtraFiltersStrategy
    starting_cash=float(os.getenv("INITIAL_CAPITAL","1000000"))
    fee=float(os.getenv("FEE_PER_ORDER","20"))
    slippage=int(os.getenv("SLIPPAGE_TICKS","10"))
    tick=float(os.getenv("TICK_SIZE","0.05"))
    risk_pct=float(os.getenv("RISK_PER_TRADE_PCT","0.5"))
    point_value=float(os.getenv("POINT_VALUE","1"))
    margin=float(os.getenv("MARGIN_REQUIREMENT","0.10"))
    max_daily_loss=float(os.getenv("MAX_DAILY_LOSS","10000"))
    max_daily_loss_pct=float(os.getenv("MAX_DAILY_LOSS_PCT","1"))
    lot_size=int(os.getenv("LOT_SIZE","65"))
    stats,_=run_backtest(data,strategy_class,execution_mode=args.execution_mode,initial_capital=starting_cash,
                         fee_per_order=fee,slippage_ticks=slippage,tick_size=tick,
                         risk_per_trade_pct=risk_pct,point_value=point_value,margin_requirement=margin,
                         max_daily_loss=max_daily_loss,max_daily_loss_pct=max_daily_loss_pct,
                         lot_size=lot_size)
    data_hash = sha256_file(data_path)
    strategy_source = Path(__file__).resolve().parents[1] / "strategies" / "nifty_orb.py"
    net_pnl = float(stats["Equity Final [$]"]) - starting_cash
    strategy_config = asdict(replace(strategy_class().config, lot_size=lot_size))
    print(f"Strategy: {strategy_class.strategy_id}\nData: {data_path}\nRows: {len(data):,}  Range: {data.index.min()} to {data.index.max()}\nExecution: {args.execution_mode}; next-bar fills, ₹{fee:g}/order, {slippage} ticks at {tick:g} (spread approximation)")
    print(f"Data SHA256: {data_hash}")
    print(f"Account: ₹{starting_cash:,.2f}; risk: {risk_pct:g}%/trade; lot size: {lot_size}; point value: {point_value:g}; margin requirement: {margin:g}")
    print(f"Daily loss lock: min(₹{max_daily_loss:,.2f}, {max_daily_loss_pct:g}% of session equity)")
    print(f"Sharpe Ratio: {stats['Sharpe Ratio']:.4f}\nMax Drawdown: {abs(stats['Max. Drawdown [%]']):.2f}%")
    print(f"Win Rate: {stats['Win Rate [%]']:.2f}%\nNet PnL: ₹{net_pnl:.2f}")
    if args.report:
        manifest = {
            "schema_version": 1,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "backtesting_py_version": package_version("backtesting"),
            "runner_sha256": sha256_file(Path(__file__).resolve()),
            "strategy_source_sha256": sha256_file(strategy_source),
            "strategy_id": strategy_class.strategy_id,
            "strategy_config": strategy_config,
            "data": {
                "path": str(data_path.resolve()),
                "sha256": data_hash,
                "rows": len(data),
                "start": str(data.index.min()),
                "end": str(data.index.max()),
            },
            "execution": {
                "mode": args.execution_mode,
                "fill_model": "next bar open",
                "slippage_model": "relative spread approximation",
                "slippage_ticks": slippage,
                "tick_size": tick,
                "fee_per_order": fee,
                "point_value": point_value,
                "lot_size": lot_size,
                "margin_requirement": margin,
            },
            "risk": {
                "risk_per_trade_pct": risk_pct,
                "max_daily_loss": max_daily_loss,
                "max_daily_loss_pct": max_daily_loss_pct,
            },
            "account": {"initial_capital": starting_cash},
            "metrics": {
                "sharpe_ratio": float(stats["Sharpe Ratio"]) if math.isfinite(float(stats["Sharpe Ratio"])) else None,
                "max_drawdown_pct": abs(float(stats["Max. Drawdown [%]"])),
                "win_rate_pct": float(stats["Win Rate [%]"]),
                "net_pnl": net_pnl,
            },
        }
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(manifest, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        print(f"Run manifest: {args.report}")


if __name__=="__main__": main()
