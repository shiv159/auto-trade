from __future__ import annotations

import hashlib
import json
import os
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl
from dotenv import load_dotenv


IST = ZoneInfo("Asia/Kolkata")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
CACHE_ROOT = PROJECT_ROOT / "data" / "historical" / ".cache" / "groww"
CACHE_SCHEMA_VERSION = 1
CHUNK_DAYS = 28  # Groww permits up to 30 days per 1-minute backtesting request.
CACHE_EPOCH = date(2020, 1, 1)


def _empty_frame() -> pl.DataFrame:
    return pl.DataFrame(schema={
        "timestamp": pl.Datetime(time_unit="us", time_zone="UTC"),
        "open": pl.Float64,
        "high": pl.Float64,
        "low": pl.Float64,
        "close": pl.Float64,
        "volume": pl.Float64,
        "oi": pl.Float64,
    })


def _normalize_candles(rows: list[list[object]]) -> pl.DataFrame:
    if not rows:
        return _empty_frame()
    frame = pl.DataFrame(
        rows,
        schema=["timestamp", "open", "high", "low", "close", "volume", "oi"],
        orient="row",
    )
    return (frame.with_columns(
        pl.col("timestamp").cast(pl.String).str.to_datetime(strict=True)
        .dt.replace_time_zone("Asia/Kolkata").dt.convert_time_zone("UTC"),
        *[pl.col(c).cast(pl.Float64, strict=True) for c in ("open", "high", "low", "close", "volume", "oi")],
    ).sort("timestamp").unique(subset=["timestamp"], keep="last"))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _cache_paths(symbol: str, start: date, end: date) -> tuple[Path, Path]:
    safe_symbol = re.sub(r"[^A-Za-z0-9_.-]", "_", symbol)
    folder = CACHE_ROOT / safe_symbol / "1m"
    stem = f"{start.isoformat()}_{end.isoformat()}"
    return folder / f"{stem}.parquet", folder / f"{stem}.json"


def _read_cached_chunk(path: Path, metadata_path: Path,
                       expected: dict[str, object]) -> tuple[pl.DataFrame, date] | None:
    if not path.is_file() or not metadata_path.is_file():
        return None
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        if not isinstance(metadata, dict):
            return None
        if any(metadata.get(key) != value for key, value in expected.items() if key != "end_date"):
            return None
        if metadata.get("sha256") != _sha256(path):
            return None
        covered_through = date.fromisoformat(str(metadata["end_date"]))
        if covered_through < date.fromisoformat(str(expected["start_date"])):
            return None
        frame = pl.read_parquet(path)
        if frame.columns != ["timestamp", "open", "high", "low", "close", "volume", "oi"]:
            return None
        if frame.height != metadata.get("rows"):
            return None
        return frame, covered_through
    except (OSError, UnicodeError, json.JSONDecodeError, pl.exceptions.PolarsError, TypeError, ValueError, KeyError):
        return None


def _write_cached_chunk(frame: pl.DataFrame, path: Path, metadata_path: Path,
                        metadata: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_data = path.with_name(f"{path.stem}.tmp.parquet")
    temporary_metadata = metadata_path.with_name(f"{metadata_path.stem}.tmp.json")
    try:
        frame.write_parquet(temporary_data)
        complete_metadata = {
            **metadata,
            "rows": frame.height,
            "sha256": _sha256(temporary_data),
            "cached_at_utc": datetime.now(ZoneInfo("UTC")).isoformat(),
        }
        temporary_metadata.write_text(json.dumps(complete_metadata, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary_data, path)
        os.replace(temporary_metadata, metadata_path)
    finally:
        temporary_data.unlink(missing_ok=True)
        temporary_metadata.unlink(missing_ok=True)


def _write_output(frame: pl.DataFrame, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f"{output.stem}.tmp{output.suffix}")
    try:
        if output.suffix.lower() in {".parquet", ".pq"}:
            frame.write_parquet(temporary)
        else:
            frame.write_csv(temporary)
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)


def download_groww_1m(symbol: str, start: date, end: date, output: Path,
                      *, refresh: bool = False) -> pl.DataFrame:
    """Download 1-minute Groww candles, reusing verified local chunks when available."""
    if end < start:
        raise ValueError("End date must be on or after start date")
    if start < CACHE_EPOCH:
        raise ValueError("Groww F&O history in this workflow starts on 2020-01-01")
    if not symbol.startswith(("NSE-", "BSE-")):
        raise ValueError("Use a Groww NSE/BSE symbol such as NSE-NIFTY-25Jun26-FUT")

    segment_name = "FNO" if any(part in symbol for part in ("-FUT", "-CE", "-PE")) else "CASH"
    chunks: list[pl.DataFrame] = []
    groww = None
    today = datetime.now(IST).date()
    effective_end = min(end, today)
    if effective_end < start:
        raise ValueError("Requested Groww historical range has not started yet")
    cursor = start
    while cursor <= effective_end:
        chunk_index = (cursor - CACHE_EPOCH).days // CHUNK_DAYS
        chunk_start = CACHE_EPOCH + timedelta(days=chunk_index * CHUNK_DAYS)
        chunk_end = chunk_start + timedelta(days=CHUNK_DAYS - 1)
        fetch_end = min(chunk_end, today)
        cache_path, metadata_path = _cache_paths(symbol, chunk_start, chunk_end)
        metadata = {
            "schema_version": CACHE_SCHEMA_VERSION,
            "provider": "groww",
            "symbol": symbol,
            "segment": segment_name,
            "interval_minutes": 1,
            "timezone": "Asia/Kolkata",
            "start_date": chunk_start.isoformat(),
            "end_date": fetch_end.isoformat(),
        }
        cached = None if refresh else _read_cached_chunk(cache_path, metadata_path, metadata)
        if cached is not None and cached[1] >= fetch_end:
            frame = cached[0]
        else:
            cached_frame, covered_through = cached if cached is not None else (_empty_frame(), chunk_start - timedelta(days=1))
            request_start = max(chunk_start, covered_through + timedelta(days=1)) if not refresh else chunk_start
            load_dotenv()
            token = os.getenv("GROWW_ACCESS_TOKEN", "").strip()
            if not token:
                raise RuntimeError(
                    "A Groww access token is needed for uncached dates. Set GROWW_ACCESS_TOKEN in .env; "
                    "cached chunks can be used offline."
                )
            if groww is None:
                try:
                    from growwapi import GrowwAPI
                except ImportError as exc:
                    raise RuntimeError("Install Groww SDK with: pip install growwapi") from exc
                groww = GrowwAPI(token)

            response = groww.get_historical_candles(
                exchange=groww.EXCHANGE_NSE if symbol.startswith("NSE-") else groww.EXCHANGE_BSE,
                segment=groww.SEGMENT_FNO if segment_name == "FNO" else groww.SEGMENT_CASH,
                groww_symbol=symbol,
                start_time=datetime.combine(request_start, datetime.min.time()).strftime("%Y-%m-%d %H:%M:%S"),
                end_time=datetime.combine(fetch_end, datetime.max.time().replace(microsecond=0)).strftime("%Y-%m-%d %H:%M:%S"),
                candle_interval=groww.CANDLE_INTERVAL_MIN_1,
            )
            rows = response.get("candles", []) if isinstance(response, dict) else None
            if not isinstance(rows, list):
                raise RuntimeError(f"Groww returned an invalid candle response for {symbol} {request_start}–{fetch_end}")
            fetched = _normalize_candles(rows)
            frame = (pl.concat([cached_frame, fetched], how="vertical_relaxed").sort("timestamp")
                     .unique(subset=["timestamp"], keep="last"))
            _write_cached_chunk(frame, cache_path, metadata_path, metadata)
            time.sleep(0.25)
        chunks.append(frame)
        cursor = chunk_end + timedelta(days=1)

    frame = (pl.concat(chunks, how="vertical_relaxed").sort("timestamp")
             .unique(subset=["timestamp"], keep="last")
             .filter(
                 (pl.col("timestamp").dt.convert_time_zone("Asia/Kolkata").dt.date() >= pl.lit(start)) &
                 (pl.col("timestamp").dt.convert_time_zone("Asia/Kolkata").dt.date() <= pl.lit(end))
             ))
    if frame.is_empty():
        raise RuntimeError(f"Groww returned no 1-minute candles for {symbol} from {start} through {end}")
    if frame.get_column("volume").null_count() or (frame.get_column("volume").fill_null(0).sum() or 0) <= 0:
        raise ValueError("Candles have no volume; these strategies require volume for VWAP/RVOL filters")
    _write_output(frame, Path(output))
    return frame
