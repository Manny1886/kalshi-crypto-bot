# Kalshi Crypto Trading Bot

Low-latency, async Python 3.13 trading bot for Kalshi's crypto prediction markets (15-minute BTC/ETH/SOL/XRP/DOGE/BNB/NEAR/ZEC up/down markets, plus hourly, daily, and range series).

**PAPER mode is the default.** Live order placement is strictly gated behind both `LIVE_TRADING=true` and valid Kalshi API credentials. Both starter strategies (`high_prob_favorites` and `spot_lag`) are **disabled by default** until backtests approve them.

## Architecture

- `kalshi_bot.auth` — Kalshi REST & WebSocket request signing (auto-detects **RSA-PSS SHA-256** and **Ed25519** PEM keys; strips query params per spec).
- `kalshi_bot.client` — Async REST v2 client (Production `api.elections.kalshi.com` / `external-api.kalshi.com` and Demo `demo-api.kalshi.co`) with 429 exponential backoff, plus authenticated WebSocket client (`orderbook_snapshot`, `orderbook_delta`, `ticker`, `fill`).
- `kalshi_bot.discovery` — Auto-discovers all open `category=Crypto` series and markets, parses strikes/close times/fee multipliers, and refreshes continuously.
- `kalshi_bot.spot_feeds` — Real-time public WebSocket spot feeds (Coinbase Exchange primary + Binance.US secondary/BNB) with rolling 1-minute realized volatility and stale-tick detection.
- `kalshi_bot.fair_value` — Normal-distribution probability model adjusted for Kalshi's 60-second CF Benchmarks RTI settlement averaging window (`tau = max(minutes_left - 0.5, 0.25)`), computing net edge after exact Kalshi fees and spread.
- `kalshi_bot.fees` — Exact Kalshi quadratic fee schedule (`ceil_0.0001(0.07 * multiplier * C * P * (1 - P))` taker; `0.0175` maker when applicable) and tapered deci-cent price grid rounding.
- `kalshi_bot.strategies` — Pluggable `Strategy` ABC plus two starter strategies (disabled by default):
  - `HighProbabilityFavoritesStrategy` (`STRATEGY_FAVORITES_ENABLED=false`)
  - `SpotLagStrategy` (`STRATEGY_LAG_ENABLED=false`)
- `kalshi_bot.risk` — Pre-trade risk manager: `$210` starting capital, max `$/market`, max open exposure, daily loss limit + kill switch, max orders/minute, final-N-seconds blackout, and stale spot/book guards.
- `kalshi_bot.paper` — Live-orderbook paper broker that walks real ask depth (no phantom fills), charges exact Kalshi fees, locks collateral, and settles P&L/win rate on market close.
- `kalshi_bot.orders` — Unified order engine with deterministic idempotent `client_order_id`, cancel/replace (`amend`), fill ingestion, position reconciliation, and signal-to-order latency tracking (ms).
- `kalshi_bot.storage` — Async SQLite trade log (`signals`, `orders`, `fills`, `settlements`).
- `kalshi_bot.api` — FastAPI server exposing `/healthz`, `/stats`, `/markets`, `/positions`, `/trades`, and `POST /kill-switch`.

## Setup

```bash
cd /workspace/kalshi-bot
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

## Running in Paper Mode (No API Key Required)

Public Kalshi market data and Coinbase/Binance.US spot WebSockets work without authentication:

```bash
# Run continuously with FastAPI metrics on http://localhost:8080/healthz and /stats
.venv/bin/python -m kalshi_bot.main

# Run a bounded 60-second paper smoke test
.venv/bin/python -m kalshi_bot.main --smoke-seconds 60
```

To test a starter strategy in **paper mode only**:

```bash
STRATEGY_FAVORITES_ENABLED=true .venv/bin/python -m kalshi_bot.main --smoke-seconds 120
```

## Running Against Kalshi Demo or Live (When Ready)

1. Create a Kalshi account (or Demo account at `demo.kalshi.co`) and generate an API key pair under **Profile Settings -> API Keys**.
2. Save the private key PEM file securely (e.g. `chmod 600 ~/.kalshi/private_key.pem`).
3. Set in `.env`:
   - `KALSHI_ENV=demo` (or `prod`)
   - `KALSHI_API_KEY_ID=<your-key-id>`
   - `KALSHI_PRIVATE_KEY_PATH=/path/to/private_key.pem`
   - `LIVE_TRADING=true` (only after backtests and paper trading pass!)

## Tests

```bash
.venv/bin/pytest -v
```
