from __future__ import annotations

import asyncio
import math
import os
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import AsyncIterator, Protocol
from zoneinfo import ZoneInfo


@dataclass(frozen=True, slots=True)
class Tick:
    symbol: str
    timestamp: datetime
    price: float
    volume: float

    def __post_init__(self) -> None:
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ValueError("Tick timestamp must be timezone-aware")
        if not math.isfinite(self.price) or self.price <= 0 or not math.isfinite(self.volume) or self.volume < 0:
            raise ValueError("Tick price must be positive and volume non-negative")


class Broker(Protocol):
    connected: bool
    async def authenticate(self, daily_token: str) -> None: ...
    def ticks(self) -> AsyncIterator[Tick]: ...
    async def place_order(self, symbol: str, side: str, quantity: int) -> dict[str, object]: ...
    async def cancel_order(self, order_id: str) -> bool: ...


class LiveBrokerUnavailable:
    """Explicit fail-closed adapter until a concrete broker is selected and reviewed."""
    connected = False

    async def authenticate(self, daily_token: str) -> None:
        raise RuntimeError("Live broker integration is not configured; LIVE mode is unavailable")

    def ticks(self) -> AsyncIterator[Tick]:
        raise RuntimeError("Live market data is unavailable until a broker adapter is configured")

    async def place_order(self, symbol: str, side: str, quantity: int) -> dict[str, object]:
        raise RuntimeError("Refusing live order: no live broker implementation is configured")

    async def cancel_order(self, order_id: str) -> bool:
        raise RuntimeError("Refusing live cancel: no live broker implementation is configured")


class MockFeed:
    """Repeatable 60x synthetic session feed: four ticks/second, 15s simulated spacing."""
    symbol = "NIFTY_FUT_SIM"
    IST = ZoneInfo("Asia/Kolkata")

    def __init__(self, cursor: int = 0, speed: float = 60.0) -> None:
        self.cursor = max(0, cursor)
        self.speed = max(1.0, speed)
        self.base_price = float(os.getenv("MOCK_BASE_PRICE", "24000"))
        self.seed = int(os.getenv("MOCK_SEED", "7319"))
        self._first_session = datetime(2025, 1, 2, 9, 15, tzinfo=self.IST)
        self._active_session_number = 0
        self._active_session = self._first_session
        for _ in range(self.cursor // 1501):
            self._active_session += timedelta(days=1)
            while self._active_session.weekday() >= 5:
                self._active_session += timedelta(days=1)
            self._active_session_number += 1

    def _price(self, index: int) -> float:
        # Three market regimes create repeatable crossovers, reversals, and stop scenarios.
        segment = index // 480
        local = index % 480
        slopes = (0.20, -0.24, 0.28, -0.18)
        slope = slopes[segment % len(slopes)]
        cycle = 18.0 * math.sin(index / 37.0) + 5.0 * math.sin(index / 7.0)
        return round(self.base_price + slope * local + cycle + segment * 14.0, 2)

    async def ticks(self) -> AsyncIterator[Tick]:
        while True:
            await asyncio.sleep(0.25 / self.speed * 60.0)
            i = self.cursor
            session_number, tick_number = divmod(i, 1501)
            while self._active_session_number < session_number:
                self._active_session += timedelta(days=1)
                while self._active_session.weekday() >= 5:
                    self._active_session += timedelta(days=1)
                self._active_session_number += 1
            local = self._active_session + timedelta(seconds=15 * tick_number)
            timestamp = local.astimezone(timezone.utc)
            rng = random.Random(self.seed + i)
            price = self._price(i) + rng.uniform(-0.35, 0.35)
            volume = rng.randint(1, 15)
            self.cursor += 1
            yield Tick(self.symbol, timestamp, round(price, 2), float(volume))


class CandleBuilder:
    IST = ZoneInfo("Asia/Kolkata")

    def __init__(self, symbol: str = "NIFTY_FUT_SIM", minutes: int = 5) -> None:
        self.symbol, self.minutes = symbol, minutes
        self._key: datetime | None = None
        self._values: list[float] = []
        self._volume = 0.0
        self._last_finalized_key: datetime | None = None
        self._seen_tick_times: set[datetime] = set()
        self._last_tick_timestamp: datetime | None = None

    def discard_current_bar(self) -> bool:
        """Drop a partial bucket after a restart or strategy change."""
        had_partial_bar = bool(self._key is not None and self._values)
        self._key = None
        self._values = []
        self._volume = 0.0
        self._seen_tick_times.clear()
        return had_partial_bar

    def _bucket(self, tick: Tick) -> datetime | None:
        local = tick.timestamp.astimezone(self.IST)
        if local.hour < 9 or (local.hour == 9 and local.minute < 15) or local.hour > 15 or (local.hour == 15 and local.minute >= 30):
            return None
        elapsed = (local.hour * 60 + local.minute) - (9 * 60 + 15)
        minute = 9 * 60 + 15 + (elapsed // self.minutes) * self.minutes
        return datetime(local.year, local.month, local.day, minute // 60, minute % 60, tzinfo=self.IST).astimezone(timezone.utc)

    def add_tick(self, tick: Tick):
        from strategies import Candle

        tick_time = tick.timestamp.astimezone(timezone.utc)
        if self._last_tick_timestamp is not None and tick_time <= self._last_tick_timestamp:
            return None
        self._last_tick_timestamp = tick_time
        key = self._bucket(tick)
        if key is None:
            if self._key is not None and self._values:
                candle = Candle(self.symbol, f"{self.minutes}m", self._key,
                                self._values[0], max(self._values), min(self._values), self._values[-1], self._volume)
                self._last_finalized_key = self._key
                self._key, self._values, self._volume = None, [], 0.0
                self._seen_tick_times.clear()
                return candle
            return None
        if ((self._last_finalized_key is not None and key <= self._last_finalized_key)
                or (self._key is not None and key < self._key)):
            return None
        if tick_time in self._seen_tick_times:
            return None
        completed = None
        if self._key is not None and key != self._key:
            if self._values:
                completed = Candle(self.symbol, f"{self.minutes}m", self._key,
                                   self._values[0], max(self._values), min(self._values), self._values[-1], self._volume)
                self._last_finalized_key = self._key
        if key != self._key:
            self._key, self._values, self._volume = key, [], 0.0
            self._seen_tick_times.clear()
        self._seen_tick_times.add(tick_time)
        self._values.append(tick.price)
        self._volume += tick.volume
        return completed
