"""Render injects PORT; the API must bind 0.0.0.0 and honor PORT over API_PORT."""

from kalshi_bot.config import Settings


def test_port_env_takes_precedence(monkeypatch):
    monkeypatch.setenv("PORT", "10000")
    monkeypatch.setenv("API_PORT", "18081")
    s = Settings(_env_file=None)
    assert s.bind_port == 10000
    assert s.api_host == "0.0.0.0"


def test_falls_back_to_api_port(monkeypatch):
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.setenv("API_PORT", "18081")
    assert Settings(_env_file=None).bind_port == 18081
