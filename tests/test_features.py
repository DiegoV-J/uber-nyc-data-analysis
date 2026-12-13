"""Feature engineering: take-rate, composite score, deadhead and Markov."""

from __future__ import annotations

import duckdb
import numpy as np
import pandas as pd
import pytest

from src.data_cleaning import DataCleaner
from src.feature_engineering import (
    FEATURES_VIEW,
    build_features_view,
    compute_markov_matrix,
    compute_zone_deadhead,
    compute_zone_scores,
    MIN_TRIPS_FOR_RANKING,
)


@pytest.fixture()
def features_con(con: duckdb.DuckDBPyConnection, zone_lookup: pd.DataFrame) -> duckdb.DuckDBPyConnection:
    """A DuckDB connection with ``clean_trips`` and the feature view built."""
    DataCleaner(con).run(validate=False)
    build_features_view(con, lookup=zone_lookup)
    return con


class TestTakeRate:
    def test_take_rate_formula_matches_definition(self, features_con) -> None:
        df = features_con.execute(
            f"""
            SELECT driver_pay, base_passenger_fare, congestion_surcharge,
                   airport_fee, platform_gross, take_rate
            FROM {FEATURES_VIEW}
            WHERE service_type = 'hvfhv' AND platform_gross > 0 AND take_rate IS NOT NULL
            LIMIT 200
            """
        ).fetch_df()
        assert len(df) > 0
        expected = 1 - df["driver_pay"] / df["platform_gross"]
        assert np.allclose(df["take_rate"], expected, atol=1e-9)

    def test_platform_gross_excludes_tolls_and_tips(self, features_con) -> None:
        row = features_con.execute(
            f"""
            SELECT platform_gross, base_passenger_fare, congestion_surcharge, airport_fee
            FROM {FEATURES_VIEW} WHERE service_type = 'hvfhv' LIMIT 1
            """
        ).fetchone()
        assert row[0] == pytest.approx(
            row[1] + (row[2] or 0) + (row[3] or 0), rel=1e-9
        )

    def test_yellow_has_no_take_rate(self, features_con) -> None:
        n = features_con.execute(
            f"SELECT count(*) FROM {FEATURES_VIEW} "
            f"WHERE service_type = 'yellow' AND take_rate IS NOT NULL"
        ).fetchone()[0]
        assert n == 0, "street-hail has no platform, so take_rate must be NULL"

    def test_take_rate_within_plausible_bounds(self, features_con) -> None:
        stats = features_con.execute(
            f"SELECT min(take_rate), max(take_rate) FROM {FEATURES_VIEW} "
            f"WHERE take_rate IS NOT NULL"
        ).fetchone()
        assert -0.5 < float(stats[0]) < 1.0
        assert float(stats[1]) <= 1.0

    def test_take_rate_is_null_when_gross_booking_is_negligible(self, features_con) -> None:
        """A ratio over a near-zero denominator is not a take-rate.

        148k real HVFHV trips carry a platform gross of essentially zero; dividing by it
        produced take-rates down to -1,408 and poisoned every AVG(take_rate) downstream.
        The guard now requires at least USD 1.00 of gross booking.
        """
        bad = features_con.execute(
            f"SELECT count(*) FROM {FEATURES_VIEW} "
            f"WHERE take_rate IS NOT NULL AND platform_gross < 1.0"
        ).fetchone()[0]
        assert bad == 0

    def test_take_rate_magnitude_never_explodes(self, features_con) -> None:
        worst = features_con.execute(
            f"SELECT min(take_rate), max(take_rate) FROM {FEATURES_VIEW} "
            f"WHERE take_rate IS NOT NULL"
        ).fetchone()
        assert max(abs(float(worst[0])), abs(float(worst[1]))) < 50.0, (
            f"take_rate magnitude {worst} indicates a near-zero denominator leaked through"
        )


class TestApproachTime:
    def test_approach_is_measured_for_hvfhv(self, features_con) -> None:
        mean_approach = features_con.execute(
            f"SELECT avg(approach_minutes) FROM {FEATURES_VIEW} "
            f"WHERE service_type = 'hvfhv' AND approach_minutes IS NOT NULL"
        ).fetchone()[0]
        assert mean_approach is not None
        assert 0.0 <= float(mean_approach) < 60.0

    def test_approach_is_null_for_yellow(self, features_con) -> None:
        n = features_con.execute(
            f"SELECT count(*) FROM {FEATURES_VIEW} "
            f"WHERE service_type = 'yellow' AND approach_minutes IS NOT NULL"
        ).fetchone()[0]
        assert n == 0, "yellow street-hail has no request timestamp"

    def test_approach_never_negative(self, features_con) -> None:
        n = features_con.execute(
            f"SELECT count(*) FROM {FEATURES_VIEW} WHERE approach_minutes < 0"
        ).fetchone()[0]
        assert n == 0


class TestTemporalFeatures:
    def test_dow_is_monday_first(self, features_con) -> None:
        row = features_con.execute(
            f"""SELECT pickup_dow, day_name FROM {FEATURES_VIEW}
                WHERE pickup_dow IS NOT NULL LIMIT 1"""
        ).fetchone()
        expected = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
        assert row[1] == expected[int(row[0])]

    def test_weekend_flag_consistent_with_dow(self, features_con) -> None:
        bad = features_con.execute(
            f"""SELECT count(*) FROM {FEATURES_VIEW}
                WHERE (pickup_dow IN (5,6)) <> (is_weekend = 1)"""
        ).fetchone()[0]
        assert bad == 0

    def test_time_slot_labels_are_finite(self, features_con) -> None:
        slots = {
            r[0]
            for r in features_con.execute(
                f"SELECT DISTINCT time_slot FROM {FEATURES_VIEW}"
            ).fetchall()
        }
        assert slots <= {
            "Late Night", "Early Morning", "Midday", "Rush Hour", "Evening"
        }


class TestDeadhead:
    def test_deadhead_uses_measured_approach(self, features_con) -> None:
        deadhead = compute_zone_deadhead(features_con, write=False)
        measured = deadhead[deadhead["deadhead_source"] == "measured_hvfhv_approach"]
        assert len(measured) > 0
        assert measured["expected_deadhead_mins"].between(0.25, 30.0).all()

    def test_deadhead_is_never_zero(self, features_con) -> None:
        deadhead = compute_zone_deadhead(features_con, write=False)
        assert (deadhead["expected_deadhead_mins"] > 0).all()

    def test_deadhead_covers_all_active_zones(self, features_con) -> None:
        deadhead = compute_zone_deadhead(features_con, write=False)
        active = features_con.execute(
            f"SELECT count(DISTINCT pu_location_id) FROM {FEATURES_VIEW} "
            f"WHERE pu_location_id BETWEEN 1 AND 263"
        ).fetchone()[0]
        assert len(deadhead) == active

    def test_risk_deciles_are_bounded(self, features_con) -> None:
        deadhead = compute_zone_deadhead(features_con, write=False)
        assert deadhead["deadhead_risk_decile"].between(1, 10).all()


class TestCompositeScore:
    def test_scores_are_ranked_descending(self, features_con) -> None:
        scores = compute_zone_scores(features_con, write=False)
        assert scores["composite_score"].is_monotonic_decreasing

    def test_composite_score_in_unit_interval(self, features_con) -> None:
        scores = compute_zone_scores(features_con, write=False)
        assert scores["composite_score"].between(0, 1).all()

    def test_earnings_rate_uses_base_pay_plus_tips(self, features_con) -> None:
        scores = compute_zone_scores(features_con, write=False)
        row = scores.iloc[0]
        minutes = row["trip_minutes_total"] + row["expected_deadhead_mins"] * row["total_trips"]
        expected = (row["base_pay_total"] + row["tips_total"]) / minutes
        assert row["earnings_per_working_min"] == pytest.approx(expected, rel=1e-3)

    def test_base_pay_plus_tips_reconstructs_driver_pay(self, features_con) -> None:
        scores = compute_zone_scores(features_con, write=False)
        reconstructed = scores["base_pay_total"] + scores["tips_total"]
        assert np.allclose(reconstructed, scores["driver_pay_total"], atol=1e-6)

    def test_ranking_requires_minimum_volume(self, features_con) -> None:
        scores = compute_zone_scores(features_con, write=False)
        eligible = scores[scores["eligible_for_ranking"]]
        assert (eligible["total_trips"] >= MIN_TRIPS_FOR_RANKING).all()

    def test_ranks_are_contiguous(self, features_con) -> None:
        scores = compute_zone_scores(features_con, write=False)
        ranks = scores.loc[scores["eligible_for_ranking"], "rank_eligible"].astype(int)
        assert sorted(ranks) == list(range(1, len(ranks) + 1))

    def test_ewr_is_not_ranked(self, features_con) -> None:
        scores = compute_zone_scores(features_con, write=False)
        ewr = scores[scores["borough"] == "EWR"]
        if not ewr.empty:
            assert not ewr["eligible_for_ranking"].any()


class TestMarkov:
    def test_transition_rows_sum_to_at_most_one(self, features_con, zone_lookup) -> None:
        centroids = pd.read_csv(
            "data/lookup_tables/taxi_zone_centroids.csv"
        ) if __import__("pathlib").Path("data/lookup_tables/taxi_zone_centroids.csv").exists() else None
        if centroids is None:
            pytest.skip("centroids not built")
        markov = compute_markov_matrix(features_con, centroids, write=False)
        row_sums = markov.groupby("origin_zone_id")["transition_prob"].sum()
        assert (row_sums <= 1.0 + 1e-6).all()

    def test_probabilities_are_bounded(self, features_con) -> None:
        from pathlib import Path

        path = Path("data/lookup_tables/taxi_zone_centroids.csv")
        if not path.exists():
            pytest.skip("centroids not built")
        markov = compute_markov_matrix(features_con, pd.read_csv(path), write=False)
        assert markov["transition_prob"].between(0, 1).all()

    def test_no_self_transition(self, features_con) -> None:
        from pathlib import Path

        path = Path("data/lookup_tables/taxi_zone_centroids.csv")
        if not path.exists():
            pytest.skip("centroids not built")
        markov = compute_markov_matrix(features_con, pd.read_csv(path), write=False)
        assert (markov["origin_zone_id"] != markov["dest_zone_id"]).all()

    def test_distances_are_plausible_nyc(self, features_con) -> None:
        """Guards the EPSG:2263 -> WGS84 reprojection; a CRS slip yields 100+ miles."""
        from pathlib import Path

        path = Path("data/lookup_tables/taxi_zone_centroids.csv")
        if not path.exists():
            pytest.skip("centroids not built")
        markov = compute_markov_matrix(features_con, pd.read_csv(path), write=False)
        assert markov["distance_miles"].max() < 60.0, "zone-to-zone distance implausible for NYC"
