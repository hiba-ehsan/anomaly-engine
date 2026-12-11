import os
import asyncio
import json
import httpx
import logging
import time
from pathlib import Path
from typing import Optional

from .models import CompanyInfo, FilingInfo


logger = logging.getLogger(__name__)


class EdgarClientError(RuntimeError):
    """Raised when SEC data cannot be retrieved or decoded."""


class EdgarClient:
    BASE_URL = "https://data.sec.gov"
    TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
    USER_AGENT = os.getenv("EDGAR_USER_AGENT", "AnomalyEngine/1.0 (research@anomalyengine.dev)")
    MAX_ATTEMPTS = 3
    RETRY_BASE_SECONDS = 0.5
    MAX_RETRY_SECONDS = 4.0
    TICKER_CACHE_TTL_SECONDS = 24 * 60 * 60

    def __init__(self):
        self.ticker_map: dict[str, dict] = {}
        self._rate_limit_lock = asyncio.Lock()
        self._last_request_at = 0.0
        self.client = httpx.AsyncClient(
            headers={"User-Agent": self.USER_AGENT},
            timeout=30.0,
            follow_redirects=True,
        )

    async def close(self):
        await self.client.aclose()

    async def _rate_limit(self):
        async with self._rate_limit_lock:
            now = asyncio.get_running_loop().time()
            delay = max(0.2 - (now - self._last_request_at), 0.0)
            if delay:
                await asyncio.sleep(delay)
            self._last_request_at = asyncio.get_running_loop().time()

    async def _request(self, url: str) -> httpx.Response:
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            try:
                await self._rate_limit()
                response = await self.client.get(url)
            except httpx.TransportError as exc:
                if attempt == self.MAX_ATTEMPTS:
                    raise EdgarClientError(
                        f"SEC request failed after {attempt} attempts: {exc}"
                    ) from exc
                delay = min(
                    self.RETRY_BASE_SECONDS * (2 ** (attempt - 1)),
                    self.MAX_RETRY_SECONDS,
                )
                logger.warning(
                    "SEC transport error on attempt %s/%s; retrying in %.1fs: %s",
                    attempt,
                    self.MAX_ATTEMPTS,
                    delay,
                    exc,
                )
                await asyncio.sleep(delay)
                continue

            if response.status_code == 429 or response.status_code >= 500:
                if attempt == self.MAX_ATTEMPTS:
                    raise EdgarClientError(
                        f"SEC returned HTTP {response.status_code} after "
                        f"{attempt} attempts"
                    )
                delay = min(
                    self.RETRY_BASE_SECONDS * (2 ** (attempt - 1)),
                    self.MAX_RETRY_SECONDS,
                )
                retry_after = response.headers.get("Retry-After")
                if retry_after:
                    try:
                        delay = min(max(float(retry_after), 0.0), self.MAX_RETRY_SECONDS)
                    except ValueError:
                        pass
                logger.warning(
                    "SEC returned HTTP %s on attempt %s/%s; retrying in %.1fs",
                    response.status_code,
                    attempt,
                    self.MAX_ATTEMPTS,
                    delay,
                )
                await asyncio.sleep(delay)
                continue

            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise EdgarClientError(
                    f"SEC rejected the request with HTTP {response.status_code}"
                ) from exc
            return response

        raise EdgarClientError("SEC request attempts exhausted")

    async def _get(self, url: str) -> dict:
        response = await self._request(url)
        try:
            data = response.json()
        except ValueError as exc:
            raise EdgarClientError("SEC returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise EdgarClientError("SEC returned an unexpected JSON response")
        return data

    def _ticker_cache_path(self) -> Path:
        # Cache next to the data dir so it is resumable/offline-friendly.
        base = Path(os.getenv("ANOMALY_DATA_DIR", Path(__file__).resolve().parents[3] / "data"))
        return base / "cache" / "sec_company_tickers.json"

    def _load_ticker_cache(self) -> dict[str, dict] | None:
        path = self._ticker_cache_path()
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        fetched_at = payload.get("fetched_at")
        entries = payload.get("entries")
        if not isinstance(entries, dict) or not entries:
            return None
        # Use cache if fresh; stale cache is still usable offline.
        age = time.time() - float(fetched_at or 0)
        if age > self.TICKER_CACHE_TTL_SECONDS:
            # mark stale but return it; caller may refresh
            return {"__stale__": True, **entries}  # type: ignore[return-value]
        return entries

    def _save_ticker_cache(self, entries: dict[str, dict]) -> None:
        path = self._ticker_cache_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(
                json.dumps({"fetched_at": time.time(), "entries": entries}, ensure_ascii=False),
                encoding="utf-8",
            )
            tmp.replace(path)
        except Exception as exc:
            logger.warning("Could not cache SEC ticker index: %s", exc)

    async def load_ticker_map(self, *, force_refresh: bool = False):
        if self.ticker_map and not force_refresh:
            return

        if not force_refresh:
            cached = self._load_ticker_cache()
            if cached:
                stale = bool(cached.pop("__stale__", False))
                if cached:
                    self.ticker_map = cached
                    if not stale:
                        return
                    # stale: try to refresh, but keep stale data if refresh fails
                    try:
                        await self._refresh_ticker_map()
                    except Exception as exc:
                        logger.warning("Using stale SEC ticker cache (refresh failed): %s", exc)
                    return

        await self._refresh_ticker_map()

    async def _refresh_ticker_map(self) -> None:
        data = await self._get(self.TICKERS_URL)
        if not data:
            raise EdgarClientError("SEC returned an empty company ticker list")
        entries: dict[str, dict] = {}
        for entry in data.values():
            if not isinstance(entry, dict):
                raise EdgarClientError("SEC returned malformed company ticker data")
            ticker = str(entry.get("ticker", "")).upper().strip()
            cik = entry.get("cik_str")
            name = entry.get("title")
            if not ticker or cik is None or not name:
                continue  # skip malformed rows, don't fail whole index
            entries[ticker] = {
                "cik": str(cik).zfill(10),
                "name": str(name).strip(),
                "ticker": ticker,
            }
        if not entries:
            raise EdgarClientError("SEC returned an empty company ticker list")
        self.ticker_map = entries
        self._save_ticker_cache(entries)

    async def resolve_company(self, ticker: str) -> Optional[CompanyInfo]:
        await self.load_ticker_map()
        info = self.ticker_map.get(ticker.upper())
        if not info:
            return None
        return CompanyInfo(
            ticker=ticker.upper(),
            cik=info["cik"],
            name=info["name"],
            jurisdiction="US",
        )

    async def search_companies(self, query: str, limit: int = 10) -> list[dict]:
        """Search the full SEC company ticker index by ticker or name."""
        await self.load_ticker_map()
        q = (query or "").strip().upper()
        if not q:
            return []

        scored: list[tuple[int, dict]] = []
        for item in self.ticker_map.values():
            ticker = str(item.get("ticker", "")).upper()
            name = str(item.get("name", ""))
            name_upper = name.upper()
            score = 0
            if ticker == q:
                score = 100
            elif ticker.startswith(q):
                score = 80
            elif q in ticker:
                score = 60
            elif name_upper.startswith(q):
                score = 50
            elif q in name_upper:
                score = 30
            if score:
                scored.append((score, {"ticker": ticker, "cik": item.get("cik"), "name": name, "jurisdiction": "US"}))

        scored.sort(key=lambda row: (-row[0], len(row[1]["ticker"]), row[1]["ticker"]))
        return [row[1] for row in scored[: max(1, min(limit, 25))]]

    async def get_filings(
        self, cik: str, filing_types: list[str], max_filings: int = 10
    ) -> list[FilingInfo]:
        url = f"{self.BASE_URL}/submissions/CIK{cik}.json"
        data = await self._get(url)

        filings = []
        filing_data = data.get("filings")
        if not isinstance(filing_data, dict):
            raise EdgarClientError("SEC returned malformed filing metadata")
        recent = filing_data.get("recent")
        if not isinstance(recent, dict):
            raise EdgarClientError("SEC returned malformed filing metadata")
        forms = recent.get("form", [])
        dates = recent.get("filingDate", [])
        accessions = recent.get("accessionNumber", [])
        primary_docs = recent.get("primaryDocument", [])
        periods = recent.get("periodOfReport", [])
        if not all(
            isinstance(values, list)
            for values in (forms, dates, accessions, primary_docs, periods)
        ):
            raise EdgarClientError("SEC returned malformed filing metadata")

        for i, form in enumerate(forms[:200]):
            if form in filing_types and len(filings) < max_filings:
                if i >= min(len(dates), len(accessions), len(primary_docs)):
                    raise EdgarClientError("SEC returned incomplete filing metadata")
                accn = accessions[i]
                accn_dash = accn.replace("-", "")
                filings.append(FilingInfo(
                    ticker=data.get("tickers", [""])[0] if data.get("tickers") else "",
                    filing_type=form,
                    filing_date=dates[i],
                    accession_number=accn,
                    period_of_report=periods[i] if i < len(periods) else None,
                    source_url=f"https://www.sec.gov/Archives/edgar/data/{cik.lstrip('0')}/{accn_dash}/{primary_docs[i]}",
                ))

        return filings

    async def fetch_filing_html(self, url: str) -> str:
        response = await self._request(url)
        return response.text
