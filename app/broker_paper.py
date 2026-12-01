from __future__ import annotations

import asyncio
import math
import uuid
from datetime import datetime, timezone

from .database import Database


class PaperBroker:
    def __init__(self, database: Database, *, slippage_ticks: int = 10, tick_size: float = .05,
                 fee_per_order: float = 20.0, point_value: float = 1.0) -> None:
        if slippage_ticks < 0 or tick_size <= 0 or fee_per_order < 0 or point_value <= 0:
            raise ValueError("Invalid paper execution configuration")
        self.db, self.slippage_ticks, self.tick_size = database, slippage_ticks, tick_size
        self.fee_per_order, self.point_value = fee_per_order, point_value
        self.pending: list[dict[str, object]] = []
        self._lock = asyncio.Lock()

    async def submit_market(self, intent: dict[str, object], *, decision: dict[str, object] | None = None) -> str | None:
        order_id = str(uuid.uuid4())
        order = {**intent, "id": order_id, "status": "PENDING",
                 "created_at": datetime.now(timezone.utc).isoformat()}
        async with self._lock:
            if decision:
                created, persisted_id = await self.db.record_strategy_decision(
                    candle=decision["candle"], signal_key=str(decision["signal_key"]),
                    strategy_id=str(decision["strategy_id"]), signal=str(decision["signal"]),
                    reason=str(decision["reason"]), strategy_state=decision["strategy_state"],
                    order=order, protection=decision.get("protection"),
                )
                if not created:
                    return None
                assert persisted_id == order_id
            else:
                async with self.db.connection() as db:
                    await db.execute(
                        "INSERT INTO orders(id,created_at,symbol,side,quantity,status,reason,stop_price,target_price) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (order_id, order["created_at"], order["symbol"], order["side"],
                         order["quantity"], "PENDING", order["reason"],
                         order.get("stop_price"), order.get("target_price")),
                    )
                    await db.commit()
            self.pending.append(order)
        return order_id

    async def on_tick(self, tick) -> list[dict[str, object]]:
        fills: list[dict[str, object]] = []
        async with self._lock:
            orders, self.pending = self.pending, []
            for index, order in enumerate(orders):
                try:
                    fills.extend(await self._fill_order(order, tick))
                except Exception:
                    self.pending.extend(orders[index:])
                    raise
        return fills

    async def _fill_order(self, order: dict[str, object], tick) -> list[dict[str, object]]:
        side = str(order["side"])
        target_side = "LONG" if side == "BUY" else "SHORT" if side == "SELL" else None
        timestamp = tick.timestamp.astimezone(timezone.utc).isoformat()
        completed: list[dict[str, object]] = []
        fees = 0.0
        fill_price: float | None = None

        async with self.db.connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(
                "SELECT p.*,t.fees AS entry_fees FROM positions p JOIN trades t ON t.id=p.trade_id WHERE p.symbol=?",
                (order["symbol"],),
            )
            current = await cur.fetchone()
            if current is not None and target_side == current["side"]:
                await db.execute("UPDATE orders SET status='CANCELLED',reason='Position already has target side' WHERE id=?",
                                 (order["id"],))
                await db.commit()
                return []
            if side == "EXIT" and current is None:
                await db.execute("UPDATE orders SET status='CANCELLED',reason='No open position to exit' WHERE id=?",
                                 (order["id"],))
                await db.commit()
                return []

            sequence = 1
            if current is not None:
                exit_fill = await self._close_in_transaction(
                    db, dict(current),
                    self._slipped_price(tick.price, 1 if current["side"] == "SHORT" else -1),
                    str(order["reason"]), timestamp, str(order["id"]), sequence, float(tick.price),
                )
                completed.append(exit_fill)
                fees += self.fee_per_order
                fill_price = float(exit_fill["price"])
                sequence += 1

            if target_side:
                quantity = int(order["quantity"])
                if quantity <= 0:
                    await db.execute("UPDATE orders SET status='REJECTED',reason='Quantity must be positive' WHERE id=?",
                                     (order["id"],))
                    await db.commit()
                    return []
                entry_price = self._slipped_price(tick.price, 1 if target_side == "LONG" else -1)
                completed.append(await self._open_in_transaction(
                    db, order, target_side, quantity, entry_price, timestamp, sequence, float(tick.price),
                ))
                fees += self.fee_per_order
                fill_price = entry_price

            await db.execute("UPDATE orders SET status='FILLED',price=?,fee=? WHERE id=?",
                             (fill_price, fees, order["id"]))
            await db.commit()
        return completed

    async def _open_in_transaction(self, db, order, side: str, quantity: int,
                                   price: float, timestamp: str, sequence: int,
                                   reference_price: float) -> dict[str, object]:
        cur = await db.execute(
            "INSERT INTO trades(created_at,mode,symbol,side,quantity,entry_price,fees,reason,status) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (timestamp, "PAPER", order["symbol"], side, quantity, price,
             self.fee_per_order, order["reason"], "OPEN"),
        )
        trade_id = cur.lastrowid
        await db.execute(
            "INSERT INTO positions(symbol,side,quantity,entry_price,stop_price,target_price,trade_id,opened_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (order["symbol"], side, quantity, price, order.get("stop_price"),
             order.get("target_price"), trade_id, timestamp),
        )
        await db.execute("UPDATE wallet SET balance=balance-?,updated_at=? WHERE id=1",
                         (self.fee_per_order, timestamp))
        await db.execute(
            "INSERT INTO fills(order_id,trade_id,sequence,symbol,side,quantity,price,fee,timestamp,reference_price,slippage_cost) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (order["id"], trade_id, sequence, order["symbol"], side, quantity,
             price, self.fee_per_order, timestamp, reference_price,
             abs(price - reference_price) * quantity * self.point_value),
        )
        return {"id": order["id"], "side": "BUY" if side == "LONG" else "SELL",
                "price": price, "fee": self.fee_per_order,
                "slippage_cost": abs(price - reference_price) * quantity * self.point_value}

    async def _close_in_transaction(self, db, position, exit_price: float, reason: str,
                                    timestamp: str, order_id: str, sequence: int,
                                    reference_price: float) -> dict[str, object]:
        direction = 1 if position["side"] == "LONG" else -1
        gross = (exit_price - float(position["entry_price"])) * int(position["quantity"]) * self.point_value * direction
        realized_after_exit_fee = gross - self.fee_per_order
        net_pnl = realized_after_exit_fee - float(position["entry_fees"])
        await db.execute(
            "UPDATE trades SET exit_price=?,pnl=?,fees=fees+?,reason=?,status='CLOSED',closed_at=? WHERE id=?",
            (exit_price, net_pnl, self.fee_per_order, reason, timestamp, position["trade_id"]),
        )
        await db.execute("DELETE FROM positions WHERE id=?", (position["id"],))
        await db.execute("UPDATE wallet SET balance=balance+?,updated_at=? WHERE id=1",
                         (realized_after_exit_fee, timestamp))
        side = "SELL" if position["side"] == "LONG" else "BUY"
        await db.execute(
            "INSERT INTO fills(order_id,trade_id,sequence,symbol,side,quantity,price,fee,timestamp,reference_price,slippage_cost) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (order_id, position["trade_id"], sequence, position["symbol"], side,
             position["quantity"], exit_price, self.fee_per_order, timestamp, reference_price,
             abs(exit_price - reference_price) * int(position["quantity"]) * self.point_value),
        )
        return {"id": order_id, "side": "EXIT", "price": exit_price,
                "fee": self.fee_per_order, "pnl": net_pnl,
                "slippage_cost": abs(exit_price - reference_price) * int(position["quantity"]) * self.point_value}

    def _slipped_price(self, price: float, direction: int) -> float:
        raw = price + direction * self.slippage_ticks * self.tick_size
        ticks = raw / self.tick_size
        ticks = math.ceil(ticks - 1e-10) if direction > 0 else math.floor(ticks + 1e-10)
        return round(ticks * self.tick_size, 8)

    async def cancel_all(self, reason: str = "Cancelled") -> None:
        async with self._lock:
            async with self.db.connection() as db:
                for order in self.pending:
                    await db.execute("UPDATE orders SET status='CANCELLED',reason=? WHERE id=?",
                                     (reason, order["id"]))
                await db.commit()
            self.pending.clear()

    async def flatten_all(self, reason: str, mark_price: float, timestamp=None) -> list[dict[str, object]]:
        await self.cancel_all(reason)
        closed: list[dict[str, object]] = []
        fill_time = (timestamp.astimezone(timezone.utc) if timestamp else datetime.now(timezone.utc)).isoformat()
        for position in await self.db.open_positions():
            order_id = str(uuid.uuid4())
            price = self._slipped_price(mark_price, -1 if position["side"] == "LONG" else 1)
            async with self.db.connection() as db:
                await db.execute("BEGIN IMMEDIATE")
                await db.execute(
                    "INSERT INTO orders(id,created_at,symbol,side,quantity,status,reason) VALUES(?,?,?,?,?,'PENDING',?)",
                    (order_id, fill_time, position["symbol"], "EXIT", position["quantity"], reason),
                )
                fill = await self._close_in_transaction(
                    db, position, price, reason, fill_time, order_id, 1, mark_price,
                )
                await db.execute("UPDATE orders SET status='FILLED',price=?,fee=? WHERE id=?",
                                 (price, self.fee_per_order, order_id))
                await db.commit()
            closed.append({"symbol": position["symbol"], "price": price,
                           "pnl": fill["pnl"], "order_id": order_id})
        return closed
