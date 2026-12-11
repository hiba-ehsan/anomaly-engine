from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pandas as pd
import yfinance as yf
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .car import compute_car_for_event, summarize_events

app = FastAPI(title="Backtester (CAR event study)", version="0.2.0")


class BacktestRequest(BaseModel):
    ticker: str = Field(..., min_length=1)
    filing_dates: list[str] = Field(default_factory=list)
    benchmark: str = "SPY"
    windows: list[int] = Field(default_factory=lambda: [30, 60, 90])
    estimation_days: int = Field(default=120, ge=30, le=500)
    gap_days: int = Field(default=20, ge=0, le=60)
    years: int = Field(default=10, ge=2, le=20)
    refresh_prices: bool = False


@app.get("/health")
async def health():
    return {"status": "healthy", "service": "backtester"}


def _data_dir() -> Path:
    # local: services/backtester/app/main.py -> parents[3] is repo root
    # container: /app/app/main.py -> parents[1] is /app
    here = Path(__file__).resolve()
    parents = here.parents
    default = parents[3] / "data" if len(parents) > 3 else parents[1] / "data"
    return Path(os.getenv("ANOMALY_DATA_DIR", default))


def _price_cache_path(ticker: str) -> Path:
    safe = "".join(ch for ch in ticker.upper() if ch.isalnum() or ch in ".-") or "UNKNOWN"
    return _data_dir() / "cache" / "prices" / f"{safe}.json"


def _load_cached_prices(ticker: str) -> pd.DataFrame:
    path = _price_cache_path(ticker)
    if not path.exists():
        return pd.DataFrame()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return pd.DataFrame()
    rows = payload.get("prices") if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    if "date" not in df.columns:
        return pd.DataFrame()
    close_col = "adjusted_close" if "adjusted_close" in df.columns else "close"
    if close_col not in df.columns:
        return pd.DataFrame()
    out = pd.DataFrame(
        {
            "date": pd.to_datetime(df["date"], errors="coerce").dt.date.astype(str),
            "adjusted_close": pd.to_numeric(df[close_col], errors="coerce"),
        }
    )
    out = out.dropna().drop_duplicates("date")
    out = out[out["date"] != "NaT"].set_index("date").sort_index()
    return out


def _save_cached_prices(ticker: str, prices: pd.DataFrame, source: str) -> None:
    path = _price_cache_path(ticker)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [
            {"date": idx, "adjusted_close": float(val), "close": float(val)}
            for idx, val in prices["adjusted_close"].items()
        ]
        payload = {
            "ticker": ticker.upper(),
            "source": source,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "count": len(rows),
            "prices": rows,
        }
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        # Cache failure must not break the computation.
        return


def _download_prices(ticker: str, years: int) -> pd.DataFrame:
    end = datetime.utcnow().date()
    start = end - timedelta(days=365 * years + 60)
    df = yf.download(
        ticker,
        start=start.isoformat(),
        end=(end + timedelta(days=1)).isoformat(),
        auto_adjust=False,
        progress=False,
        group_by="column",
    )
    if df is None or df.empty:
        return pd.DataFrame()
    # yfinance may return MultiIndex columns for a single ticker on some versions.
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = [c[0] for c in df.columns]
    df = df.reset_index()
    date_col = "Date" if "Date" in df.columns else "index"
    out = pd.DataFrame(
        {
            "date": pd.to_datetime(df[date_col], errors="coerce").dt.date.astype(str),
            "adjusted_close": pd.to_numeric(df.get("Adj Close", df.get("Close")), errors="coerce"),
        }
    )
    return out.dropna().drop_duplicates("date").set_index("date").sort_index()


def _get_prices(ticker: str, years: int, refresh: bool) -> tuple[pd.DataFrame, str]:
    """Local cache first, then yfinance. Saves downloaded prices locally."""
    min_days = 252 * min(years, 2)  # require at least ~2y for meaningful windows
    if not refresh:
        cached = _load_cached_prices(ticker)
        if not cached.empty and len(cached) >= min_days:
            return cached, "local-cache"

    downloaded = _download_prices(ticker, years)
    if not downloaded.empty:
        _save_cached_prices(ticker, downloaded, source="yfinance")
        return downloaded, "yfinance"

    # Offline fallback: use stale/short cache if that's all we have.
    cached = _load_cached_prices(ticker)
    if not cached.empty:
        return cached, "local-cache-stale"
    return pd.DataFrame(), "unavailable"


def _empty_result(ticker: str, benchmark: str, windows: list[int], status: str, message: str) -> dict:
    return {
        "ticker": ticker,
        "benchmark": benchmark,
        "status": status,
        "message": message,
        "results": [],
        "summary": summarize_events([], windows),
        "method": {
            "name": "market-model CAR (event study)",
            "formula": "AR_t = R_stock,t - (alpha + beta * R_market,t); CAR = sum(AR_t) over event window",
            "benchmark": benchmark,
            "note": "This measures abnormal return around filing dates. It does not predict future prices.",
        },
    }


@app.post("/backtest/run")
async def run_backtest(req: BacktestRequest):
    try:
        ticker = req.ticker.upper().strip()
        benchmark = req.benchmark.upper().strip() or "SPY"
        windows = [int(w) for w in req.windows] or [30, 60, 90]

        stock, stock_source = _get_prices(ticker, req.years, req.refresh_prices)
        bench, bench_source = _get_prices(benchmark, req.years, req.refresh_prices)
        if stock.empty:
            return _empty_result(ticker, benchmark, windows, "no_price_data", f"No price history found for {ticker}.")
        if bench.empty:
            return _empty_result(ticker, benchmark, windows, "no_benchmark_data", f"No benchmark price history found for {benchmark}.")

        stock_returns = stock["adjusted_close"].astype(float).pct_change().dropna().rename("stock")
        bench_returns = bench["adjusted_close"].astype(float).pct_change().dropna().rename("benchmark")
        aligned = pd.concat([stock_returns, bench_returns], axis=1).dropna()
        aligned.index = pd.to_datetime(aligned.index)

        filing_dates = sorted({d for d in req.filing_dates if d})
        events = [compute_car_for_event(aligned, d, windows, req.estimation_days, req.gap_days) for d in filing_dates]
        results = [
            {
                "filing_date": ev.filing_date,
                "event_date": ev.event_date,
                "alpha": ev.alpha,
                "beta": ev.beta,
                "estimation_days": ev.estimation_days,
                "car": ev.car,
                "ar_mean": ev.ar,
                "notes": ev.notes,
            }
            for ev in events
        ]

        status = "ok" if filing_dates else "no_filing_dates"
        message = None
        if not filing_dates:
            message = "No filing dates were provided, so no filing event was measured. Pass filing_dates to compute CAR around filings."

        return {
            "ticker": ticker,
            "benchmark": benchmark,
            "status": status,
            "message": message,
            "price_history": {
                "start": str(stock.index.min()),
                "end": str(stock.index.max()),
                "trading_days": int(len(stock)),
                "source": stock_source,
                "benchmark_source": bench_source,
            },
            "results": results,
            "summary": summarize_events(events, windows),
            "method": {
                "name": "market-model CAR (event study)",
                "formula": "AR_t = R_stock,t - (alpha + beta * R_market,t); CAR = sum(AR_t) over event window",
                "estimation_window_trading_days": req.estimation_days,
                "gap_trading_days": req.gap_days,
                "benchmark": benchmark,
                "note": "This measures abnormal return around filing dates. It does not predict future prices.",
            },
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Backtest failed: {exc}") from exc


@app.post("/backtest/run/{ticker}")
async def run_backtest_ticker(ticker: str):
    # Backward-compatible route; no filing dates means no event CAR is computed.
    return await run_backtest(BacktestRequest(ticker=ticker, filing_dates=[]))


@app.get("/backtest/{ticker}/results")
async def get_results(ticker: str):
    return {
        "ticker": ticker.upper(),
        "results": [],
        "note": "Run POST /backtest/run with filing_dates to compute CAR.",
    }


@app.get("/backtest/performance")
async def get_performance():
    return {"status": "ok", "note": "CAR is computed on demand from price history. No stored model performance yet."}
