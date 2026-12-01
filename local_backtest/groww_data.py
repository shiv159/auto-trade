from __future__ import annotations

import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import polars as pl
from dotenv import load_dotenv


def download_groww_1m(symbol: str, start: date, end: date, output: Path) -> pl.DataFrame:
    """Download Groww 1-minute OHLCV candles in <=30-day chunks and cache them."""
    load_dotenv()
    token = os.getenv("GROWW_ACCESS_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Set GROWW_ACCESS_TOKEN in .env to a current Groww Trading API access token")
    if end < start:
        raise ValueError("End date must be on or after start date")
    if not symbol.startswith(("NSE-", "BSE-")):
        raise ValueError("Use a Groww NSE/BSE symbol such as NSE-NIFTY-25Jun26-FUT")

    try:
        from growwapi import GrowwAPI
    except ImportError as exc:
        raise RuntimeError("Install Groww SDK with: pip install growwapi") from exc

    groww = GrowwAPI(token)
    segment = groww.SEGMENT_FNO if "-FUT" in symbol or "-CE" in symbol or "-PE" in symbol else groww.SEGMENT_CASH
    rows: list[list[object]] = []
    cursor = start
    while cursor <= end:
        chunk_end = min(end, cursor + timedelta(days=29))
        response = groww.get_historical_candles(
            exchange=groww.EXCHANGE_NSE if symbol.startswith("NSE-") else groww.EXCHANGE_BSE,
            segment=segment,
            groww_symbol=symbol,
            start_time=datetime.combine(cursor, datetime.min.time()).strftime("%Y-%m-%d %H:%M:%S"),
            end_time=datetime.combine(chunk_end, datetime.max.time().replace(microsecond=0)).strftime("%Y-%m-%d %H:%M:%S"),
            candle_interval=groww.CANDLE_INTERVAL_MIN_1,
        )
        rows.extend(response.get("candles", []))
        cursor = chunk_end + timedelta(days=1)
        if cursor <= end:
            time.sleep(0.25)

    if not rows:
        raise RuntimeError(f"Groww returned no 1-minute candles for {symbol} from {start} through {end}")
    frame = pl.DataFrame(rows, schema=["timestamp", "open", "high", "low", "close", "volume", "oi"], orient="row")
    frame = (frame.with_columns(
        pl.col("timestamp").str.to_datetime(strict=True).dt.replace_time_zone("Asia/Kolkata").dt.convert_time_zone("UTC"),
        *[pl.col(c).cast(pl.Float64, strict=True) for c in ("open", "high", "low", "close", "volume")],
    ).select("timestamp", "open", "high", "low", "close", "volume")
      .sort("timestamp").unique(subset=["timestamp"], keep="last"))
    if frame.is_empty() or frame.get_column("volume").null_count() or (frame.get_column("volume").fill_null(0).sum() or 0) <= 0:
        raise ValueError("Candles have no volume; these strategies require volume for VWAP/RVOL filters")
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.suffix.lower() in {".parquet", ".pq"}:
        frame.write_parquet(output)
    else:
        frame.write_csv(output)
    return frame
