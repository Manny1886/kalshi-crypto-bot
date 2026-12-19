"""Unit tests for Kalshi exact quadratic fee math and price rounding."""

import pytest

from kalshi_bot.fees import (
    breakeven_probability,
    fee_per_contract,
    maker_fee,
    max_affordable_contracts,
    round_to_kalshi_tick,
    taker_fee,
)


def test_taker_fee_50_cents_100_contracts():
    # 0.07 * 100 * 0.5 * 0.5 = 1.75 exact
    assert taker_fee(0.50, 100) == pytest.approx(1.75, abs=1e-9)


def test_taker_fee_90_cents_1_contract_rounds_up_to_subcent():
    # 0.07 * 1 * 0.90 * 0.10 = 0.0063 exact
    assert taker_fee(0.90, 1) == pytest.approx(0.0063, abs=1e-9)
    # 0.07 * 1 * 0.91 * 0.09 = 0.005733 -> ceil to $0.0058
    assert taker_fee(0.91, 1) == pytest.approx(0.0058, abs=1e-9)


def test_taker_fee_zero_multiplier_and_bounds():
    assert taker_fee(0.50, 10, fee_multiplier=0.0) == 0.0
    assert taker_fee(0.0, 10) == 0.0
    assert taker_fee(1.0, 10) == 0.0
    assert taker_fee(0.50, 0) == 0.0


def test_maker_fee_standard_vs_maker_fee_series():
    assert maker_fee(0.50, 100, fee_type="quadratic") == 0.0
    # 0.0175 * 100 * 0.5 * 0.5 = 0.4375
    assert maker_fee(0.50, 100, fee_type="quadratic_with_maker_fees") == pytest.approx(0.4375, abs=1e-9)


def test_breakeven_probability():
    # At 90c taker: 0.90 + 0.0063 = 0.9063
    assert breakeven_probability(0.90) == pytest.approx(0.9063, abs=1e-9)
    assert fee_per_contract(0.90, is_maker=True, fee_type="quadratic") == 0.0


def test_tapered_deci_cent_rounding():
    assert round_to_kalshi_tick(0.556) == 0.56
    assert round_to_kalshi_tick(0.556, direction="down") == 0.55
    assert round_to_kalshi_tick(0.9544) == 0.954
    assert round_to_kalshi_tick(0.0456, direction="up") == 0.046
    assert round_to_kalshi_tick(0.0001) == 0.001
    assert round_to_kalshi_tick(0.9999) == 0.999


def test_max_affordable_contracts_respects_fees():
    # Budget $10 at $0.90: 11 * 0.90 = 9.90, fee = ceil(0.07*11*0.09)=0.0693 -> 9.9693 <= 10.00
    c = max_affordable_contracts(10.0, 0.90)
    assert c == 11
    assert c * 0.90 + taker_fee(0.90, c) <= 10.0 + 1e-9
    assert (c + 1) * 0.90 + taker_fee(0.90, c + 1) > 10.0
