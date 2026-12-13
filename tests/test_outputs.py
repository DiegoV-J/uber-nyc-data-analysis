"""Output artefacts: marts, warehouse, BI bundle and compiled reports.

These tests assert the *deliverables* exist with the schemas their consumers
depend on. They skip cleanly when a stage has not been run yet, so the suite is
useful both on a fresh clone and in a fully built workspace.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from src.config import (
    BI_DIR,
    DUCKDB_PATH,
    KPI_SNAPSHOT_PATH,
    MARTS_DIR,
    QUALITY_AUDIT_PATH,
    REPORTS_DIR,
)

ROOT = Path(__file__).resolve().parent.parent

#: mart -> columns that downstream generators rely on.
MART_SCHEMAS: dict[str, set[str]] = {
    "kpi_table": {"metric", "label_en", "label_es", "value", "unit"},
    "zone_scores": {
        "pu_location_id",
        "zone",
        "borough",
        "total_trips",
        "driver_pay_total",
        "tips_total",
        "base_pay_total",
        "expected_deadhead_mins",
        "earnings_per_working_hour",
        "composite_score",
        "zone_rank",
        "rank_eligible",
        "eligible_for_ranking",
    },
    "platform_economics": {
        "platform",
        "service_type",
        "trips",
        "driver_pay",
        "platform_gross",
        "take_rate",
    },
    "service_comparison": {"service_type", "trips", "avg_revenue_per_min", "implied_hourly_usd"},
    "heatmap_dow_hour": {"pickup_dow", "day_name", "pickup_hour", "avg_speed_mph", "avg_revenue_per_min"},
    "borough_summary": {"borough", "trips", "driver_pay", "avg_revenue_per_min"},
    "daily_demand": {"date_key", "trips", "driver_pay", "avg_precipitation_mm"},
    "pay_stats": {"service_type", "period", "n", "p50", "p90", "mean"},
    "pay_distribution": {"service_type", "period", "bin_lo", "bin_hi", "density"},
    "pareto_zones": {"revenue_rank", "zone", "driver_pay", "cumulative_share"},
    "unit_economics": {
        "vehicle_code",
        "weekly_hours",
        "gross_hourly_usd",
        "net_hourly_usd",
        "net_annual_usd",
    },
    "take_rate_sensitivity": {"take_rate", "utilisation", "net_hourly_usd"},
    "weather_impact": {"weather_regime", "trips", "share_of_trips"},
    "airport_economics": {"segment", "trips", "avg_driver_pay"},
    "tlc_min_pay_sensitivity": {"schedule", "per_minute", "per_mile", "coverage_rate"},
    "zone_deadhead_risk": {"pu_location_id", "expected_deadhead_mins", "deadhead_source"},
}


@pytest.fixture(scope="module")
def marts_present() -> bool:
    return (MARTS_DIR / "zone_scores.csv").exists()


@pytest.mark.parametrize("mart_name", sorted(MART_SCHEMAS))
def test_mart_exists_with_expected_columns(mart_name: str, marts_present: bool) -> None:
    if not marts_present:
        pytest.skip("marts not built; run `python run_pipeline.py run-pipeline`")
    path = MARTS_DIR / f"{mart_name}.csv"
    if not path.exists():
        pytest.skip(f"{mart_name}.csv not produced")
    df = pd.read_csv(path)
    missing = MART_SCHEMAS[mart_name] - set(df.columns)
    assert not missing, f"{mart_name} missing {sorted(missing)}"
    assert len(df) > 0, f"{mart_name} is empty"


class TestZoneRankingIntegrity:
    def test_zone_82_is_not_a_top_leader(self, marts_present) -> None:
        """The headline regression test against the old synthetic artefact."""
        if not marts_present:
            pytest.skip("marts not built")
        zones = pd.read_csv(MARTS_DIR / "zone_scores.csv")
        ranked = zones[zones["eligible_for_ranking"]].head(10)
        assert 82 not in set(ranked["pu_location_id"]), (
            "zone 82 (the synthetic-bias artefact) must not rank in the top 10 on real data"
        )

    def test_airports_and_midtown_lead(self, marts_present) -> None:
        if not marts_present:
            pytest.skip("marts not built")
        zones = pd.read_csv(MARTS_DIR / "zone_scores.csv")
        top5 = zones[zones["eligible_for_ranking"]].head(5)
        leaders = " ".join(top5["zone"].astype(str))
        assert any(a in leaders for a in ("JFK", "LaGuardia", "Midtown")), (
            f"expected airport/Midtown leadership, got: {list(top5['zone'])}"
        )

    def test_all_ranked_zones_are_in_nyc(self, marts_present) -> None:
        if not marts_present:
            pytest.skip("marts not built")
        zones = pd.read_csv(MARTS_DIR / "zone_scores.csv")
        ranked = zones[zones["eligible_for_ranking"]]
        assert (ranked["borough"] != "EWR").all()

    def test_take_rate_null_for_yellow(self, marts_present) -> None:
        if not marts_present:
            pytest.skip("marts not built")
        platform = pd.read_csv(MARTS_DIR / "platform_economics.csv")
        yellow = platform[platform["service_type"] == "yellow"]
        if not yellow.empty:
            assert yellow["take_rate"].isna().all(), "street-hail must not report a take-rate"

    def test_hvfhv_take_rate_in_market_range(self, marts_present) -> None:
        if not marts_present:
            pytest.skip("marts not built")
        platform = pd.read_csv(MARTS_DIR / "platform_economics.csv")
        hvfhv = platform[platform["service_type"] == "hvfhv"]
        assert len(hvfhv) >= 2
        assert hvfhv["take_rate"].between(0.10, 0.45).all(), (
            f"take-rate outside market range: {hvfhv['take_rate'].tolist()}"
        )


class TestWarehouse:
    def test_duckdb_warehouse_built(self) -> None:
        if not DUCKDB_PATH.exists():
            pytest.skip("warehouse not built")
        from src.db_loader import warehouse_summary

        summary = warehouse_summary(DUCKDB_PATH)
        tables = summary["tables"]
        for required in (
            "dim_zone",
            "dim_date",
            "dim_hour",
            "dim_platform",
            "fact_trips",
            "fact_zone_hour",
            "fact_zone_dow_hour",
            "fact_platform_daily",
        ):
            assert required in tables, f"{required} missing from the warehouse"
            assert tables[required] > 0

    def test_zone_dimension_has_263_zones(self) -> None:
        if not DUCKDB_PATH.exists():
            pytest.skip("warehouse not built")
        import duckdb

        con = duckdb.connect(str(DUCKDB_PATH), read_only=True)
        try:
            n = con.execute(
                "SELECT count(*) FROM dim_zone WHERE location_id BETWEEN 1 AND 263"
            ).fetchone()[0]
        finally:
            con.close()
        assert n == 263


class TestExecutiveInputs:
    def test_kpi_snapshot_parses(self) -> None:
        if not KPI_SNAPSHOT_PATH.exists():
            pytest.skip("KPI snapshot not built")
        snap = json.loads(KPI_SNAPSHOT_PATH.read_text(encoding="utf-8"))
        assert snap["total_trips"] > 1_000_000

    def test_audit_parses(self) -> None:
        if not QUALITY_AUDIT_PATH.exists():
            pytest.skip("audit not built")
        audit = json.loads(QUALITY_AUDIT_PATH.read_text(encoding="utf-8"))
        assert audit["cleaning"]["contract_status"] == "passed"

    def test_marts_manifest_describes_every_mart(self, marts_present) -> None:
        if not marts_present:
            pytest.skip("marts not built")
        manifest = MARTS_DIR / "marts_manifest.json"
        assert manifest.exists()
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        assert payload["mart_count"] >= 15
        for entry in payload["marts"].values():
            assert (MARTS_DIR / entry["file"]).exists()
            assert entry["columns"]


class TestBiBundle:
    REQUIRED = (
        ("superset", "docker-compose.superset.yml"),
        ("superset", "dashboard_export.zip"),
        ("tableau", "NYC_TLC_Executive_Dashboard.twb"),
        ("tableau", "calculated_fields_lod.md"),
        ("powerbi", "dax_measures.tmdl"),
        ("powerbi", "queries.m"),
    )

    def test_bi_artefacts_exist(self) -> None:
        missing = [
            str(BI_DIR / folder / name)
            for folder, name in self.REQUIRED
            if not (BI_DIR / folder / name).exists()
        ]
        if missing:
            pytest.skip("BI bundle not built: " + ", ".join(missing))

    def test_tableau_workbook_is_wellformed_xml(self) -> None:
        path = BI_DIR / "tableau" / "NYC_TLC_Executive_Dashboard.twb"
        if not path.exists():
            pytest.skip("Tableau workbook not built")
        import xml.etree.ElementTree as ET

        ET.parse(path)  # raises on malformed XML

    def test_superset_compose_is_valid_yaml(self) -> None:
        path = BI_DIR / "superset" / "docker-compose.superset.yml"
        if not path.exists():
            pytest.skip("Superset compose not built")
        try:
            import yaml
        except ImportError:
            pytest.skip("PyYAML not installed")
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert "services" in payload


class TestReports:
    def test_latex_sources_exist(self) -> None:
        tex = list((REPORTS_DIR / "latex_templates").glob("*.tex"))
        if not tex:
            pytest.skip("LaTeX templates not built")
        assert len(tex) >= 2

    @pytest.mark.parametrize(
        "name", ["NYC_TLC_Executive_Report.pdf", "NYC_TLC_Informe_Ejecutivo.pdf"]
    )
    def test_pdf_exists_and_is_non_trivial(self, name: str) -> None:
        path = REPORTS_DIR / name
        if not path.exists():
            pytest.skip(f"{name} not compiled")
        assert path.stat().st_size > 60_000, f"{name} is suspiciously small"
        assert path.read_bytes()[:5] == b"%PDF-"

    def test_vector_charts_exist(self) -> None:
        assets = REPORTS_DIR / "assets"
        if not assets.exists():
            pytest.skip("report assets not built")
        pdfs = list(assets.glob("*.pdf"))
        if not pdfs:
            pytest.skip("no vector charts yet")
        assert len(pdfs) >= 5

    def test_each_figure_has_pdf_and_png(self) -> None:
        assets = REPORTS_DIR / "assets"
        if not assets.exists() or not list(assets.glob("*.pdf")):
            pytest.skip("report assets not built")
        for pdf in assets.glob("*.pdf"):
            png = pdf.with_suffix(".png")
            assert png.exists(), f"{png.name} missing for {pdf.name}"
            assert pdf.stat().st_size > 5_000, f"{pdf.name} suspiciously small"

    def test_spanish_figure_set_is_localised(self) -> None:
        """The Spanish edition must carry its own translated figure set."""
        es_dir = REPORTS_DIR / "assets" / "es"
        if not es_dir.exists():
            pytest.skip("Spanish figure set not built")
        en_pdfs = {p.name for p in (REPORTS_DIR / "assets").glob("*.pdf")}
        es_pdfs = {p.name for p in es_dir.glob("*.pdf")}
        assert en_pdfs == es_pdfs, "EN and ES figure basenames must match 1:1"
        for pdf in es_dir.glob("*.pdf"):
            assert pdf.with_suffix(".png").exists(), f"{pdf.name} has no PNG twin"

    def test_reports_do_not_mix_languages(self) -> None:
        """Guard the defect where the Spanish PDF embedded English figure titles."""
        es_pdf = REPORTS_DIR / "NYC_TLC_Informe_Ejecutivo.pdf"
        en_pdf = REPORTS_DIR / "NYC_TLC_Executive_Report.pdf"
        if not (es_pdf.exists() and en_pdf.exists()):
            pytest.skip("reports not compiled")
        try:
            import pymupdf
        except ImportError:
            pytest.skip("pymupdf not installed")

        def text_of(path: Path) -> str:
            doc = pymupdf.open(path)
            try:
                return "\n".join(page.get_text() for page in doc)
            finally:
                doc.close()

        es_text, en_text = text_of(es_pdf), text_of(en_pdf)
        probe_en = "Where a driver's hour is worth most"
        probe_es = "Dónde vale más la hora de un conductor"
        assert probe_en in en_text, "English figure suptitle missing from the English report"
        assert probe_es in es_text, "Spanish figure suptitle missing from the Spanish report"
        assert probe_en not in es_text, "English figure title leaked into the Spanish report"
        assert probe_es not in en_text, "Spanish figure title leaked into the English report"


class TestReadme:
    def test_readme_is_bilingual(self) -> None:
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        assert "Español" in text
        assert "English" in text

    def test_readme_quotes_the_real_headline_numbers(self) -> None:
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        assert "95,572,345" in text or "95.572.345" in text, "real trip count missing"
        assert "LaGuardia" in text and "JFK" in text, "real zone leaders missing"

    def test_readme_documents_the_synthetic_correction(self) -> None:
        """The migration must be explained, not quietly rewritten."""
        text = (ROOT / "README.md").read_text(encoding="utf-8").lower()
        assert "synthetic" in text, "the synthetic-to-real migration must be documented"
        assert "elmhurst" in text or "rank 115" in text or "puesto **115**" in text, (
            "the zone-82 mislabelling must be documented"
        )

    def test_readme_declares_its_limitations(self) -> None:
        text = (ROOT / "README.md").read_text(encoding="utf-8").lower()
        for caveat in ("no driver identifiers", "sin identificadores de conductor"):
            if caveat in text:
                break
        else:
            pytest.fail("the Markov estimator caveat must be stated")
