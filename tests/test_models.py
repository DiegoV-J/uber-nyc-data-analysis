"""Quantitative models: unit economics, take-rate surface, TLC rule, weather OLS."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.config import (
    TLC_MIN_PAY_PER_MILE,
    TLC_MIN_PAY_PER_MINUTE,
    VEHICLE_EV,
    VEHICLE_ICE,
    VEHICLE_LEASE,
    VEHICLE_TYPES,
)
from src.kpis import build_take_rate_sensitivity, build_unit_economics


@pytest.fixture()
def snapshot() -> dict:
    """A representative KPI snapshot so model tests need no pipeline run."""
    return {
        "earnings_per_working_hour_usd": 53.16,
        "earnings_per_productive_hour_usd": 62.40,
        "miles_per_hour": 15.60,
        "hvfhv_take_rate": 0.2676,
        "total_trips": 95_000_000,
        "avg_fare_usd": 18.42,
    }


class TestVehicleAssumptions:
    def test_three_vehicle_types_defined(self) -> None:
        assert set(VEHICLE_TYPES) == {"ICE", "EV", "LEASE"}

    def test_ev_energy_cost_below_ice(self) -> None:
        assert VEHICLE_EV.fuel_or_energy_per_mile < VEHICLE_ICE.fuel_or_energy_per_mile

    def test_lease_rolls_costs_into_weekly_fixed(self) -> None:
        assert VEHICLE_LEASE.maintenance_per_mile == 0.0
        assert VEHICLE_LEASE.insurance_per_mile == 0.0
        assert VEHICLE_LEASE.fixed_weekly > VEHICLE_ICE.fixed_weekly

    def test_variable_cost_sums_components(self) -> None:
        for veh in VEHICLE_TYPES.values():
            expected = (
                veh.fuel_or_energy_per_mile
                + veh.maintenance_per_mile
                + veh.insurance_per_mile
                + veh.depreciation_per_mile
            )
            assert veh.variable_cost_per_mile == pytest.approx(expected)

    def test_all_costs_positive(self) -> None:
        for veh in VEHICLE_TYPES.values():
            assert veh.variable_cost_per_mile > 0
            assert veh.fixed_weekly > 0


class TestUnitEconomics:
    def test_formula_identity(self, snapshot) -> None:
        df = build_unit_economics(snapshot)
        for _, r in df.iterrows():
            expected = (
                r["gross_hourly_usd"]
                - r["variable_cost_per_hour_usd"]
                - r["fixed_cost_per_hour_usd"]
            )
            assert r["net_hourly_usd"] == pytest.approx(expected, abs=0.02)

    def test_annual_is_weekly_times_fifty(self, snapshot) -> None:
        df = build_unit_economics(snapshot)
        assert np.allclose(
            df["net_annual_usd"], (df["net_weekly_usd"] * 50).round(), atol=1.0
        )

    def test_fixed_cost_per_hour_falls_with_hours(self, snapshot) -> None:
        df = build_unit_economics(snapshot)
        ice = df[df["vehicle_code"] == "ICE"]
        assert ice["fixed_cost_per_hour_usd"].is_monotonic_decreasing

    def test_net_income_positive_at_40h(self, snapshot) -> None:
        df = build_unit_economics(snapshot)
        at40 = df[df["weekly_hours"] == 40]
        assert (at40["net_hourly_usd"] > 0).all()

    def test_ev_beats_ice_on_variable_cost(self, snapshot) -> None:
        df = build_unit_economics(snapshot)
        at40 = df[df["weekly_hours"] == 40].set_index("vehicle_code")
        assert at40.loc["EV", "variable_cost_per_hour_usd"] < at40.loc["ICE", "variable_cost_per_hour_usd"]

    def test_gross_hourly_is_shared_across_vehicles(self, snapshot) -> None:
        df = build_unit_economics(snapshot)
        assert df["gross_hourly_usd"].nunique() == 1


class TestTakeRateSensitivity:
    def test_grid_is_complete(self, snapshot) -> None:
        df = build_take_rate_sensitivity(snapshot)
        assert len(df) == 7 * 7

    def test_net_income_falls_as_take_rate_rises(self, snapshot) -> None:
        df = build_take_rate_sensitivity(snapshot)
        middle = df[np.isclose(df["utilisation"], 0.60)].sort_values("take_rate")
        assert middle["net_hourly_usd"].is_monotonic_decreasing

    def test_net_income_rises_with_utilisation(self, snapshot) -> None:
        df = build_take_rate_sensitivity(snapshot)
        at_25 = df[np.isclose(df["take_rate"], 0.25)].sort_values("utilisation")
        assert at_25["net_hourly_usd"].is_monotonic_increasing

    def test_driver_gross_equals_gross_times_one_minus_take(self, snapshot) -> None:
        df = build_take_rate_sensitivity(snapshot)
        expected = df["gross_booking_per_hour_usd"] * (1 - df["take_rate"])
        assert np.allclose(df["driver_gross_per_hour_usd"], expected, atol=0.01)


class TestTlcMinimumPayRule:
    def test_rates_are_configured(self) -> None:
        assert TLC_MIN_PAY_PER_MINUTE > 0
        assert TLC_MIN_PAY_PER_MILE > 0

    def test_floor_calculation_is_additive(self) -> None:
        minutes, miles = 20.0, 5.0
        floor = TLC_MIN_PAY_PER_MINUTE * minutes + TLC_MIN_PAY_PER_MILE * miles
        assert floor == pytest.approx(0.70 * 20 + 1.13 * 5)

    def test_floor_scales_with_distance(self) -> None:
        near = TLC_MIN_PAY_PER_MILE * 2
        far = TLC_MIN_PAY_PER_MILE * 20
        assert far > near


class TestWeatherRegression:
    def test_ols_recovers_known_elasticity(self) -> None:
        """The fixed-effects estimator must recover a planted coefficient."""
        from src.weather_enrichment import _ols_with_fixed_effects

        rng = np.random.default_rng(7)
        n = 24 * 60
        hour_of_week = np.tile(np.arange(24 * 7), n // (24 * 7) + 1)[:n]
        rain = rng.random(n) * 3.0
        true_beta = -0.05
        log_trips = (
            8.0
            + 0.4 * np.sin(hour_of_week / 24 * 2 * np.pi)
            + true_beta * rain
            + rng.normal(0, 0.05, n)
        )
        beta, se, r2 = _ols_with_fixed_effects(log_trips, rain, hour_of_week)
        assert beta == pytest.approx(true_beta, abs=0.01)
        assert se > 0
        assert 0.0 <= r2 <= 1.0

    def test_ols_handles_zero_variance_regressor(self) -> None:
        from src.weather_enrichment import _ols_with_fixed_effects

        n = 200
        beta, se, r2 = _ols_with_fixed_effects(
            np.random.default_rng(1).normal(size=n),
            np.zeros(n),
            np.arange(n) % 168,
        )
        assert np.isnan(beta)

    def test_wmo_regimes_cover_common_codes(self) -> None:
        from src.weather_enrichment import WMO_REGIME

        for code in (0, 3, 61, 71, 95):
            assert code in WMO_REGIME


class TestKpiSnapshotSchema:
    def test_snapshot_has_required_keys(self, kpi_snapshot) -> None:
        required = {
            "total_trips",
            "total_driver_pay_usd",
            "total_passenger_spend_usd",
            "avg_fare_usd",
            "avg_speed_mph",
            "hvfhv_take_rate",
            "earnings_per_working_hour_usd",
            "deadhead_share_of_working_time",
            "tlc_min_pay_compliance_rate",
            "analysis_window_start",
            "analysis_window_end",
        }
        assert required <= set(kpi_snapshot)

    def test_financial_sanity(self, kpi_snapshot) -> None:
        assert kpi_snapshot["total_driver_pay_usd"] > 0
        assert kpi_snapshot["total_passenger_spend_usd"] > kpi_snapshot["total_driver_pay_usd"]
        assert 0 < kpi_snapshot["avg_fare_usd"] < 500
        assert 0 < kpi_snapshot["avg_speed_mph"] < 80
        assert -0.5 < kpi_snapshot["hvfhv_take_rate"] < 1.0
        assert 0 <= kpi_snapshot["tlc_min_pay_compliance_rate"] <= 1

    def test_accounting_identity_holds(self, kpi_snapshot) -> None:
        """Passenger spend must exceed driver pay by the retained platform/fee share."""
        spend = kpi_snapshot["total_passenger_spend_usd"]
        pay = kpi_snapshot["total_driver_pay_usd"]
        assert 0 < pay / spend < 1.0

    def test_tlc_floor_coverage_is_documented_as_an_indicator(self, kpi_snapshot) -> None:
        note = kpi_snapshot.get("tlc_min_pay_note", "")
        assert "indicator" in note.lower() or "not a legal" in note.lower(), (
            "the TLC floor coverage must be framed as an indicator, not legal compliance"
        )

    def test_deadhead_metric_is_documented_as_a_lower_bound(self, kpi_snapshot) -> None:
        """Approach time excludes idle/cruising, so the share cannot be utilisation."""
        note = kpi_snapshot.get("deadhead_measure_note", "")
        assert "lower bound" in note.lower()
        assert 0 < kpi_snapshot["deadhead_share_of_working_time"] < 1
        assert 0 < kpi_snapshot["utilisation_assumption_for_modelling"] < 1

    def test_window_overlaps_the_downloaded_year(self, kpi_snapshot) -> None:
        """The accepted window may include a two-day pad either side of the months."""
        start = pd.Timestamp(kpi_snapshot["analysis_window_start"])
        end = pd.Timestamp(kpi_snapshot["analysis_window_end"])
        assert start >= pd.Timestamp("2024-12-29"), f"window starts too early: {start}"
        assert end <= pd.Timestamp("2025-11-05"), f"window ends too late: {end}"
        assert (end - start).days >= 100, "window should span the four publication months"
        assert start.year == 2024 or start.year == 2025
        assert end.year == 2025


class TestQualityAudit:
    def test_retention_is_high_but_not_perfect(self, quality_audit) -> None:
        retention = quality_audit["cleaning"]["retention_rate"]
        assert 0.90 < retention < 1.0, "real TLC data always needs some rejection"

    def test_waterfall_reconciles(self, quality_audit) -> None:
        cleaning = quality_audit["cleaning"]
        assert cleaning["rows_in"] - cleaning["rows_out"] == sum(
            s["rows"] for s in cleaning["waterfall"] if s["reason"] != "RETAINED"
        )

    def test_contract_passed(self, quality_audit) -> None:
        assert quality_audit["cleaning"]["contract_status"] == "passed"

    def test_window_guard_was_applied(self, quality_audit) -> None:
        rules = {r["rule"] for r in quality_audit["rules_applied"]}
        assert "timestamp_outside_window" in rules
