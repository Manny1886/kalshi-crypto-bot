"""FastAPI health and metrics server (/healthz, /stats, /markets, /positions, /trades)."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from fastapi import FastAPI

from kalshi_bot.engine import BotEngine


def create_app(engine: BotEngine) -> FastAPI:
    app = FastAPI(title="Kalshi Crypto Bot", version="0.1.0")

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return engine.health_snapshot()

    @app.get("/stats")
    async def stats() -> dict[str, Any]:
        return engine.stats_snapshot()

    @app.get("/markets")
    async def markets() -> dict[str, Any]:
        items = []
        for ticker, m in engine.discovery.markets.items():
            fv = engine.fair_values.get(ticker)
            items.append(
                {
                    "ticker": m.ticker,
                    "series": m.series_ticker,
                    "coin": m.coin,
                    "type": m.contract_type.value,
                    "floor_strike": m.floor_strike,
                    "cap_strike": m.cap_strike,
                    "seconds_to_close": round(m.seconds_to_close(), 1),
                    "yes_ask": fv.yes_ask if fv else m.yes_ask,
                    "no_ask": fv.no_ask if fv else m.no_ask,
                    "p_yes": fv.p_yes if fv else None,
                    "yes_edge": fv.yes_edge if fv else None,
                    "no_edge": fv.no_edge if fv else None,
                }
            )
        return {"count": len(items), "markets": items}

    @app.get("/positions")
    async def positions() -> dict[str, Any]:
        pos_map = (
            engine.orders.live_positions
            if engine.settings.is_live_mode
            else engine.paper.positions
        )
        return {
            "count": len(pos_map),
            "positions": [asdict(p) for p in pos_map.values()],
        }

    @app.get("/trades")
    async def trades(limit: int = 50) -> dict[str, Any]:
        orders = await engine.store.recent_orders(limit=limit)
        fills = await engine.store.recent_fills(limit=limit)
        return {"orders": orders, "fills": fills}

    @app.post("/kill-switch")
    async def kill_switch(reason: str = "manual_api_trigger") -> dict[str, Any]:
        engine.risk.trigger_kill_switch(reason)
        return {"kill_switch_active": True, "reason": reason}

    return app
