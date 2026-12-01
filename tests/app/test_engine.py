from datetime import datetime, timedelta, timezone

import pytest
import asyncio

from app.broker_live import CandleBuilder, Tick
from app.engine import TradingEngine
from app.database import Database
from app.broker_live import MockFeed


def test_candle_builder_aligns_to_0915_ist_and_finalizes_once():
    builder=CandleBuilder()
    start=datetime(2025,1,2,3,45,tzinfo=timezone.utc)
    assert builder.add_tick(Tick("NIFTY_FUT_SIM",start,100,1)) is None
    assert builder.add_tick(Tick("NIFTY_FUT_SIM",start+timedelta(minutes=5),101,1)) is not None
    assert builder.add_tick(Tick("NIFTY_FUT_SIM",start+timedelta(minutes=5),101,1)) is None


@pytest.mark.asyncio
async def test_kill_switch_persists_off_and_live_fails_closed(tmp_path,monkeypatch):
    monkeypatch.setenv("USE_MOCK_FEED","false")
    engine=TradingEngine(Database(tmp_path/"engine.sqlite3"))
    await engine.start()
    engine.feed=MockFeed(speed=60)
    with pytest.raises(RuntimeError):
        await engine.set_mode("LIVE")
    await engine.set_mode("PAPER")
    await engine.broker.submit_market({"symbol":"NIFTY_FUT_SIM","side":"BUY","quantity":1,"stop_price":1,"reason":"test position"})
    engine.broker.slippage_ticks=0
    await engine.on_tick(Tick("NIFTY_FUT_SIM",datetime(2025,1,2,3,45,tzinfo=timezone.utc),100,1))
    closed=await engine.kill_switch()
    assert len(closed)==1
    assert engine.mode=="OFF"
    assert not await engine.db.open_positions()
    assert (await engine.db.recent_trades())[0]["status"]=="CLOSED"
    assert await engine.db.get_state("mode")=="OFF"
    await engine.stop()


@pytest.mark.asyncio
async def test_mock_feed_resumes_with_same_next_tick():
    first=MockFeed(speed=60)
    iterator=first.ticks()
    await anext(iterator)
    expected=await asyncio.wait_for(anext(iterator),timeout=1)
    resumed=MockFeed(cursor=1,speed=60)
    actual=await asyncio.wait_for(anext(resumed.ticks()),timeout=1)
    assert actual==expected


@pytest.mark.asyncio
async def test_daily_loss_latches_off_and_flattens(tmp_path,monkeypatch):
    monkeypatch.setenv("USE_MOCK_FEED","false")
    engine=TradingEngine(Database(tmp_path/"risk.sqlite3"))
    await engine.start()
    engine.feed=MockFeed(speed=60)
    engine.broker.slippage_ticks=0
    await engine.set_risk(max_daily_loss=100)
    engine.config["max_daily_loss_pct"]=100
    await engine.set_mode("PAPER")
    start=datetime(2025,1,2,3,45,tzinfo=timezone.utc)
    await engine.broker.submit_market({"symbol":"NIFTY_FUT_SIM","side":"BUY","quantity":20,"stop_price":50,"reason":"risk test"})
    await engine.on_tick(Tick("NIFTY_FUT_SIM",start,100,1))
    await engine.on_tick(Tick("NIFTY_FUT_SIM",start+timedelta(minutes=1),90,1))
    assert engine.mode=="OFF"
    assert await engine.db.get_state("mode")=="OFF"
    assert not await engine.db.open_positions()
    assert (await engine.db.recent_trades())[0]["reason"]=="Daily loss limit"
    await engine.stop()
