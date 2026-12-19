"""CLI entrypoint for running Kalshi BotEngine + FastAPI metrics server."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys

import uvicorn

from kalshi_bot.api import create_app
from kalshi_bot.config import Settings
from kalshi_bot.engine import BotEngine


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stdout,
    )


async def run_bot(
    settings: Settings,
    *,
    smoke_seconds: float | None = None,
    enable_api: bool = True,
) -> dict:
    engine = BotEngine(settings)
    await engine.start()

    server: uvicorn.Server | None = None
    server_task: asyncio.Task[None] | None = None
    if enable_api:
        app = create_app(engine)
        cfg = uvicorn.Config(
            app,
            host=settings.api_host,
            port=settings.bind_port,
            log_level="warning",
        )
        server = uvicorn.Server(cfg)
        server_task = asyncio.create_task(server.serve(), name="fastapi-server")

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        if smoke_seconds is not None:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=smoke_seconds)
            except asyncio.TimeoutError:
                pass
        else:
            await stop_event.wait()
    finally:
        summary = {
            "health": engine.health_snapshot(),
            "stats": engine.stats_snapshot(),
        }
        if server is not None:
            server.should_exit = True
        if server_task is not None:
            try:
                await asyncio.wait_for(server_task, timeout=5.0)
            except Exception:
                server_task.cancel()
        await engine.stop()
    return summary


def cli() -> None:
    parser = argparse.ArgumentParser(description="Kalshi async crypto trading bot")
    parser.add_argument(
        "--smoke-seconds",
        type=float,
        default=None,
        help="Run for a bounded number of seconds (paper smoke test) and print JSON summary",
    )
    parser.add_argument(
        "--no-api",
        action="store_true",
        help="Disable the FastAPI HTTP server",
    )
    args = parser.parse_args()

    settings = Settings()
    _configure_logging(settings.log_level)
    summary = asyncio.run(
        run_bot(settings, smoke_seconds=args.smoke_seconds, enable_api=not args.no_api)
    )
    if args.smoke_seconds is not None:
        print(json.dumps(summary, indent=2, default=str))


if __name__ == "__main__":
    cli()
