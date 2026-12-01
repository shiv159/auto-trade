import pytest
import polars as pl

from local_backtest.run_backtest import load_ohlcv


def test_naive_csv_requires_timezone(tmp_path):
    path=tmp_path/"bars.csv"
    path.write_text("timestamp,open,high,low,close,volume\n2025-01-02 09:15:00,10,11,9,10,1\n",encoding="utf-8")
    with pytest.raises(ValueError,match="Naive timestamps"):
        load_ohlcv(path)


def test_one_minute_csv_preserves_one_minute_bars(tmp_path):
    path=tmp_path/"minute.csv"
    path.write_text("timestamp,open,high,low,close,volume\n" + "".join(
        f"2025-01-02 09:{15+i:02d}:00,{100+i},{101+i},{99+i},{100+i},10\n" for i in range(6)),encoding="utf-8")
    data=load_ohlcv(path,"Asia/Kolkata")
    assert len(data)==6
    assert data.iloc[0]["Open"]==100
    assert data.iloc[0]["High"]==105
    assert data.iloc[0]["Low"]==99
    assert data.iloc[0]["Close"]==100
    assert data.iloc[0]["Volume"]==10


def test_parquet_loader_accepts_aware_timestamps(tmp_path):
    path=tmp_path/"bars.parquet"
    pl.DataFrame({"timestamp":["2025-01-02T09:15:00+05:30","2025-01-02T09:16:00+05:30"],
                  "open":[10,11],"high":[11,12],"low":[9,10],"close":[10,11],"volume":[1,2]}).write_parquet(path)
    data=load_ohlcv(path)
    assert len(data)==2
    assert str(data.index.tz)=="UTC"
