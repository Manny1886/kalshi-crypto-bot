"""Configuration loaded from environment variables."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Mode & Environment
    live_trading: bool = Field(default=False, alias="LIVE_TRADING")
    kalshi_env: Literal["prod", "demo"] = Field(default="prod", alias="KALSHI_ENV")
    use_recommended_hosts: bool = Field(default=False, alias="KALSHI_USE_RECOMMENDED_HOSTS")

    # Credentials
    kalshi_api_key_id: str | None = Field(default=None, alias="KALSHI_API_KEY_ID")
    kalshi_private_key_path: str | None = Field(default=None, alias="KALSHI_PRIVATE_KEY_PATH")

    # Risk limits
    starting_capital: float = Field(default=210.0, alias="STARTING_CAPITAL", gt=0)
    max_dollars_per_market: float = Field(default=15.0, alias="MAX_DOLLARS_PER_MARKET", gt=0)
    max_open_exposure_dollars: float = Field(default=63.0, alias="MAX_OPEN_EXPOSURE_DOLLARS", gt=0)
    daily_loss_limit_dollars: float = Field(default=25.0, alias="DAILY_LOSS_LIMIT_DOLLARS", gt=0)
    max_orders_per_minute: int = Field(default=12, alias="MAX_ORDERS_PER_MINUTE", ge=1)
    no_trade_final_seconds: float = Field(default=45.0, alias="NO_TRADE_FINAL_SECONDS", ge=0)
    allow_final_seconds_trading: bool = Field(default=False, alias="ALLOW_FINAL_SECONDS_TRADING")
    stale_spot_max_seconds: float = Field(default=10.0, alias="STALE_SPOT_MAX_SECONDS", gt=0)
    stale_book_max_seconds: float = Field(default=15.0, alias="STALE_BOOK_MAX_SECONDS", gt=0)
    min_order_contracts: int = Field(default=1, alias="MIN_ORDER_CONTRACTS", ge=1)

    # Strategy toggles (disabled by default until backtests approve)
    strategy_favorites_enabled: bool = Field(default=False, alias="STRATEGY_FAVORITES_ENABLED")
    strategy_lag_enabled: bool = Field(default=False, alias="STRATEGY_LAG_ENABLED")

    # Winning backtested research strategy (15m favorites 95-98c, 6-8 min left, z>=2)
    strategy_research_fav_enabled: bool = Field(default=False, alias="STRATEGY_RESEARCH_FAV_ENABLED")
    research_fav_min_price: float = Field(default=0.95, alias="RESEARCH_FAV_MIN_PRICE")
    research_fav_max_price: float = Field(default=0.98, alias="RESEARCH_FAV_MAX_PRICE")
    # Research band() is price < hi, so 0.98 itself is excluded (matches backtest).
    research_fav_max_price_inclusive: bool = Field(default=False, alias="RESEARCH_FAV_MAX_PRICE_INCLUSIVE")
    research_fav_k_min: int = Field(default=6, alias="RESEARCH_FAV_K_MIN")
    research_fav_k_max: int = Field(default=8, alias="RESEARCH_FAV_K_MAX")
    research_fav_min_z: float = Field(default=2.0, alias="RESEARCH_FAV_MIN_Z")
    research_fav_max_spread: float = Field(default=0.01, alias="RESEARCH_FAV_MAX_SPREAD")
    research_fav_stake_dollars: float = Field(default=10.0, alias="RESEARCH_FAV_STAKE_DOLLARS", gt=0)
    research_fav_liquidity_lookback_hours: float = Field(default=24.0, alias="RESEARCH_FAV_LIQUIDITY_LOOKBACK_HOURS", gt=0)
    fifteen_min_only: bool = Field(default=False, alias="DISCOVERY_FIFTEEN_MIN_ONLY")
    paper_restore_state: bool = Field(default=True, alias="PAPER_RESTORE_STATE")

    # Strategy parameters
    favorites_min_prob: float = Field(default=0.80, alias="FAVORITES_MIN_PROB")
    favorites_max_price: float = Field(default=0.95, alias="FAVORITES_MAX_PRICE")
    favorites_min_edge: float = Field(default=0.025, alias="FAVORITES_MIN_EDGE")
    favorites_max_spread: float = Field(default=0.04, alias="FAVORITES_MAX_SPREAD")

    lag_min_spot_move_bps: float = Field(default=12.0, alias="LAG_MIN_SPOT_MOVE_BPS")
    lag_lookback_seconds: float = Field(default=10.0, alias="LAG_LOOKBACK_SECONDS")
    lag_min_edge: float = Field(default=0.03, alias="LAG_MIN_EDGE")
    lag_max_spread: float = Field(default=0.05, alias="LAG_MAX_SPREAD")

    # Discovery, Feeds & Polling
    discovery_refresh_seconds: float = Field(default=30.0, alias="DISCOVERY_REFRESH_SECONDS", gt=1)
    orderbook_poll_seconds: float = Field(default=2.0, alias="ORDERBOOK_POLL_SECONDS", gt=0.2)
    max_tracked_markets: int = Field(default=60, alias="MAX_TRACKED_MARKETS", ge=1)
    default_annualized_vol: float = Field(default=0.65, alias="DEFAULT_ANNUALIZED_VOL", gt=0)

    # Server & Storage
    api_host: str = Field(default="0.0.0.0", alias="API_HOST")
    api_port: int = Field(default=8080, alias="API_PORT")
    # Render (and similar hosts) inject PORT; it takes precedence over API_PORT.
    port_env: int | None = Field(default=None, alias="PORT")
    sqlite_db_path: str = Field(default="data/kalshi_bot.db", alias="SQLITE_DB_PATH")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    @field_validator("kalshi_api_key_id", "kalshi_private_key_path", mode="before")
    @classmethod
    def _empty_to_none(cls, v: object) -> object:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @property
    def bind_port(self) -> int:
        return self.port_env if self.port_env is not None else self.api_port

    @property
    def rest_base_url(self) -> str:
        if self.kalshi_env == "demo":
            if self.use_recommended_hosts:
                return "https://external-api.demo.kalshi.co/trade-api/v2"
            return "https://demo-api.kalshi.co/trade-api/v2"
        if self.use_recommended_hosts:
            return "https://external-api.kalshi.com/trade-api/v2"
        return "https://api.elections.kalshi.com/trade-api/v2"

    @property
    def ws_url(self) -> str:
        if self.kalshi_env == "demo":
            if self.use_recommended_hosts:
                return "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2"
            return "wss://demo-api.kalshi.co/trade-api/ws/v2"
        if self.use_recommended_hosts:
            return "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
        return "wss://api.elections.kalshi.com/trade-api/ws/v2"

    @property
    def has_credentials(self) -> bool:
        return bool(
            self.kalshi_api_key_id
            and self.kalshi_private_key_path
            and Path(self.kalshi_private_key_path).is_file()
        )

    @property
    def is_live_mode(self) -> bool:
        return self.live_trading and self.has_credentials

    @property
    def mode_label(self) -> str:
        return "LIVE" if self.is_live_mode else "PAPER"
