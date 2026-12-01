from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Protocol


class Signal(StrEnum):
    BUY = "BUY"
    SELL = "SELL"
    EXIT = "EXIT"
    HOLD = "HOLD"


@dataclass(frozen=True, slots=True)
class Candle:
    symbol: str
    timeframe: str
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float

    def __post_init__(self) -> None:
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ValueError("Candle timestamp must be timezone-aware")
        if min(self.open, self.high, self.low, self.close) <= 0 or self.volume < 0:
            raise ValueError("Candle prices must be positive and volume non-negative")
        if self.high < max(self.open, self.close, self.low) or self.low > min(self.open, self.close, self.high):
            raise ValueError("Invalid OHLC bounds")


@dataclass(frozen=True, slots=True)
class StrategyContext:
    position_side: str | None = None
    position_quantity: int = 0
    average_price: float | None = None
    session_date: date | None = None
    last_mark_price: float | None = None
    end_of_session: bool = False


@dataclass(frozen=True, slots=True)
class StrategyDecision:
    signal: Signal
    reason: str
    stop_price: float | None = None
    target_price: float | None = None


class Strategy(Protocol):
    strategy_id: str

    def on_candle(self, candle: Candle, context: StrategyContext) -> StrategyDecision: ...
    def dump_state(self) -> dict[str, object]: ...
    def restore_state(self, state: dict[str, object]) -> None: ...
