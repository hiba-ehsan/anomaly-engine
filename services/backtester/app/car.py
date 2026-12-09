from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

import numpy as np
import pandas as pd


@dataclass
class CAREventResult:
    filing_date: str
    event_date: str
    alpha: float
    beta: float
    estimation_days: int
    car: dict[str, float | None]
    ar: dict[str, float | None]
    notes: list[str]


def _to_returns(prices: pd.Series) -> pd.Series:
    returns = prices.sort_index().pct_change().dropna()
    returns.name = "return"
    return returns


def _align_returns(
    stock: pd.DataFrame,
    benchmark: pd.DataFrame,
) -> pd.DataFrame:
    s = _to_returns(stock["adjusted_close"].astype(float))
    b = _to_returns(benchmark["adjusted_close"].astype(float))
    df = pd.concat([s.rename("stock"), b.rename("benchmark")], axis=1).dropna()
    df.index = pd.to_datetime(df.index)
    return df.sort_index()


def _ols_alpha_beta(stock_returns: np.ndarray, market_returns: np.ndarray) -> tuple[float, float]:
    # r_stock = alpha + beta * r_market + error
    x = np.column_stack([np.ones(len(market_returns)), market_returns])
    coeffs, _, _, _ = np.linalg.lstsq(x, stock_returns, rcond=None)
    return float(coeffs[0]), float(coeffs[1])


def compute_car_for_event(
    aligned_returns: pd.DataFrame,
    filing_date: str,
    windows: Iterable[int] = (30, 60, 90),
    estimation_days: int = 120,
    gap_days: int = 20,
) -> CAREventResult:
    """Compute cumulative abnormal return around one filing date.

    The estimation window ends `gap_days` trading days before the filing date so
    the filing itself does not leak into "normal" returns. The event window
    starts on the filing date (or the next trading day with data).
    """
    notes: list[str] = []
    windows = tuple(int(w) for w in windows)
    if aligned_returns.empty:
        return CAREventResult(filing_date, filing_date, 0.0, 0.0, 0, {str(w): None for w in windows}, {str(w): None for w in windows}, ["No aligned price history."])

    idx = aligned_returns.index
    target = pd.Timestamp(filing_date)
    # Use first trading day on/after the filing date as the event day.
    pos_arr = np.where(idx >= target.normalize())[0]
    if len(pos_arr) == 0:
        return CAREventResult(filing_date, filing_date, 0.0, 0.0, 0, {str(w): None for w in windows}, {str(w): None for w in windows}, ["Filing date is after available price history."])
    event_pos = int(pos_arr[0])
    event_date = idx[event_pos].date().isoformat()

    est_end = event_pos - gap_days
    est_start = est_end - estimation_days
    if est_start < 0 or est_end <= est_start:
        return CAREventResult(filing_date, event_date, 0.0, 0.0, 0, {str(w): None for w in windows}, {str(w): None for w in windows}, ["Not enough price history before the filing for an estimation window."])

    est = aligned_returns.iloc[est_start:est_end]
    if len(est) < 30:
        return CAREventResult(filing_date, event_date, 0.0, 0.0, len(est), {str(w): None for w in windows}, {str(w): None for w in windows}, ["Estimation window is too small (need at least 30 trading days)."])

    alpha, beta = _ols_alpha_beta(est["stock"].to_numpy(), est["benchmark"].to_numpy())

    car: dict[str, float | None] = {}
    ar: dict[str, float | None] = {}
    for window in windows:
        end = event_pos + window + 1
        if end > len(aligned_returns):
            car[str(window)] = None
            ar[str(window)] = None
            notes.append(f"Window +{window}d goes past available prices.")
            continue
        window_df = aligned_returns.iloc[event_pos:end]
        expected = alpha + beta * window_df["benchmark"].to_numpy()
        abnormal = window_df["stock"].to_numpy() - expected
        car[str(window)] = float(np.sum(abnormal))
        ar[str(window)] = float(np.mean(abnormal))
    if not notes:
        notes.append("CAR computed with a market-model baseline (alpha+beta estimated before the filing).")

    return CAREventResult(
        filing_date=filing_date,
        event_date=event_date,
        alpha=round(alpha, 8),
        beta=round(beta, 6),
        estimation_days=len(est),
        car={k: (None if v is None else round(v, 6)) for k, v in car.items()},
        ar={k: (None if v is None else round(v, 6)) for k, v in ar.items()},
        notes=notes,
    )


def summarize_events(events: list[CAREventResult], windows: Iterable[int]) -> dict:
    summary: dict[str, dict[str, float | int | None]] = {}
    for window in (str(int(w)) for w in windows):
        values = [e.car[window] for e in events if e.car.get(window) is not None]
        if values:
            summary[window] = {
                "count": len(values),
                "mean_car": round(float(np.mean(values)), 6),
                "median_car": round(float(np.median(values)), 6),
                "positive_share": round(float(np.mean([v > 0 for v in values])), 4),
            }
        else:
            summary[window] = {"count": 0, "mean_car": None, "median_car": None, "positive_share": None}
    return summary
