# Anomaly Engine

Anomaly Engine reads SEC EDGAR filings (10-K and 10-Q) for public companies, breaks the text into sections, and flags places where the wording changed more than usual. It is a filing-change detector, not a stock-price predictor.

The dashboard shows those flags next to the filing and price context. The numbers shown in the UI come from real pipeline output or live local services; when a value is missing, the UI shows `—` instead of guessing.

## What it looks like

Screenshots from a real local run (pipeline run `20261102T012655Z`).

| Dashboard | Companies |
|---|---|
| ![Dashboard](docs/screenshots/dashboard.png) | ![Companies](docs/screenshots/companies.png) |

| Company detail (NVDA) | Change flags |
|---|---|
| ![Company detail](docs/screenshots/company-nvda.png) | ![Change flags](docs/screenshots/anomalies.png) |

![Pipeline run summary](docs/screenshots/pipeline.png)

## What it does

- Downloads SEC filings for selected tickers (AAPL, AMZN, GOOGL, MSFT, NVDA in the current snapshot).
- Runs a 12-stage PySpark pipeline over the filing text (section split, sentence/chunk build, term counts, TF-style weighting, similarity/divergence checks, change flags).
- Serves the results through a FastAPI gateway.
- Shows companies, filings, change flags, and a pipeline summary in a Next.js dashboard.
- Looks up any public company from the full SEC EDGAR company index (`company_tickers.json`), then downloads its filings on demand (rate-limited and resumable).
- Computes a market reaction after filings (CAR event study) from 10 years of price history. This measures abnormal return around filing dates; it does **not** predict future prices.

## Current status

| Area | Status | Notes |
|---|---|---|
| SEC ingestion | Working | `services/ingestion-us` downloads filings into `data/raw/filings/`. |
| PySpark pipeline | Working | 12 stages, local artifacts in `data/curated/latest/`. |
| Dashboard | Working | Companies, filing detail, anomalies, pipeline view. |
| API gateway | Working | Local-first; serves curated artifacts and proxies services. |
| Market prices/news | Working | `ingestion-market` uses yfinance/Finnhub. |
| SEC company index | Working | Full SEC ticker/CIK index is cached locally; add-company flow can search any SEC company by name or ticker. |
| CAR event study | Working | `services/backtester` computes market-model CAR around filing dates using 10 years of price history and SPY as benchmark. Price history is cached locally per ticker (`data/cache/prices/`) and reused before downloading again. |
| Evaluation summary | Working (descriptive) | The API compares mean absolute 30-day CAR for high change-score filing dates vs lower-scored dates. This is an observed comparison, not a prediction model. |
| XGBoost / price prediction | Not built | Intentionally not presented as a price predictor. See “Market reaction” below. |
| Mongo API | Present | Secondary service; not required for the main demo. |

## How to run (Windows, local)

### 1. Prerequisites

- Python 3.11+
- Node.js 20+
- Java 17+ (for PySpark)
- MongoDB running locally if you use `mongo-api` (optional for the main demo)

### 2. Environment

```powershell
Copy-Item .env.example .env
```

Fill in the values you have. The app runs without every key: missing Supabase/Redis/Finnhub values disable those optional integrations, not the local demo.

### 3. Start the stack

```powershell
powershell -ExecutionPolicy Bypass -File .\start-dev.ps1 -IncludeFrontend
```

This starts the local services, waits for gateway health, and opens the frontend.

| Port | Service |
|---|---:|
| 3000 | Frontend (Next.js) |
| 8000 | API gateway |
| 8001 | Ingestion / PySpark service |
| 8002 | Market ingestion |
| 8003 | NLP engine |
| 8004 | Backtester (CAR) |
| 8081 | Mongo API |
| 27017 | MongoDB |

Useful URLs:

- Dashboard: http://localhost:3000
- Gateway health: http://localhost:8000/health
- Gateway docs: http://localhost:8000/docs

### 4. Common checks

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
Invoke-RestMethod http://127.0.0.1:8004/health
```

If the frontend shows `—` everywhere, the gateway is not up yet or the pipeline artifacts are missing.

## Pipeline

The PySpark job reads raw filing JSON from `data/raw/filings/` and writes curated JSON/Parquet to `data/curated/latest/`.

Run it from the dashboard “Run the analysis” action, or by API:

```powershell
Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/v1/pipeline/run `
  -ContentType application/json `
  -Body '{"wait":false}'
```

The run takes several minutes. Previous results stay visible until the new run finishes.

Latest committed run (`20261102T012655Z`): 5 companies, 11 filings used, 102 sections, 7,015 sentences, 3,759 chunks, 30 change flags, 580.73 s.

## Market reaction (CAR) — what it means

The backtester answers a narrow, testable question:

> After a filing date, did the stock move abnormally compared with the market?

It does **not** predict a future price.

Method (market model event study):

1. Load ~10 years of daily prices for the stock and a benchmark (`SPY` by default) from local cache (`data/cache/prices/`) when available; otherwise download from yfinance and save the cache.
2. Compute daily returns: `r_t = (P_t - P_{t-1}) / P_{t-1}`.
3. Estimate a normal relationship in an estimation window before the filing: `r_stock = alpha + beta * r_market + e`.
4. Compute abnormal return on event days: `AR_t = r_stock,t - (alpha + beta * r_market,t)`.
5. Sum abnormal returns over a window: `CAR = Σ AR_t` for windows like +30, +60, +90 trading days.

The API also returns a plain descriptive comparison: mean absolute 30-day CAR for high change-score filing dates vs lower-scored dates. This is not a prediction model.

Example:

```powershell
$body = @{ ticker='AAPL'; filing_dates=@('2024-11-01','2025-10-31'); windows=@(30,60,90); years=10 } | ConvertTo-Json
Invoke-RestMethod -Method Post http://127.0.0.1:8004/backtest/run -ContentType application/json -Body $body
```

Or through the gateway (it fills filing dates from stored filings):

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/v1/backtest/AAPL
```

### Why not LSTM/ARIMA price prediction here

- **ARIMA** is a reasonable baseline for time series, but daily stock prices behave close to a random walk; it usually learns “tomorrow ≈ today”. Useful as a baseline, not as a product claim.
- **LSTM** can model sequences, but it is easy to leak future data, overfit, and get a number that looks precise without being reliable. It also needs careful walk-forward validation.
- **This project’s defensible claim** is filing-change detection plus measured market reaction (CAR). If a classifier is added later, it should predict direction/abnormal-return labels from filing features and be compared against a naive baseline.

## Adding more SEC companies

The system supports adding any SEC-listed company:

- Company identity comes from the full SEC ticker/CIK index (`https://www.sec.gov/files/company_tickers.json`), cached locally in `data/cache/sec_company_tickers.json`.
- The UI and API expose company search (`GET /api/v1/companies/search?q=...`) so you can find a company by name or ticker before ingesting.
- Filings are downloaded from SEC EDGAR submissions/data endpoints with a declared `User-Agent`.
- Raw files are cached under `data/raw/filings/{TICKER}/` so downloads are resumable.
- The Spark pipeline processes the local snapshot.

There is no safe "no limits" bulk-download mode. SEC access must stay rate-limited (about 10 requests/second) and polite. The scaling model is: index all companies, ingest on demand or in queued batches, store raw filings by ticker, then process with Spark.

## Repo layout

```text
services/
  api-gateway/      FastAPI gateway (:8000)
  ingestion-us/     SEC EDGAR ingest + PySpark pipeline (:8001)
  ingestion-market/ market prices/news (:8002)
  nlp-engine/       FinBERT service (:8003)
  backtester/       CAR event-study service (:8004)
  frontend/         Next.js dashboard (:3000)
  mongo-api/        Express/Mongo secondary API (:8081)
packages/           shared Python code
scripts/            helper scripts
data/               raw filings and curated pipeline output
docs/screenshots/   README images
```

## Notes

- `.env` and `scripts/run-*.cmd` are local-only and gitignored.
- Supabase is an optional mirror; local curated artifacts are the default data source.
- The local demo login is not real authentication.

## License

MIT — see `LICENSE`.