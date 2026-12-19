"""Async Kalshi REST v2 and WebSocket client.

Supports:
  - Public REST market data without authentication (series, markets, orderbook, trades)
  - Authenticated REST endpoints via KalshiSigner (RSA-PSS or Ed25519)
  - Production and Demo environments
  - Automatic 429 / transient error exponential backoff
  - Authenticated WebSocket feed for orderbook_snapshot, orderbook_delta, ticker, and fill
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlparse

import httpx
import websockets

from kalshi_bot.auth import KalshiSigner
from kalshi_bot.models import Action, OrderBook, PriceLevel, Side

logger = logging.getLogger(__name__)


def parse_orderbook_payload(ticker: str, payload: dict[str, Any], ts: float | None = None) -> OrderBook:
    """Parse Kalshi REST /orderbook or WS orderbook_snapshot into an OrderBook."""
    book_data = payload.get("orderbook_fp") or payload.get("orderbook") or payload

    def _parse_levels(raw: list[Any] | None, *, cents: bool = False) -> list[PriceLevel]:
        if not raw:
            return []
        levels: list[PriceLevel] = []
        for item in raw:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            price = float(item[0]) / 100.0 if cents else float(item[0])
            size = float(item[1])
            if 0.0 < price < 1.0 and size > 0.0:
                levels.append(PriceLevel(price=round(price, 4), size=size))
        levels.sort(key=lambda lv: lv.price, reverse=True)
        return levels

    yes_raw = book_data.get("yes_dollars") or book_data.get("yes_dollars_fp")
    no_raw = book_data.get("no_dollars") or book_data.get("no_dollars_fp")
    if yes_raw is not None or no_raw is not None:
        yes_bids = _parse_levels(yes_raw, cents=False)
        no_bids = _parse_levels(no_raw, cents=False)
    else:
        yes_bids = _parse_levels(book_data.get("yes"), cents=True)
        no_bids = _parse_levels(book_data.get("no"), cents=True)

    return OrderBook(
        ticker=ticker,
        yes_bids=yes_bids,
        no_bids=no_bids,
        updated_at=ts if ts is not None else time.time(),
    )


def apply_orderbook_delta(book: OrderBook, msg: dict[str, Any], ts: float | None = None) -> OrderBook:
    """Apply a Kalshi WebSocket orderbook_delta message in place and return the OrderBook."""
    side_str = msg.get("side", "").lower()
    if "price_dollars" in msg:
        price = round(float(msg["price_dollars"]), 4)
    elif "price" in msg:
        price = round(float(msg["price"]) / 100.0, 4)
    else:
        return book

    delta = float(msg.get("delta_fp", msg.get("delta", 0.0)))
    levels = book.yes_bids if side_str == "yes" else book.no_bids

    found = False
    for idx, lvl in enumerate(levels):
        if abs(lvl.price - price) < 1e-6:
            new_size = round(lvl.size + delta, 4)
            if new_size <= 1e-6:
                levels.pop(idx)
            else:
                lvl.size = new_size
            found = True
            break

    if not found and delta > 0.0 and 0.0 < price < 1.0:
        levels.append(PriceLevel(price=price, size=round(delta, 4)))
        levels.sort(key=lambda lv: lv.price, reverse=True)

    book.updated_at = ts if ts is not None else time.time()
    return book


class KalshiRestClient:
    """Async HTTP client for Kalshi Trade API v2."""

    def __init__(
        self,
        base_url: str = "https://api.elections.kalshi.com/trade-api/v2",
        signer: KalshiSigner | None = None,
        timeout: float = 15.0,
        max_retries: int = 4,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._path_prefix = urlparse(self.base_url).path.rstrip("/")
        self.signer = signer
        self.max_retries = max_retries
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout),
            headers={"Accept": "application/json"},
            limits=httpx.Limits(max_connections=40, max_keepalive_connections=20),
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "KalshiRestClient":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    def _auth_headers(self, method: str, endpoint: str) -> dict[str, str]:
        if self.signer is None:
            return {}
        full_path = f"{self._path_prefix}/{endpoint.lstrip('/')}"
        return self.signer.headers_for(method, full_path)

    async def request(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        auth: bool = False,
    ) -> dict[str, Any]:
        if auth and self.signer is None:
            raise RuntimeError(
                f"Endpoint {method} {endpoint} requires Kalshi API credentials "
                "(KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY_PATH)."
            )

        url_path = f"/{endpoint.lstrip('/')}"
        backoff = 0.25
        for attempt in range(self.max_retries + 1):
            headers = self._auth_headers(method, endpoint) if (auth or self.signer) else {}
            if json_body is not None:
                headers["Content-Type"] = "application/json"
            try:
                resp = await self._client.request(
                    method, url_path, params=params, json=json_body, headers=headers
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= self.max_retries:
                    raise
                logger.warning("Kalshi REST transport error (%s), retrying in %.2fs", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 4.0)
                continue

            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt >= self.max_retries:
                    resp.raise_for_status()
                reset_hdr = resp.headers.get("X-RateLimit-Reset")
                wait = min(float(reset_hdr), 3.0) if reset_hdr else backoff
                logger.warning(
                    "Kalshi REST %s on %s, backing off %.2fs", resp.status_code, endpoint, wait
                )
                await asyncio.sleep(wait)
                backoff = min(backoff * 2.0, 4.0)
                continue

            resp.raise_for_status()
            if not resp.content:
                return {}
            return resp.json()

        raise RuntimeError(f"Exhausted retries for {method} {endpoint}")

    # --- Public market data ---

    async def get_series(self, *, category: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if category:
            params["category"] = category
        data = await self.request("GET", "/series", params=params)
        return data.get("series", [])

    async def get_markets(
        self,
        *,
        series_ticker: str | None = None,
        status: str | None = "open",
        limit: int = 200,
        cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str]:
        params: dict[str, Any] = {"limit": limit}
        if series_ticker:
            params["series_ticker"] = series_ticker
        if status:
            params["status"] = status
        if cursor:
            params["cursor"] = cursor
        data = await self.request("GET", "/markets", params=params)
        return data.get("markets", []), data.get("cursor", "")

    async def get_market(self, ticker: str) -> dict[str, Any]:
        data = await self.request("GET", f"/markets/{ticker}")
        return data.get("market", data)

    async def get_orderbook(self, ticker: str, *, depth: int | None = None) -> OrderBook:
        params = {"depth": depth} if depth is not None else None
        data = await self.request("GET", f"/markets/{ticker}/orderbook", params=params)
        return parse_orderbook_payload(ticker, data)

    # --- Authenticated portfolio & order endpoints ---

    async def get_balance(self) -> dict[str, Any]:
        return await self.request("GET", "/portfolio/balance", auth=True)

    async def get_positions(self, *, ticker: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if ticker:
            params["ticker"] = ticker
        data = await self.request("GET", "/portfolio/positions", params=params, auth=True)
        return data.get("market_positions", data.get("positions", []))

    async def get_orders(self, *, status: str | None = None, ticker: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if status:
            params["status"] = status
        if ticker:
            params["ticker"] = ticker
        data = await self.request("GET", "/portfolio/orders", params=params, auth=True)
        return data.get("orders", [])

    async def get_fills(self, *, ticker: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit}
        if ticker:
            params["ticker"] = ticker
        data = await self.request("GET", "/portfolio/fills", params=params, auth=True)
        return data.get("fills", [])

    async def create_order(
        self,
        *,
        ticker: str,
        client_order_id: str,
        side: Side,
        action: Action,
        price_dollars: float,
        contracts: int,
        time_in_force: str = "good_till_canceled",
        post_only: bool = False,
        exchange_index: int = 0,
    ) -> dict[str, Any]:
        """Submit a limit order using Kalshi V2 single-book /portfolio/events/orders.

        Single-book mapping:
          - BUY YES at P  -> side="bid", price=P
          - SELL YES at P -> side="ask", price=P
          - BUY NO at P   -> side="ask", price=1-P
          - SELL NO at P  -> side="bid", price=1-P
        """
        if side == Side.YES:
            book_side = "bid" if action == Action.BUY else "ask"
            yes_price = price_dollars
        else:
            book_side = "ask" if action == Action.BUY else "bid"
            yes_price = round(1.0 - price_dollars, 4)

        payload: dict[str, Any] = {
            "ticker": ticker,
            "client_order_id": client_order_id,
            "side": book_side,
            "count": f"{float(contracts):.2f}",
            "price": f"{yes_price:.4f}",
            "time_in_force": time_in_force,
            "post_only": post_only,
            "subaccount": 0,
            "exchange_index": exchange_index,
        }
        return await self.request("POST", "/portfolio/events/orders", json_body=payload, auth=True)

    async def cancel_order(self, order_id: str) -> dict[str, Any]:
        return await self.request("DELETE", f"/portfolio/orders/{order_id}", auth=True)

    async def amend_order(
        self,
        order_id: str,
        *,
        ticker: str,
        side: Side,
        action: Action,
        client_order_id: str,
        updated_client_order_id: str,
        price_dollars: float,
        contracts: int,
    ) -> dict[str, Any]:
        price_field = "yes_price_dollars" if side == Side.YES else "no_price_dollars"
        payload: dict[str, Any] = {
            "ticker": ticker,
            "side": side.value,
            "action": action.value,
            "client_order_id": client_order_id,
            "updated_client_order_id": updated_client_order_id,
            "count_fp": f"{float(contracts):.2f}",
            price_field: f"{price_dollars:.4f}",
        }
        return await self.request("POST", f"/portfolio/orders/{order_id}/amend", json_body=payload, auth=True)


WsCallback = Callable[[dict[str, Any]], Awaitable[None]]


class KalshiWebSocketClient:
    """Authenticated Kalshi WebSocket client for orderbook, ticker, and fill updates."""

    def __init__(
        self,
        ws_url: str,
        signer: KalshiSigner,
        *,
        on_orderbook: Callable[[OrderBook], Awaitable[None]] | None = None,
        on_ticker: WsCallback | None = None,
        on_fill: WsCallback | None = None,
    ) -> None:
        self.ws_url = ws_url
        self._ws_path = urlparse(ws_url).path or "/trade-api/ws/v2"
        self.signer = signer
        self.on_orderbook = on_orderbook
        self.on_ticker = on_ticker
        self.on_fill = on_fill

        self._books: dict[str, OrderBook] = {}
        self._subscribed_tickers: set[str] = set()
        self._running = False
        self._ws: Any = None
        self._cmd_id = 1
        self.connected = False

    def _next_id(self) -> int:
        cid = self._cmd_id
        self._cmd_id += 1
        return cid

    async def subscribe_markets(self, tickers: list[str], *, include_fills: bool = False) -> None:
        self._subscribed_tickers.update(tickers)
        if not self._ws or not self.connected:
            return
        channels = ["orderbook_delta", "ticker"]
        if include_fills:
            channels.append("fill")
        cmd = {
            "id": self._next_id(),
            "cmd": "subscribe",
            "params": {"channels": channels, "market_tickers": sorted(self._subscribed_tickers)},
        }
        await self._ws.send(json.dumps(cmd))

    async def run(self, *, include_fills: bool = False) -> None:
        self._running = True
        backoff = 1.0
        while self._running:
            headers = self.signer.ws_headers(self._ws_path)
            try:
                async with websockets.connect(
                    self.ws_url,
                    additional_headers=headers,
                    ping_interval=20,
                    ping_timeout=20,
                ) as ws:
                    self._ws = ws
                    self.connected = True
                    backoff = 1.0
                    logger.info("Connected to Kalshi WebSocket at %s", self.ws_url)
                    if self._subscribed_tickers:
                        await self.subscribe_markets(
                            list(self._subscribed_tickers), include_fills=include_fills
                        )
                    async for raw in ws:
                        if not self._running:
                            break
                        await self._handle_message(json.loads(raw))
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.connected = False
                self._ws = None
                logger.warning("Kalshi WS disconnected (%s), reconnecting in %.1fs", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)
        self.connected = False
        self._ws = None

    async def stop(self) -> None:
        self._running = False
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass

    async def _handle_message(self, data: dict[str, Any]) -> None:
        msg_type = data.get("type")
        msg = data.get("msg") or {}
        if msg_type == "orderbook_snapshot":
            ticker = msg.get("market_ticker")
            if ticker:
                book = parse_orderbook_payload(ticker, msg)
                self._books[ticker] = book
                if self.on_orderbook:
                    await self.on_orderbook(book)
        elif msg_type == "orderbook_delta":
            ticker = msg.get("market_ticker")
            if ticker and ticker in self._books:
                book = apply_orderbook_delta(self._books[ticker], msg)
                if self.on_orderbook:
                    await self.on_orderbook(book)
        elif msg_type == "ticker" and self.on_ticker:
            await self.on_ticker(msg)
        elif msg_type == "fill" and self.on_fill:
            await self.on_fill(msg)
