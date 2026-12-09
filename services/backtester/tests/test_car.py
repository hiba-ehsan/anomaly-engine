import pandas as pd
import numpy as np

from app.car import compute_car_for_event, summarize_events


def _make_returns(days=400, stock_drift=0.0, shock_day=None, shock=0.0):
    dates = pd.bdate_range("2024-01-01", periods=days)
    rng = np.random.default_rng(42)
    market = rng.normal(0, 0.01, size=days)
    stock = 0.5 * market + stock_drift + rng.normal(0, 0.001, size=days)
    if shock_day is not None:
        stock[shock_day] = stock[shock_day] + shock
    return pd.DataFrame({"stock": stock, "benchmark": market}, index=dates)


def test_car_detects_positive_shock():
    df = _make_returns(days=260)
    # event at position 200 => enough estimation history
    event_date = df.index[200].date().isoformat()
    # inject a +5% abnormal shock on event day
    df.iloc[200, df.columns.get_loc("stock")] += 0.05
    res = compute_car_for_event(df, event_date, windows=(0, 5), estimation_days=120, gap_days=20)
    assert res.car["0"] is not None
    assert res.car["0"] > 0.04  # ~5% shock dominates noise
    assert res.car["5"] is not None
    assert res.car["5"] > 0.03


def test_car_returns_none_when_window_exceeds_history():
    df = _make_returns(days=260)
    event_date = df.index[240].date().isoformat()
    res = compute_car_for_event(df, event_date, windows=(30,), estimation_days=120, gap_days=20)
    assert res.car["30"] is None


def test_car_returns_none_when_not_enough_estimation():
    df = _make_returns(days=60)
    event_date = df.index[30].date().isoformat()
    res = compute_car_for_event(df, event_date, windows=(5,), estimation_days=120, gap_days=20)
    assert res.car["5"] is None
    assert any("Not enough" in n for n in res.notes)


def test_summary_aggregates():
    df = _make_returns(days=300)
    events = []
    for pos in [180, 220]:
        d = df.index[pos].date().isoformat()
        df2 = df.copy()
        df2.iloc[pos, df2.columns.get_loc("stock")] += 0.02
        events.append(compute_car_for_event(df2, d, windows=(5,), estimation_days=120, gap_days=20))
    s = summarize_events(events, (5,))
    assert s["5"]["count"] == 2
    assert s["5"]["mean_car"] > 0
