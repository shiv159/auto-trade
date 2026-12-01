from datetime import datetime, timezone

import pytest

from app.broker_live import Tick
from app.broker_paper import PaperBroker
from app.database import Database


@pytest.mark.asyncio
async def test_paper_fill_and_round_trip_account_for_both_fees(tmp_path):
    db=Database(tmp_path/"paper.sqlite3")
    await db.initialize()
    broker=PaperBroker(db,slippage_ticks=0,tick_size=.05,fee_per_order=2,point_value=1)
    await broker.submit_market({"symbol":"TEST","side":"BUY","quantity":1,"stop_price":95,"reason":"test"})
    fills=await broker.on_tick(Tick("TEST",datetime(2025,1,2,tzinfo=timezone.utc),100,1))
    assert fills[0]["price"]==100
    assert len(await db.open_positions())==1
    await broker.flatten_all("test exit",110)
    trade=(await db.recent_trades())[0]
    assert trade["status"]=="CLOSED"
    assert trade["fees"]==4
    assert trade["pnl"]==6
    assert await db.wallet_balance()==1000006
