# =============================================================================
#  NYC TLC Mobility Intelligence -- real-data analytics platform
# =============================================================================
#  Every target is thin on purpose: the real logic lives in `src/` so that the
#  same pipeline is reproducible from `run_pipeline.py` on Windows, from this
#  Makefile on POSIX, or from CI.
#
#  Quick start
#  -----------
#      make all            # download -> pipeline -> excel -> bi -> latex -> test
#      make download-real-data
#      make run-pipeline
#      make build-excel
#      make build-bi
#      make build-latex-report
#      make test
#      make verify
# =============================================================================

PYTHON      ?= python
SCOPE       ?= sample
YEAR        ?= 2025
PY          := $(PYTHON) -m
export PYTHONPATH := $(CURDIR)

.DEFAULT_GOAL := help
.PHONY: help all setup download-real-data run-pipeline build-excel build-bi \
        build-latex-report test verify clean clean-all lint

help:  ## Show this help
	@echo "NYC TLC Mobility Intelligence -- available targets"
	@echo ""
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2}'
	@echo ""

setup:  ## Install/refresh the Python dependencies
	$(PYTHON) -m pip install --upgrade -r requirements.txt

download-real-data:  ## Download real NYC TLC Parquet + zones + Open-Meteo weather
	$(PY) src.real_data_downloader --scope $(SCOPE) --year $(YEAR)

run-pipeline:  ## Ingest, clean, engineer features, build marts + DuckDB warehouse
	$(PY) src.main --skip-download --scope $(SCOPE) --year $(YEAR)

build-excel:  ## Rebuild every Excel model from the real marts
	$(PY) excel_models.build_excel_model
	$(PY) excel_models.build_analytics_excel

build-bi:  ## Generate Apache Superset, Tableau and Power BI artefacts
	$(PY) bi_analytics.build_bi_assets

build-latex-report:  ## Generate vector charts and compile both PDF reports
	$(PY) reports.generate_report --lang both

test:  ## Run the pytest suite
	$(PYTHON) -m pytest tests -q

verify:  ## Check the Definition of Done end to end
	$(PY) run_pipeline.py verify

all: download-real-data run-pipeline build-excel build-bi build-latex-report test verify  ## Full end-to-end build
	@echo ""
	@echo "BUILD COMPLETE -- see reports/ and data/processed/marts/"

clean:  ## Remove generated reports, marts and caches (keeps the raw lake)
	rm -rf reports/assets/*.pdf reports/assets/*.png
	rm -rf data/processed/marts data/processed/*.parquet
	rm -rf data/warehouse/*.duckdb
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	find . -type d -name .pytest_cache -prune -exec rm -rf {} +

clean-all: clean  ## Also delete the downloaded raw lake (forces a re-download)
	rm -rf data/raw/*.parquet data/raw/weather data/lookup_tables/*.geojson

lint:  ## Static check of the source tree
	$(PY) compileall -q src excel_models bi_analytics reports
