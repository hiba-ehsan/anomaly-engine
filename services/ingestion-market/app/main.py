import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

from .finnhub_client import FinnhubClient
from .models import IngestStatus, NewsIngestRequest, PriceIngestRequest
from .storage import Storage
from .yfinance_client import YFinanceClient


yfinance_client = YFinanceClient()
finnhub_client = FinnhubClient()
storage = Storage()
jobs: dict[str, IngestStatus] = {}


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    await finnhub_client.close()


app = FastAPI(title="Ingestion Market (YFinance + Finnhub)", version="0.2.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
async def health():
    return {
        "status": "healthy",
        "service": "ingestion-market",
        "storage": "supabase" if storage.enabled else "local-files",
    }


@app.post("/ingest/prices")
async def ingest_prices(req: PriceIngestRequest):
    job_id = str(uuid.uuid4())
    status = IngestStatus(job_id=job_id, status="pending", ticker=req.ticker.upper())
    jobs[job_id] = status

    try:
        import asyncio

        info = await asyncio.to_thread(yfinance_client.get_info, req.ticker)
        company_id = await storage.upsert_company(req.ticker, info.get("name", req.ticker), info.get("sector", "Unknown"))

        prices = await asyncio.to_thread(
            yfinance_client.get_price_history, req.ticker, req.start_date, req.end_date
        )
        status.records_created = await storage.upsert_price_batch(company_id, req.ticker, prices)
        status.status = "completed"
    except Exception as e:
        status.status = "failed"
        status.error = str(e)

    return {"job_id": job_id, "status": status.model_dump()}


@app.get("/prices/{ticker}")
async def get_prices(ticker: str, limit: int = Query(500, ge=1, le=5000)):
    prices = storage.get_price_history(ticker, limit=limit)
    return {"ticker": ticker.upper(), "prices": prices, "total": len(prices)}


@app.post("/ingest/news")
async def ingest_news(req: NewsIngestRequest):
    news = await finnhub_client.get_company_news(req.ticker, req.days_back)
    return {"ticker": req.ticker.upper(), "news_count": len(news), "news": news}


@app.get("/ingest/status/{job_id}")
async def ingest_status(job_id: str):
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    return jobs[job_id].model_dump()


@app.get("/quote/{ticker}")
async def get_quote(ticker: str):
    quote = await finnhub_client.get_quote(ticker)
    if not quote:
        # fallback: try to return last stored close
        prices = storage.get_price_history(ticker, limit=1)
        if prices:
            p = prices[0]
            return {
                "ticker": ticker.upper(),
                "current_price": p.get("close"),
                "previous_close": p.get("close"),
                "source": "local-history",
            }
        raise HTTPException(status_code=404, detail="Quote not found (set FINNHUB_API_KEY for live quotes)")
    return {"ticker": ticker.upper(), **quote}
