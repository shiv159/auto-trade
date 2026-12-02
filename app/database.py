from __future__ import annotations

import json
import math
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite


@dataclass(slots=True)
class RuntimeSnapshot:
    mode: str
    strategy_id: str
    wallet: float
    positions: list[dict[str, Any]]
    state: dict[str, Any]


class Database:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = str(path or os.getenv("DATABASE_PATH", "/data/trader.sqlite3"))

    @asynccontextmanager
    async def connection(self):
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        db = await aiosqlite.connect(self.path)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys=ON")
        await db.execute("PRAGMA busy_timeout=5000")
        try:
            yield db
        finally:
            await db.close()

    async def initialize(self) -> None:
        async with self.connection() as db:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.executescript("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, mode TEXT NOT NULL,
                symbol TEXT NOT NULL, side TEXT NOT NULL, quantity INTEGER NOT NULL,
                entry_price REAL NOT NULL, exit_price REAL, pnl REAL NOT NULL DEFAULT 0,
                fees REAL NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'OPEN', closed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS wallet (id INTEGER PRIMARY KEY CHECK(id=1), balance REAL NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS system_state (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL UNIQUE, side TEXT NOT NULL,
                quantity INTEGER NOT NULL, entry_price REAL NOT NULL, stop_price REAL, target_price REAL,
                trade_id INTEGER NOT NULL REFERENCES trades(id), opened_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY, created_at TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
                quantity INTEGER NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL, price REAL, fee REAL DEFAULT 0,
                signal_key TEXT, stop_price REAL, target_price REAL
            );
            CREATE TABLE IF NOT EXISTS candles (
                symbol TEXT NOT NULL, timeframe TEXT NOT NULL, timestamp TEXT NOT NULL,
                open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL, volume REAL NOT NULL,
                PRIMARY KEY(symbol,timeframe,timestamp)
            );
            CREATE TABLE IF NOT EXISTS signals (
                signal_key TEXT PRIMARY KEY, symbol TEXT NOT NULL, signal TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL,
                strategy_id TEXT NOT NULL DEFAULT 'none'
            );
            CREATE TABLE IF NOT EXISTS system_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS fills (
                id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT REFERENCES orders(id),
                trade_id INTEGER NOT NULL REFERENCES trades(id), sequence INTEGER NOT NULL,
                symbol TEXT NOT NULL, side TEXT NOT NULL, quantity INTEGER NOT NULL,
                price REAL NOT NULL, fee REAL NOT NULL, timestamp TEXT NOT NULL,
                reference_price REAL NOT NULL DEFAULT 0, slippage_cost REAL NOT NULL DEFAULT 0,
                UNIQUE(order_id, sequence)
            );
            """)
            cur = await db.execute("PRAGMA table_info(trades)")
            columns = {row["name"] for row in await cur.fetchall()}
            if "closed_at" not in columns:
                await db.execute("ALTER TABLE trades ADD COLUMN closed_at TEXT")
            migrations = {
                "positions": {"target_price": "REAL"},
                "orders": {"signal_key": "TEXT", "stop_price": "REAL", "target_price": "REAL"},
                "signals": {"strategy_id": "TEXT NOT NULL DEFAULT 'none'"},
                "fills": {"reference_price": "REAL NOT NULL DEFAULT 0", "slippage_cost": "REAL NOT NULL DEFAULT 0"},
            }
            for table, additions in migrations.items():
                cur = await db.execute(f"PRAGMA table_info({table})")
                existing = {row["name"] for row in await cur.fetchall()}
                for column, declaration in additions.items():
                    if column not in existing:
                        await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
            await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS orders_signal_key_unique ON orders(signal_key) WHERE signal_key IS NOT NULL")
            await db.execute("PRAGMA user_version=3")
            now = datetime.now(timezone.utc).isoformat()
            await db.execute("INSERT OR IGNORE INTO wallet(id,balance,updated_at) VALUES(1,?,?)", (float(os.getenv("INITIAL_CAPITAL", "1000000")), now))
            await db.execute("INSERT OR IGNORE INTO system_state(key,value,updated_at) VALUES('mode','\"OFF\"',?)", (now,))
            await db.execute("INSERT OR IGNORE INTO system_state(key,value,updated_at) VALUES('strategy_id','\"none\"',?)", (now,))
            await db.commit()

    async def get_state(self, key: str, default: Any = None) -> Any:
        async with self.connection() as db:
            cur = await db.execute("SELECT value FROM system_state WHERE key=?", (key,))
            row = await cur.fetchone()
            return default if row is None else json.loads(row["value"])

    async def set_state(self, key: str, value: Any) -> None:
        await self.set_states({key: value})

    async def set_states(self, values: dict[str, Any]) -> None:
        if not values:
            return
        now = datetime.now(timezone.utc).isoformat()
        async with self.connection() as db:
            await db.executemany("INSERT INTO system_state(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                                 [(key,json.dumps(value,separators=(",",":")),now) for key,value in values.items()])
            await db.commit()

    async def load_runtime_snapshot(self) -> RuntimeSnapshot:
        async with self.connection() as db:
            cur = await db.execute("SELECT balance FROM wallet WHERE id=1")
            wallet = float((await cur.fetchone())["balance"])
            cur = await db.execute("SELECT symbol,side,quantity,entry_price,stop_price,target_price,trade_id FROM positions")
            positions = [dict(r) for r in await cur.fetchall()]
            state = {}
            cur = await db.execute("SELECT key,value FROM system_state")
            legacy_repairs = []
            for row in await cur.fetchall():
                key, raw_value = row["key"], row["value"]
                try:
                    value = json.loads(raw_value)
                except json.JSONDecodeError:
                    if key != "strategy_last_candle":
                        raise
                    try:
                        parsed = datetime.fromisoformat(str(raw_value).replace("Z", "+00:00"))
                    except ValueError:
                        raise
                    if parsed.tzinfo is None or parsed.utcoffset() is None:
                        raise ValueError("Legacy strategy_last_candle must be timezone-aware")
                    value = str(raw_value)
                    legacy_repairs.append((json.dumps(value, separators=(",", ":")), datetime.now(timezone.utc).isoformat(), key))
                state[key] = value
            if legacy_repairs:
                await db.executemany(
                    "UPDATE system_state SET value=?,updated_at=? WHERE key=?",
                    legacy_repairs,
                )
                await db.commit()
            mode = state.get("mode", "OFF")
            if mode == "LIVE":
                mode = "OFF"
            return RuntimeSnapshot(str(mode), str(state.get("strategy_id", "none")), wallet, positions, state)

    async def record_candle(self, candle: Any) -> bool:
        async with self.connection() as db:
            cur = await db.execute("INSERT OR IGNORE INTO candles VALUES(?,?,?,?,?,?,?,?)",
                (candle.symbol,candle.timeframe,candle.timestamp.astimezone(timezone.utc).isoformat(),candle.open,candle.high,candle.low,candle.close,candle.volume))
            await db.commit()
            return cur.rowcount == 1

    async def has_signal(self, signal_key: str) -> bool:
        async with self.connection() as db:
            cur = await db.execute("SELECT 1 FROM signals WHERE signal_key=?", (signal_key,))
            return await cur.fetchone() is not None

    async def record_strategy_decision(self, *, candle: Any, signal_key: str, strategy_id: str,
                                       signal: str, reason: str, strategy_state: dict[str, Any],
                                       order: dict[str, Any] | None = None,
                                       protection: dict[str, float | None] | None = None) -> tuple[bool, str | None]:
        """Atomically persist a candle decision, its optional order intent, and strategy checkpoint."""
        now = datetime.now(timezone.utc).isoformat()
        candle_time = candle.timestamp.astimezone(timezone.utc).isoformat()
        async with self.connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(
                "INSERT OR IGNORE INTO candles VALUES(?,?,?,?,?,?,?,?)",
                (candle.symbol, candle.timeframe, candle_time, candle.open, candle.high,
                 candle.low, candle.close, candle.volume),
            )
            cur = await db.execute(
                "INSERT OR IGNORE INTO signals(signal_key,symbol,signal,reason,created_at,strategy_id) VALUES(?,?,?,?,?,?)",
                (signal_key, candle.symbol, signal, reason[:1000], now, strategy_id),
            )
            if cur.rowcount != 1:
                await db.rollback()
                return False, None
            order_id = str(order["id"]) if order else None
            if order:
                await db.execute(
                    "INSERT INTO orders(id,created_at,symbol,side,quantity,status,reason,signal_key,stop_price,target_price) "
                    "VALUES(?,?,?,?,?,'PENDING',?,?,?,?)",
                    (order_id, now, order["symbol"], order["side"], int(order["quantity"]),
                     str(order["reason"])[:1000], signal_key, order.get("stop_price"), order.get("target_price")),
                )
            if protection:
                stop, target = protection.get("stop_price"), protection.get("target_price")
                for value in (stop, target):
                    if value is not None and (not math.isfinite(value) or value <= 0):
                        raise ValueError("Protective stop and target prices must be positive and finite")
                cur = await db.execute("SELECT side,stop_price FROM positions WHERE symbol=?", (candle.symbol,))
                current = await cur.fetchone()
                if current and stop is not None and current["stop_price"] is not None:
                    previous = float(current["stop_price"])
                    if ((current["side"] == "LONG" and stop < previous) or
                            (current["side"] == "SHORT" and stop > previous)):
                        raise ValueError("A protective stop cannot move away from the market")
                await db.execute(
                    "UPDATE positions SET stop_price=COALESCE(?,stop_price), "
                    "target_price=COALESCE(?,target_price) WHERE symbol=?",
                    (stop, target, candle.symbol),
                )
            await db.executemany(
                "INSERT INTO system_state(key,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                [
                    ("strategy_state", json.dumps(strategy_state, separators=(",", ":")), now),
                    ("strategy_last_candle", json.dumps(candle_time, separators=(",", ":")), now),
                    ("strategy_id", json.dumps(strategy_id), now),
                ],
            )
            await db.commit()
            return True, order_id

    async def log_event(self, level: str, message: str) -> None:
        async with self.connection() as db:
            await db.execute("INSERT INTO system_events(created_at,level,message) VALUES(?,?,?)", (datetime.now(timezone.utc).isoformat(),level,message[:1000]))
            await db.commit()

    async def wallet_balance(self) -> float:
        async with self.connection() as db:
            cur = await db.execute("SELECT balance FROM wallet WHERE id=1")
            return float((await cur.fetchone())[0])

    async def set_wallet_balance(self, balance: float) -> None:
        if not math.isfinite(balance) or balance <= 0:
            raise ValueError("Virtual capital must be positive")
        async with self.connection() as db:
            await db.execute("UPDATE wallet SET balance=?,updated_at=? WHERE id=1", (balance,datetime.now(timezone.utc).isoformat()))
            await db.commit()

    async def open_positions(self) -> list[dict[str, Any]]:
        async with self.connection() as db:
            cur = await db.execute("SELECT p.*,t.fees AS entry_fees FROM positions p JOIN trades t ON t.id=p.trade_id")
            return [dict(r) for r in await cur.fetchall()]

    async def recent_trades(self, limit: int = 100) -> list[dict[str, Any]]:
        async with self.connection() as db:
            cur = await db.execute("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,))
            return [dict(r) for r in await cur.fetchall()]

    async def recent_events(self, limit: int = 100) -> list[dict[str, Any]]:
        async with self.connection() as db:
            cur = await db.execute("SELECT * FROM system_events ORDER BY id DESC LIMIT ?", (limit,))
            return [dict(r) for r in await cur.fetchall()]

