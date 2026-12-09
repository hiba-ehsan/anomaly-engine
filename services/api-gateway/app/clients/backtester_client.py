import os
from typing import Optional, Dict, Any
from .base_client import BaseServiceClient


class BacktesterClient(BaseServiceClient):
    """Client for backtester service (CAR + XGBoost)."""

    def __init__(self):
        base_url = os.getenv("BACKTESTER_URL", "http://backtester:8004")
        super().__init__(base_url)

    async def run_backtest(
        self,
        ticker: str,
        filing_dates: Optional[list[str]] = None,
        benchmark: str = "SPY",
        windows: Optional[list[int]] = None,
        years: int = 10,
    ) -> Dict[str, Any]:
        """Run a CAR event study for a company."""
        payload: Dict[str, Any] = {
            "ticker": ticker,
            "filing_dates": filing_dates or [],
            "benchmark": benchmark,
            "years": years,
        }
        if windows:
            payload["windows"] = windows
        return await self.post("/backtest/run", json=payload)

    async def get_results(self, ticker: str) -> Dict[str, Any]:
        return await self.get(f"/backtest/{ticker}/results")

    async def get_performance(self) -> Dict[str, Any]:
        return await self.get("/backtest/performance")

    async def health_check(self) -> bool:
        try:
            result = await self.get("/health")
            return result.get("status") == "healthy"
        except Exception:
            return False