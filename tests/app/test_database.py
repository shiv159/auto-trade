import pytest

from app.database import Database
from strategies import Candle
from datetime import datetime, timezone


@pytest.mark.asyncio
async def test_database_initializes_and_restores_state(tmp_path):
    db=Database(tmp_path/"state.sqlite3")
    await db.initialize()
    await db.set_state("mode","PAPER")
    snapshot=await db.load_runtime_snapshot()
    assert snapshot.mode=="PAPER"
    assert snapshot.wallet==1000000


@pytest.mark.asyncio
async def test_candles_are_idempotent(tmp_path):
    db=Database(tmp_path/"state.sqlite3")
    await db.initialize()
    candle=Candle("TEST","5m",datetime(2025,1,1,tzinfo=timezone.utc),10,11,9,10,1)
    assert await db.record_candle(candle)
    assert not await db.record_candle(candle)
