"""Local-first storage for market prices.

Prices are saved as JSON under ANOMALY_DATA_DIR/market/prices/<TICKER>.json so
the project works without Supabase. When Supabase is configured, prices are
also mirrored there (best-effort).
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


def data_dir() -> Path:
    # service file: /app/app/storage.py (image) or .../services/ingestion-market/app/storage.py (local)
    here = Path(__file__).resolve()
    parents = here.parents
    repo_root = parents[3] if len(parents) > 3 else parents[1]
    return Path(os.getenv("ANOMALY_DATA_DIR", repo_root / "data"))


def _atomic_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class Storage:
    def __init__(self):
        url = os.getenv("SUPABASE_URL")
        key = os.getenv("SUPABASE_SERVICE_KEY") or os.getenv("SUPABASE_KEY")
        self.client = None
        self.error: Optional[str] = None
        if url and key:
            try:
                from supabase import create_client

                self.client = create_client(url, key)
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"

    @property
    def enabled(self) -> bool:
        return self.client is not None

    def _price_path(self, ticker: str) -> Path:
        return data_dir() / "market" / "prices" / f"{ticker.upper()}.json"

    def _company_path(self) -> Path:
        return data_dir() / "market" / "companies.json"

    def _load_json(self, path: Path, default):
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default

    async def upsert_company(self, ticker: str, name: str, sector: str) -> str:
        ticker = ticker.upper()
        company_id = f"local-{ticker.lower()}"
        record = {
            "id": company_id,
            "ticker": ticker,
            "name": name,
            "sector": sector,
            "jurisdiction": "US",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        # local
        path = self._company_path()
        companies = self._load_json(path, [])
        if not isinstance(companies, list):
            companies = []
        companies = [c for c in companies if str(c.get("ticker", "")).upper() != ticker]
        companies.append(record)
        _atomic_write_json(path, companies)

        # optional supabase mirror
        if self.client:
            try:
                result = (
                    self.client.table("companies")
                    .upsert(
                        {
                            "ticker": ticker,
                            "name": name,
                            "jurisdiction": "US",
                            "sector": sector,
                        },
                        on_conflict="ticker",
                    )
                    .execute()
                )
                if result.data:
                    company_id = result.data[0]["id"]
                    record["id"] = company_id
                    companies = [c for c in self._load_json(path, []) if str(c.get("ticker", "")).upper() != ticker]
                    companies.append(record)
                    _atomic_write_json(path, companies)
            except Exception:
                pass
        return company_id

    async def upsert_price_batch(self, company_id: str, ticker: str, prices: list[dict]) -> int:
        ticker = ticker.upper()
        rows = []
        for p in prices:
            rows.append(
                {
                    "company_id": company_id,
                    "ticker": ticker,
                    "date": p["date"],
                    "open": p.get("open"),
                    "high": p.get("high"),
                    "low": p.get("low"),
                    "close": p.get("close"),
                    "volume": p.get("volume"),
                    "adjusted_close": p.get("adjusted_close"),
                    "source": "yfinance",
                }
            )
        # merge by date locally
        path = self._price_path(ticker)
        existing = self._load_json(path, [])
        if not isinstance(existing, list):
            existing = []
        by_date = {str(r.get("date")): r for r in existing if isinstance(r, dict)}
        for row in rows:
            by_date[str(row["date"])] = row
        merged = sorted(by_date.values(), key=lambda r: str(r.get("date")))
        _atomic_write_json(path, merged)

        # optional supabase mirror
        if self.client and rows:
            try:
                sb_rows = [{k: v for k, v in r.items() if k != "ticker"} for r in rows]
                self.client.table("price_history").upsert(sb_rows, on_conflict="company_id,date").execute()
            except Exception:
                pass
        return len(rows)

    def get_price_history(self, ticker: str, limit: int = 500) -> list[dict]:
        rows = self._load_json(self._price_path(ticker), [])
        if not isinstance(rows, list):
            return []
        rows = [r for r in rows if isinstance(r, dict)]
        rows.sort(key=lambda r: str(r.get("date")), reverse=True)
        return rows[:limit]

    async def get_company_by_ticker(self, ticker: str) -> Optional[dict]:
        ticker = ticker.upper()
        companies = self._load_json(self._company_path(), [])
        if isinstance(companies, list):
            for c in companies:
                if isinstance(c, dict) and str(c.get("ticker", "")).upper() == ticker:
                    return c
        if self.client:
            try:
                result = self.client.table("companies").select("*").eq("ticker", ticker).execute()
                return result.data[0] if result.data else None
            except Exception:
                return None
        return None
