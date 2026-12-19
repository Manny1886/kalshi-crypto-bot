"""Async SQLite persistence for signals, orders, fills, and settled trades."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import aiosqlite

from kalshi_bot.models import Fill, Order, Position, Signal

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    strategy TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    action TEXT NOT NULL,
    limit_price REAL NOT NULL,
    contracts INTEGER NOT NULL,
    model_prob REAL NOT NULL,
    net_edge REAL NOT NULL,
    reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    client_order_id TEXT PRIMARY KEY,
    exchange_order_id TEXT,
    ts REAL NOT NULL,
    updated_at REAL NOT NULL,
    mode TEXT NOT NULL,
    strategy TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    action TEXT NOT NULL,
    limit_price REAL NOT NULL,
    contracts INTEGER NOT NULL,
    filled_contracts INTEGER NOT NULL,
    avg_fill_price REAL NOT NULL,
    total_fee REAL NOT NULL,
    status TEXT NOT NULL,
    signal_to_order_ms REAL,
    reject_reason TEXT
);

CREATE TABLE IF NOT EXISTS fills (
    fill_id TEXT PRIMARY KEY,
    client_order_id TEXT NOT NULL,
    exchange_order_id TEXT,
    ts REAL NOT NULL,
    mode TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    action TEXT NOT NULL,
    price REAL NOT NULL,
    contracts INTEGER NOT NULL,
    fee REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS settlements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    contracts INTEGER NOT NULL,
    avg_entry_price REAL NOT NULL,
    total_fees REAL NOT NULL,
    cost_basis REAL NOT NULL,
    settlement_value REAL NOT NULL,
    realized_pnl REAL NOT NULL
);
"""


class TradeStore:
    """Async SQLite trade log."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None

    async def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA_SQL)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def log_signal(self, signal: Signal) -> None:
        if self._conn is None:
            return
        await self._conn.execute(
            """INSERT INTO signals (ts, strategy, ticker, side, action, limit_price, contracts, model_prob, net_edge, reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                signal.created_at_ts,
                signal.strategy,
                signal.ticker,
                signal.side.value,
                signal.action.value,
                signal.limit_price,
                signal.contracts,
                signal.model_prob,
                signal.net_edge,
                signal.reason,
            ),
        )
        await self._conn.commit()

    async def upsert_order(self, order: Order, mode: str) -> None:
        if self._conn is None:
            return
        await self._conn.execute(
            """INSERT INTO orders (
                client_order_id, exchange_order_id, ts, updated_at, mode, strategy,
                ticker, side, action, limit_price, contracts, filled_contracts,
                avg_fill_price, total_fee, status, signal_to_order_ms, reject_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(client_order_id) DO UPDATE SET
                exchange_order_id=excluded.exchange_order_id,
                updated_at=excluded.updated_at,
                filled_contracts=excluded.filled_contracts,
                avg_fill_price=excluded.avg_fill_price,
                total_fee=excluded.total_fee,
                status=excluded.status,
                signal_to_order_ms=excluded.signal_to_order_ms,
                reject_reason=excluded.reject_reason
            """,
            (
                order.client_order_id,
                order.exchange_order_id,
                order.created_at,
                order.updated_at,
                mode,
                order.strategy,
                order.ticker,
                order.side.value,
                order.action.value,
                order.limit_price,
                order.contracts,
                order.filled_contracts,
                order.avg_fill_price,
                order.total_fee,
                order.status.value,
                order.signal_to_order_ms,
                order.reject_reason,
            ),
        )
        await self._conn.commit()

    async def log_fill(self, fill: Fill) -> None:
        if self._conn is None:
            return
        await self._conn.execute(
            """INSERT OR IGNORE INTO fills
               (fill_id, client_order_id, exchange_order_id, ts, mode, ticker, side, action, price, contracts, fee)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                fill.fill_id,
                fill.client_order_id,
                fill.exchange_order_id,
                fill.timestamp,
                fill.mode,
                fill.ticker,
                fill.side.value,
                fill.action.value,
                fill.price,
                fill.contracts,
                fill.fee,
            ),
        )
        await self._conn.commit()

    async def log_settlement(self, pos: Position, ts: float) -> None:
        if self._conn is None:
            return
        await self._conn.execute(
            """INSERT INTO settlements
               (ts, ticker, side, contracts, avg_entry_price, total_fees, cost_basis, settlement_value, realized_pnl)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                ts,
                pos.ticker,
                pos.side.value,
                pos.contracts,
                pos.avg_entry_price,
                pos.total_fees,
                pos.cost_basis,
                pos.settlement_value,
                pos.realized_pnl,
            ),
        )
        await self._conn.commit()

    async def recent_orders(self, limit: int = 50) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        cur = await self._conn.execute(
            "SELECT * FROM orders ORDER BY ts DESC LIMIT ?", (limit,)
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def recent_fills(self, limit: int = 50) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        cur = await self._conn.execute(
            "SELECT * FROM fills ORDER BY ts DESC LIMIT ?", (limit,)
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def filled_tickers(self) -> set[str]:
        """Tickers with at least one fill (used to enforce one trade per market after restarts)."""
        if self._conn is None:
            return set()
        cur = await self._conn.execute("SELECT DISTINCT ticker FROM fills")
        return {r[0] for r in await cur.fetchall()}

    async def restore_paper(self, paper, risk) -> dict[str, Any]:
        """Rebuild PaperBroker cash/positions/stats and today's realized P&L from the SQLite log."""
        from datetime import datetime, timezone

        from kalshi_bot.models import Action, Fill, Position, Side

        if self._conn is None:
            return {}
        fills = [dict(r) for r in await (await self._conn.execute("SELECT * FROM fills ORDER BY ts")).fetchall()]
        setts = [dict(r) for r in await (await self._conn.execute("SELECT * FROM settlements ORDER BY ts")).fetchall()]
        orders = {
            r["client_order_id"]: dict(r)
            for r in await (await self._conn.execute("SELECT client_order_id, strategy FROM orders")).fetchall()
        }
        close_cache: dict[str, Any] = {}
        for f in fills:
            side = Side(f["side"])
            fill = Fill(
                fill_id=f["fill_id"], client_order_id=f["client_order_id"],
                exchange_order_id=f["exchange_order_id"], ticker=f["ticker"], side=side,
                action=Action(f["action"]), price=f["price"], contracts=f["contracts"],
                fee=f["fee"], timestamp=f["ts"], mode=f["mode"],
            )
            paper.fills.append(fill)
            cost = f["contracts"] * f["price"] + f["fee"]
            paper.cash -= cost
            paper.total_fees += f["fee"]
            key = (f["ticker"], side)
            pos = paper.positions.get(key)
            if pos is None:
                paper.positions[key] = Position(
                    ticker=f["ticker"], side=side, contracts=f["contracts"],
                    avg_entry_price=f["price"], total_fees=f["fee"], cost_basis=cost,
                )
            else:
                n = pos.contracts + f["contracts"]
                pos.avg_entry_price = (pos.avg_entry_price * pos.contracts + f["price"] * f["contracts"]) / n
                pos.contracts = n
                pos.total_fees += f["fee"]
                pos.cost_basis += cost
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        for st in setts:
            key = (st["ticker"], Side(st["side"]))
            pos = paper.positions.pop(key, None)
            if pos is None:
                pos = Position(ticker=st["ticker"], side=key[1], contracts=st["contracts"],
                               avg_entry_price=st["avg_entry_price"], total_fees=st["total_fees"],
                               cost_basis=st["cost_basis"])
            pos.settled = True
            pos.settlement_value = st["settlement_value"]
            pos.realized_pnl = st["realized_pnl"]
            paper.settled_positions.append(pos)
            paper.cash += st["settlement_value"]
            paper.realized_pnl += st["realized_pnl"]
            if st["realized_pnl"] >= 0:
                paper.wins += 1
            else:
                paper.losses += 1
            if datetime.fromtimestamp(st["ts"], tz=timezone.utc).strftime("%Y-%m-%d") == today:
                risk.record_realized_pnl(st["realized_pnl"])
        return {
            "fills": len(fills),
            "settlements": len(setts),
            "open_positions": len(paper.positions),
            "cash": round(paper.cash, 4),
            "strategies_seen": sorted({o["strategy"] for o in orders.values()}),
        }
