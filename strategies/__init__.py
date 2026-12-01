"""Shared strategy contract used by the app and local backtester."""

from .base import Candle, Signal, Strategy, StrategyContext, StrategyDecision

__all__ = ["Candle", "Signal", "Strategy", "StrategyContext", "StrategyDecision"]
