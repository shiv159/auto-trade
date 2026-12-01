from __future__ import annotations

import asyncio
import json
import math
import os
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from strategies import Candle, Signal, Strategy, StrategyContext

from .broker_live import CandleBuilder, MockFeed, Tick, LiveBrokerUnavailable
from .broker_paper import PaperBroker
from .database import Database
from strategies.nifty_orb import NiftyOrbBaseStrategy, NiftyOrbExtraFiltersStrategy, NiftyOrbStrategy


STRATEGY_FACTORIES = {
    "nifty-orb-base": NiftyOrbBaseStrategy,
    "nifty-orb-extra-filters": NiftyOrbExtraFiltersStrategy,
}


def create_strategy(strategy_id: str) -> NiftyOrbStrategy | None:
    factory = STRATEGY_FACTORIES.get(strategy_id)
    if factory is None:
        return None
    strategy = factory()
    strategy.config = replace(strategy.config, lot_size=int(os.getenv("LOT_SIZE", str(strategy.config.lot_size))))
    return strategy


class TradingEngine:
    IST = ZoneInfo("Asia/Kolkata")
    def __init__(self, database: Database | None = None) -> None:
        self.db = database or Database()
        self.mode = "OFF"
        self.strategy_id = "none"
        self.strategy: Strategy | None = None
        # The ORB implementations and local runner both consume 1-minute bars.
        self.builder = CandleBuilder(minutes=1)
        self.broker = PaperBroker(self.db,
            slippage_ticks=int(os.getenv("SLIPPAGE_TICKS", "10")), tick_size=float(os.getenv("TICK_SIZE", ".05")),
            fee_per_order=float(os.getenv("FEE_PER_ORDER", "20")), point_value=float(os.getenv("POINT_VALUE", "1")))
        self.live_broker = LiveBrokerUnavailable()
        self.feed: MockFeed | None = None
        self.last_price: float | None = None
        self.last_tick: Tick | None = None
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._stopping = False
        self.error: str | None = None
        self.config = {"capital": float(os.getenv("INITIAL_CAPITAL", "1000000")),
                       "risk_pct": float(os.getenv("RISK_PER_TRADE_PCT", ".5")),
                       "max_daily_loss": float(os.getenv("MAX_DAILY_LOSS", "10000")),
                       "max_daily_loss_pct": float(os.getenv("MAX_DAILY_LOSS_PCT", "1")),
                       "point_value": float(os.getenv("POINT_VALUE", "1")),
                       "tick_size": float(os.getenv("TICK_SIZE", ".05")),
                       "quantity_step": int(os.getenv("QUANTITY_STEP", "1")),
                       "margin_requirement": float(os.getenv("MARGIN_REQUIREMENT", ".10")),
                       "slippage_ticks": int(os.getenv("SLIPPAGE_TICKS", "10")),
                       "fee_per_order": float(os.getenv("FEE_PER_ORDER", "20"))}
        self._session_date: str | None = None
        self._session_baseline = self.config["capital"]
        self._mock_cursor = 0
        self._discard_first_bar = False

    async def start(self) -> None:
        await self.db.initialize()
        snapshot = await self.db.load_runtime_snapshot()
        saved_mode = snapshot.mode
        self.mode = saved_mode if saved_mode in {"OFF", "PAPER"} else "OFF"
        self.strategy_id = snapshot.strategy_id if snapshot.strategy_id in STRATEGY_FACTORIES else "none"
        if snapshot.strategy_id not in {"none", *STRATEGY_FACTORIES}:
            self.error = f"Recovery validation failed: unknown strategy {snapshot.strategy_id}"
        if snapshot.mode not in {"OFF", "PAPER"}:
            self.mode = "OFF"
            self.error = "Recovery validation failed: unknown persisted mode"
        default_config = dict(self.config)
        try:
            saved_config = snapshot.state.get("config", {})
            if not isinstance(saved_config, dict):
                raise ValueError("persisted configuration is not an object")
            self.config.update(saved_config)
            self.strategy = create_strategy(self.strategy_id)
            saved_strategy_state = snapshot.state.get("strategy_state")
            if self.strategy is not None and saved_strategy_state is not None:
                self.strategy.restore_state(saved_strategy_state)
            elif saved_mode == "PAPER" and (self.strategy is None or saved_strategy_state is None):
                raise ValueError("persisted PAPER mode has no registered strategy checkpoint")
            self._session_date = snapshot.state.get("session_date")
            self._session_baseline = float(snapshot.state.get("session_baseline", snapshot.wallet))
            if not math.isfinite(self._session_baseline) or self._session_baseline <= 0:
                raise ValueError("invalid persisted daily baseline")
            self._mock_cursor = int(snapshot.state.get("mock_cursor", 0))
            saved_mark = snapshot.state.get("last_mark")
            if saved_mark is not None:
                saved_mark = float(saved_mark)
                if not math.isfinite(saved_mark) or saved_mark <= 0:
                    raise ValueError("invalid persisted market mark")
                self.last_price = saved_mark
                saved_tick_time = snapshot.state.get("last_tick_timestamp")
                if saved_tick_time:
                    self.last_tick = Tick("NIFTY_FUT_SIM", datetime.fromisoformat(saved_tick_time), saved_mark, 0)
            numeric = (self.config["capital"], self.config["risk_pct"], self.config["max_daily_loss"],
                       self.config["max_daily_loss_pct"], self.config["point_value"], self.config["tick_size"],
                       self.config["margin_requirement"], self.config["fee_per_order"])
            if self._mock_cursor < 0 or snapshot.wallet <= 0 or not math.isfinite(snapshot.wallet) or not all(math.isfinite(float(value)) for value in numeric):
                raise ValueError("non-finite configuration or invalid feed cursor")
            if (self.config["capital"] <= 0 or not 0 < self.config["risk_pct"] <= 5 or
                    self.config["max_daily_loss"] <= 0 or not 0 < self.config["max_daily_loss_pct"] <= 100 or
                    self.config["point_value"] <= 0 or self.config["tick_size"] <= 0 or
                    self.config["quantity_step"] <= 0 or self.config["slippage_ticks"] < 0 or
                    self.config["fee_per_order"] < 0 or not 0 < self.config["margin_requirement"] <= 1):
                raise ValueError("recovered risk or instrument configuration is outside allowed bounds")
            self.broker.slippage_ticks = int(self.config["slippage_ticks"])
            self.broker.tick_size = float(self.config["tick_size"])
            self.broker.fee_per_order = float(self.config["fee_per_order"])
            self.broker.point_value = float(self.config["point_value"])
            for position in snapshot.positions:
                if (position["side"] not in {"LONG", "SHORT"} or int(position["quantity"]) <= 0 or
                        float(position["entry_price"]) <= 0 or (position["stop_price"] is not None and float(position["stop_price"]) <= 0) or
                        (position.get("target_price") is not None and float(position["target_price"]) <= 0)):
                    raise ValueError("recovered position failed validation")
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            self.mode = "OFF"
            self.error = f"Recovery validation failed: {exc}"
            self.config = default_config
            self.strategy = None
            self.strategy_id = "none"
            self._session_date = None
            self._session_baseline = snapshot.wallet
            self._mock_cursor = 0
            self.last_price = None
            self.last_tick = None
            await self.db.set_states({"mode": "OFF", "strategy_id": "none", "strategy_state": None})
            await self.db.log_event("ERROR", self.error)
        async with self.db.connection() as db:
            cur = await db.execute("UPDATE orders SET status='CANCELLED',reason='Cancelled on safe restart recovery' WHERE status='PENDING'")
            recovered_pending = cur.rowcount
            await db.commit()
        if recovered_pending:
            await self.db.log_event("WARNING", f"Cancelled {recovered_pending} unfilled paper order(s) during restart recovery")
        if saved_mode == "PAPER" or saved_mode == "LIVE":
            self.mode = "OFF"
            await self.db.set_state("mode", "OFF")
            await self.db.log_event("WARNING", "Runtime restored in OFF; review strategy, position, and feed before selecting PAPER")
        if os.getenv("USE_MOCK_FEED", "true").lower() == "true":
            self.feed = MockFeed(self._mock_cursor, float(os.getenv("MOCK_SPEED", "60")))
            _, session_tick = divmod(self._mock_cursor, 1501)
            self._discard_first_bar = session_tick % 4 != 0
        elif saved_mode in {"PAPER", "LIVE"} or snapshot.positions:
            self.mode = "OFF"
            self.error = "PAPER PAUSED: open state has no configured market data feed"
            await self.db.set_state("mode", "OFF")
            await self.db.log_event("ERROR", self.error)
        self._stopping = False
        self._task = asyncio.create_task(self._run(), name="trading-engine")

    async def stop(self) -> None:
        self._stopping = True
        if self._task:
            self._task.cancel()
            try: await self._task
            except asyncio.CancelledError: pass
            self._task = None
        await self._persist()

    async def _run(self) -> None:
        if not self.feed: return
        while not self._stopping:
            try:
                async for tick in self.feed.ticks():
                    if self._stopping: return
                    if self.error and self.error.startswith("PAPER PAUSED:"):
                        self.error = None
                    await self.on_tick(tick)
                if self._stopping: return
                raise RuntimeError("Market feed stream ended unexpectedly")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.error = f"PAPER PAUSED: {type(exc).__name__}: {exc}"
                try: await self.db.log_event("ERROR", self.error)
                except Exception: pass
                await asyncio.sleep(1)

    async def on_tick(self, tick: Tick) -> None:
        async with self._lock:
            if self.last_tick is not None and tick.timestamp <= self.last_tick.timestamp:
                await self.db.log_event("WARNING", "Ignored duplicate or out-of-order tick")
                return
            self.last_price = tick.price
            self.last_tick = tick
            session = tick.timestamp.astimezone(self.IST).date().isoformat()
            if self._session_date != session:
                self._session_date = session
                self._session_baseline = await self.db.wallet_balance()
            if self.feed: self._mock_cursor = self.feed.cursor
            await self._check_stops(tick)
            await self._check_daily_loss(tick)
            await self._fill_pending(tick)
            await self._check_stops(tick)
            await self._check_daily_loss(tick)
            candle = self.builder.add_tick(tick)
            if candle is not None:
                await self._on_candle(candle)
                await self._fill_pending(tick)
                await self._check_stops(tick)
                await self._check_daily_loss(tick)
            await self._persist()

    async def _fill_pending(self, tick: Tick) -> None:
        for fill in await self.broker.on_tick(tick):
            await self.db.log_event(
                "INFO",
                f"Paper fill {fill['side']} {fill['price']} fee={fill['fee']} slippage={fill['slippage_cost']}",
            )

    async def _on_candle(self, candle: Candle) -> None:
        if self._discard_first_bar:
            self._discard_first_bar = False
            await self.db.record_candle(candle)
            await self.db.log_event("WARNING", "Skipped partial candle after restart or strategy change")
            return
        if self.strategy is None:
            await self.db.record_candle(candle)
            return
        signal_key = f"{self.strategy_id}:{candle.symbol}:{candle.timeframe}:{candle.timestamp.isoformat()}"
        if await self.db.has_signal(signal_key):
            return
        positions = await self.db.open_positions()
        pos = positions[0] if positions else None
        context = StrategyContext(pos["side"] if pos else None, int(pos["quantity"]) if pos else 0,
            float(pos["entry_price"]) if pos else None, candle.timestamp.astimezone(self.IST).date(), candle.close,
            candle.timestamp.astimezone(self.IST).hour == 15 and candle.timestamp.astimezone(self.IST).minute >= 15)
        decision = self.strategy.on_candle(candle, context)

        order_intent: dict[str, object] | None = None
        target = "LONG" if decision.signal == Signal.BUY else "SHORT" if decision.signal == Signal.SELL else None
        if decision.signal == Signal.EXIT:
            if pos:
                order_intent = {"symbol": candle.symbol, "side": "EXIT", "quantity": pos["quantity"],
                                "stop_price": None, "target_price": None, "reason": decision.reason}
        elif target is not None and not (pos and pos["side"] == target) and self.mode == "PAPER":
            entry = candle.close
            stop = decision.stop_price
            if stop is None:
                stop = entry * (1 - .005 if target == "LONG" else 1 + .005)
            tick_size = float(self.config["tick_size"])
            stop_ticks = stop / tick_size
            stop = (math.floor(stop_ticks + 1e-10) if target == "LONG" else math.ceil(stop_ticks - 1e-10)) * tick_size
            point_value = float(self.config["point_value"])
            margin_requirement = float(self.config["margin_requirement"])
            wallet = await self.db.wallet_balance()
            risk_cash = wallet * float(self.config["risk_pct"]) / 100
            strategy_config = getattr(self.strategy, "config", None)
            lot_size = int(getattr(strategy_config, "lot_size", 1))
            max_lots = int(getattr(strategy_config, "max_lots", 1))
            step = math.lcm(int(self.config["quantity_step"]), max(1, lot_size))
            distance = abs(entry - stop)
            if (not math.isfinite(distance) or distance <= 0 or step <= 0 or point_value <= 0 or
                    not 0 < margin_requirement <= 1):
                await self.db.log_event("ERROR", "Entry rejected: invalid instrument or protective-stop settings")
            else:
                risk_per_lot = distance * point_value * lot_size
                configured_risk = float(getattr(strategy_config, "max_risk_inr", risk_cash))
                risk_budget = min(risk_cash, configured_risk)
                lots_at_risk = int(risk_budget // max(risk_per_lot, 1e-12))
                if getattr(strategy_config, "sizing_mode", "") == "Fixed Lots":
                    wanted_lots = min(max_lots, int(getattr(strategy_config, "fixed_lots", 1)))
                else:
                    wanted_lots = max_lots
                qty = min(wanted_lots, lots_at_risk) * lot_size
                max_affordable = math.floor((wallet / (entry * point_value * margin_requirement)) / step) * step
                qty = min(qty, max_affordable)
                if qty <= 0:
                    await self.db.log_event("WARNING", "Entry rejected: risk or margin sizing produced zero quantity")
                else:
                    order_intent = {
                        "symbol": candle.symbol,
                        "side": "BUY" if target == "LONG" else "SELL",
                        "quantity": qty,
                        "stop_price": stop,
                        "target_price": (math.ceil(decision.target_price / tick_size - 1e-10) * tick_size
                                         if decision.target_price is not None and target == "LONG" else
                                         math.floor(decision.target_price / tick_size + 1e-10) * tick_size
                                         if decision.target_price is not None else None),
                        "reason": decision.reason,
                    }

        protection = None
        if pos and (decision.stop_price is not None or decision.target_price is not None):
            tick_size = float(self.config["tick_size"])
            protection = {
                "stop_price": (
                    math.floor(decision.stop_price / tick_size + 1e-10) * tick_size
                    if decision.stop_price is not None and pos["side"] == "LONG" else
                    math.ceil(decision.stop_price / tick_size - 1e-10) * tick_size
                    if decision.stop_price is not None else None
                ),
                "target_price": (
                    math.ceil(decision.target_price / tick_size - 1e-10) * tick_size
                    if decision.target_price is not None and pos["side"] == "LONG" else
                    math.floor(decision.target_price / tick_size + 1e-10) * tick_size
                    if decision.target_price is not None else None
                ),
            }

        decision_record = {
            "candle": candle,
            "signal_key": signal_key,
            "strategy_id": self.strategy_id,
            "signal": decision.signal.value,
            "reason": decision.reason,
            "strategy_state": self.strategy.dump_state(),
            "protection": protection,
        }
        if order_intent is not None:
            created = await self.broker.submit_market(order_intent, decision=decision_record)
        else:
            created, _ = await self.db.record_strategy_decision(**decision_record)
        if not created:
            return
        await self.db.log_event("INFO", f"{decision.signal.value} {candle.symbol} {candle.timestamp.isoformat()}: {decision.reason}")

    async def _check_stops(self, tick: Tick) -> None:
        for pos in await self.db.open_positions():
            stop = pos["stop_price"]
            target = pos.get("target_price")
            stop_hit = stop is not None and ((pos["side"] == "LONG" and tick.price <= stop) or (pos["side"] == "SHORT" and tick.price >= stop))
            target_hit = target is not None and ((pos["side"] == "LONG" and tick.price >= target) or (pos["side"] == "SHORT" and tick.price <= target))
            if stop_hit or target_hit:
                reason = "Protective stop" if stop_hit else "Profit target"
                await self.broker.flatten_all(reason, tick.price, tick.timestamp)
                await self.db.log_event("WARNING", f"{reason} filled for {pos['symbol']}")
                return

    async def _check_daily_loss(self, tick: Tick) -> None:
        session = tick.timestamp.astimezone(self.IST).date().isoformat()
        if self._session_date != session:
            self._session_date, self._session_baseline = session, await self.db.wallet_balance()
        realized = self._session_baseline - await self.db.wallet_balance()
        unrealized = 0.0
        for pos in await self.db.open_positions():
            unrealized += (tick.price-float(pos["entry_price"])) * int(pos["quantity"]) * float(self.config["point_value"]) * (1 if pos["side"]=="LONG" else -1)
        loss = realized - unrealized
        threshold = min(float(self.config["max_daily_loss"]), self._session_baseline * float(self.config["max_daily_loss_pct"]) / 100)
        if self.mode == "PAPER" and threshold > 0 and loss >= threshold:
            self.mode = "OFF"
            try:
                await self.db.set_state("mode", "OFF")
            except Exception as exc:
                self.error = f"Daily loss limit: mode latched OFF in memory; persistence failed: {exc}"
            try:
                await self.broker.flatten_all("Daily loss limit", tick.price, tick.timestamp)
                await self.db.log_event("ERROR", f"Daily loss limit reached ({loss:.2f}); switched OFF and flattened")
            except Exception as exc:
                self.error = f"Daily loss limit flatten/persistence failed: {exc}"
                try: await self.db.log_event("CRITICAL", self.error)
                except Exception: pass

    async def set_mode(self, mode: str) -> None:
        async with self._lock:
            mode = mode.upper()
            if mode not in {"OFF", "PAPER", "LIVE"}: raise ValueError("Mode must be OFF, PAPER, or LIVE")
            if mode == "LIVE":
                await self.db.log_event("WARNING", "LIVE mode refused: no concrete broker implementation is configured")
                raise RuntimeError("LIVE mode is unavailable")
            if mode == "PAPER" and self.feed is None:
                raise RuntimeError("PAPER mode requires a configured market data feed")
            self.mode = mode
            if mode == "OFF": await self.broker.cancel_all("Manual OFF")
            await self.db.set_state("mode", mode)
            await self._persist()

    async def select_strategy(self, strategy_id: str) -> None:
        async with self._lock:
            if strategy_id != "none" and strategy_id not in STRATEGY_FACTORIES:
                raise ValueError("Unknown strategy")
            if await self.db.open_positions():
                raise RuntimeError("Close the open position before changing strategy")
            await self.broker.cancel_all("Strategy changed")
            self.strategy_id = strategy_id
            self.strategy = create_strategy(strategy_id)
            self._discard_first_bar = self.builder.discard_current_bar()
            await self.db.set_states({
                "strategy_id": strategy_id,
                "strategy_state": None,
                "strategy_last_candle": None,
            })
            await self._persist()
            await self.db.log_event("INFO", f"Selected strategy: {strategy_id}")

    async def set_risk(self, *, risk_pct: float | None = None, max_daily_loss: float | None = None) -> None:
        async with self._lock:
            if risk_pct is not None:
                if not 0 < risk_pct <= 5: raise ValueError("Risk per trade must be between 0 and 5 percent")
                self.config["risk_pct"] = risk_pct
            if max_daily_loss is not None:
                if max_daily_loss <= 0: raise ValueError("Daily loss limit must be positive")
                self.config["max_daily_loss"] = max_daily_loss
            await self._persist()
            if self.last_tick is not None:
                await self._check_daily_loss(self.last_tick)

    async def set_capital(self, capital: float) -> None:
        async with self._lock:
            if capital < 1000:
                raise ValueError("Virtual capital must be at least ₹1,000")
            if await self.db.open_positions():
                if abs(capital - float(self.config["capital"])) > 0.01:
                    raise RuntimeError("Close the open position before changing virtual capital")
                return
            self.config["capital"] = capital
            await self.db.set_wallet_balance(capital)
            self._session_baseline = capital
            await self._persist()

    async def kill_switch(self) -> list[dict[str, object]]:
        async with self._lock:
            # Latch OFF in memory first so a database error cannot reactivate entries.
            self.mode = "OFF"
            try: await self.db.set_state("mode", "OFF")
            except Exception as exc:
                self.error = f"KILL SWITCH: mode latched OFF in memory; persistence failed: {exc}"
                try: await self.db.log_event("ERROR", self.error)
                except Exception: pass
            await self.broker.cancel_all("KILL SWITCH")
            positions = await self.db.open_positions()
            fallback_mark = float(positions[0]["entry_price"]) if positions else 0.01
            closed = await self.broker.flatten_all("KILL SWITCH", self.last_price or fallback_mark,
                                                   self.last_tick.timestamp if self.last_tick else None)
            await self.db.log_event("CRITICAL", f"KILL SWITCH activated; {len(closed)} position(s) flattened")
            await self._persist()
            return closed

    async def _persist(self) -> None:
        await self.db.set_states({
            "mode": self.mode,
            "strategy_id": self.strategy_id,
            "config": self.config,
            "session_date": self._session_date,
            "session_baseline": self._session_baseline,
            "mock_cursor": self._mock_cursor,
            "last_mark": self.last_price,
            "last_tick_timestamp": self.last_tick.timestamp.isoformat() if self.last_tick else None,
        })

    async def dashboard(self) -> dict[str, Any]:
        trades = await self.db.recent_trades(500)
        today = datetime.fromisoformat(self._session_date).date() if self._session_date else datetime.now(self.IST).date()
        closed = [t for t in trades if t["status"] == "CLOSED" and t.get("closed_at") and
                  datetime.fromisoformat(str(t["closed_at"])).astimezone(self.IST).date() == today]
        realized_pnl = sum(float(t["pnl"]) for t in closed)
        positions = await self.db.open_positions()
        unrealized_pnl = sum((self.last_price-float(p["entry_price"]))*int(p["quantity"])*float(self.config["point_value"])*(1 if p["side"]=="LONG" else -1)-float(p.get("entry_fees",0)) for p in positions) if self.last_price else 0
        wins = sum(1 for t in closed if t["pnl"] > 0)
        return {"mode":self.mode,"connection":"Mock Feed" if self.feed else "Disconnected","balance":await self.db.wallet_balance(),
                "pnl":realized_pnl+unrealized_pnl,"realized_pnl":realized_pnl,"unrealized_pnl":unrealized_pnl,
                "closed_trades_today":len(closed),"position":positions[0] if positions else None,
                "win_rate":100*wins/len(closed) if closed else 0,
                "symbol":self.last_tick.symbol if self.last_tick else "NIFTY_FUT_SIM",
                "last_tick":self.last_tick.timestamp.isoformat() if self.last_tick else None,
                "last_price":self.last_tick.price if self.last_tick else None,
                "trades":trades,"events":await self.db.recent_events(100),"error":self.error,
                "strategy":self.strategy_id,
                "strategy_label":self.strategy_id.replace("-", " ").title() if self.strategy else "No strategy loaded"}
