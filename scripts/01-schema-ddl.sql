-- =============================================================================
-- PROJECT     : NYC TLC Mobility Intelligence
--               Driver unit economics, spatial deadhead risk and
--               weather-driven demand elasticity in New York City
-- SCRIPT      : 01-schema-ddl.sql -- star-schema DDL (SQL Server compatibility
--               layer for the real NYC TLC open-data estate)
-- VERSION     : 2.0.0
-- ENGINE      : Microsoft SQL Server 2019 or later (T-SQL)
-- TARGET DB   : TLC_Data
--
-- DATA SOURCE (the real estate, not the retired synthetic one)
--   * NYC TLC Yellow Taxi Trip Records  : yellow_tripdata_2025-{01,04,07,10}.parquet
--   * NYC TLC High Volume FHV Records   : fhvhv_tripdata_2025-{01,04,07,10}.parquet
--     (hvfhv_license_num HV0002=Juno, HV0003=Uber, HV0004=Via, HV0005=Lyft)
--   * NYC TLC Taxi Zone Lookup          : taxi_zone_lookup.csv
--     (263 real zones + 264=Unknown + 265=Outside NYC sentinels)
--   * Open-Meteo ERA5 archive           : hourly Central Park observations
--     (40.7829 N, -73.9654 W), America/New_York local time
--
-- ANALYSIS WINDOW
--   Four representative months of 2025 -- January, April, July and October --
--   one per meteorological season. The published calendar guard is
--   2024-12-30 00:00 .. 2025-11-03 00:00; a handful of stray timestamps
--   outside that guard are rejected by the load procedure (rule
--   'timestamp_outside_window'), so the observed range is
--   2024-12-31 20:47:55 .. 2025-11-01 02:01:47.
--
-- SEMANTICS THAT THIS SCHEMA ENCODES (and the retired scripts got wrong)
--   1. driver_pay is the TOTAL driver compensation and ALREADY INCLUDES TIPS.
--      Tips must never be added to it a second time.
--   2. Yellow driver pay = fare_amount + extra + tip_amount at ingest;
--      mta_tax, improvement_surcharge, congestion_surcharge,
--      cbd_congestion_fee, Airport_fee and tolls_amount are pass-throughs and
--      are NOT driver compensation. In the canonical model they are already
--      folded into base_passenger_fare / congestion_surcharge / airport_fee /
--      tolls / cbd_congestion_fee, and driver_pay is published directly.
--   3. take_rate exists for HVFHV only. It is NULL for yellow -- never 0 --
--      because a street-hail medallion has no platform to take a cut.
--   4. pickup_dow is 0 = MONDAY (ISO based), NOT T-SQL DATEPART(WEEKDAY).
--      Every derivation in this project corrects for @@DATEFIRST explicitly.
--   5. Zones 264 (Unknown) and 265 (Outside NYC) are RETAINED in volume totals
--      but excluded from every ranking and zone-level analytic.
--   6. EWR (location_id 1, borough 'EWR') is a legitimate TLC zone in New
--      Jersey: it stays in the data, it is excluded from "five borough" ranks.
--
-- RUN ORDER  : 01-schema-ddl.sql -> 02-data-transformation.sql -> 03-*.sql
-- =============================================================================

SET NOCOUNT ON;
SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

-- =============================================================================
-- SECTION 0 : DATABASE
-- =============================================================================

USE master;
GO

-- Guarded CREATE DATABASE. Dynamic SQL is used because CREATE DATABASE is not
-- a batch-transparent statement and cannot be composed inside an IF block.
IF DB_ID(N'TLC_Data') IS NULL
BEGIN
    EXEC (N'CREATE DATABASE TLC_Data COLLATE SQL_Latin1_General_CP1_CI_AS;');
    PRINT 'Database TLC_Data created.';
END
ELSE
BEGIN
    PRINT 'Database TLC_Data already exists -- reusing it.';
END
GO

USE TLC_Data;
GO

-- =============================================================================
-- SECTION 1 : IDEMPOTENT DROP GUARDS (dependency order: children first)
-- =============================================================================
-- NOTE: this script owns only the version 2.0.0 objects below. Objects of the
-- retired synthetic model are not referenced here at all; drop them by hand if
-- the database predates this version and they are still present (they are not a
-- dependency of anything in this schema, so their absence or presence is
-- irrelevant to the load).
-- =============================================================================

DROP TABLE IF EXISTS dbo.fact_zone_score;
DROP TABLE IF EXISTS dbo.fact_platform_daily;
DROP TABLE IF EXISTS dbo.fact_zone_dow_hour;
DROP TABLE IF EXISTS dbo.fact_zone_hour;
DROP TABLE IF EXISTS dbo.fact_trips;
DROP TABLE IF EXISTS dbo.stg_trips;
DROP TABLE IF EXISTS dbo.dim_weather;
DROP TABLE IF EXISTS dbo.dim_platform;
DROP TABLE IF EXISTS dbo.dim_hour;
DROP TABLE IF EXISTS dbo.dim_date;
DROP TABLE IF EXISTS dbo.dim_zone;
GO

-- =============================================================================
-- SECTION 2 : DIMENSIONS
-- =============================================================================

-- -----------------------------------------------------------------------------
-- dim_zone -- the 263 official TLC taxi zones plus the two administrative
-- sentinels (264 = Unknown, 265 = Outside NYC) and EWR (zone 1, New Jersey).
-- Key domain is 1..265 and is enforced here, not assumed downstream.
-- -----------------------------------------------------------------------------
CREATE TABLE dbo.dim_zone (
    location_id     SMALLINT      NOT NULL,
    zone            VARCHAR(60)   NOT NULL,
    borough         VARCHAR(20)   NOT NULL,
    service_zone    VARCHAR(20)   NOT NULL,
    is_airport      BIT           NOT NULL CONSTRAINT DF_dim_zone_is_airport   DEFAULT (0),
    is_manhattan    BIT           NOT NULL CONSTRAINT DF_dim_zone_is_manhattan DEFAULT (0),

    CONSTRAINT PK_dim_zone PRIMARY KEY CLUSTERED (location_id),
    -- Mirrors QualityRules.min_zone_id / max_zone_id in src/config.py.
    CONSTRAINT CK_dim_zone_location_id CHECK (location_id BETWEEN 1 AND 265)
);
GO

-- -----------------------------------------------------------------------------
-- dim_date -- one row per calendar day of the analysis window.
-- dow_sun0 follows T-SQL's own 0 = Sunday convention (informational only: all
-- analytics use iso_dow or fact_trips.pickup_dow, which is 0 = Monday).
-- -----------------------------------------------------------------------------
CREATE TABLE dbo.dim_date (
    date_key        DATE          NOT NULL,
    [year]          SMALLINT      NOT NULL,
    [month]         TINYINT       NOT NULL,
    iso_dow         TINYINT       NOT NULL,   -- 1 = Monday .. 7 = Sunday
    dow_sun0        TINYINT       NOT NULL,   -- 0 = Sunday .. 6 = Saturday
    day_name        VARCHAR(9)    NOT NULL,
    month_name      VARCHAR(9)    NOT NULL,
    iso_week        TINYINT       NOT NULL,   -- ISO-8601 week number
    [quarter]       TINYINT       NOT NULL,
    is_weekend      BIT           NOT NULL CONSTRAINT DF_dim_date_is_weekend DEFAULT (0),

    CONSTRAINT PK_dim_date PRIMARY KEY CLUSTERED (date_key),
    CONSTRAINT CK_dim_date_month   CHECK ([month]   BETWEEN 1 AND 12),
    CONSTRAINT CK_dim_date_iso_dow CHECK (iso_dow   BETWEEN 1 AND 7),
    CONSTRAINT CK_dim_date_dow     CHECK (dow_sun0  BETWEEN 0 AND 6),
    CONSTRAINT CK_dim_date_week    CHECK (iso_week  BETWEEN 1 AND 53),
    CONSTRAINT CK_dim_date_quarter CHECK ([quarter] BETWEEN 1 AND 4)
);
GO

-- -----------------------------------------------------------------------------
-- dim_hour -- the 24 hours of the day with the operational time slot used by
-- every demand chart. The slot boundaries are the ones the Python pipeline
-- applies in src/feature_engineering.py::TIME_SLOT_SQL.
-- -----------------------------------------------------------------------------
CREATE TABLE dbo.dim_hour (
    hour_of_day     TINYINT       NOT NULL,
    time_slot       VARCHAR(20)   NOT NULL,
    is_peak         BIT           NOT NULL CONSTRAINT DF_dim_hour_is_peak DEFAULT (0),

    CONSTRAINT PK_dim_hour PRIMARY KEY CLUSTERED (hour_of_day),
    CONSTRAINT CK_dim_hour_hour CHECK (hour_of_day BETWEEN 0 AND 23)
);
GO

-- -----------------------------------------------------------------------------
-- dim_platform -- the booked platform and the service family it belongs to.
-- Yellow Medallion is a street-hail service without a platform take-rate.
-- -----------------------------------------------------------------------------
CREATE TABLE dbo.dim_platform (
    platform        VARCHAR(24)   NOT NULL,
    service_type    VARCHAR(6)    NOT NULL,

    CONSTRAINT PK_dim_platform PRIMARY KEY CLUSTERED (platform),
    CONSTRAINT CK_dim_platform_service CHECK (service_type IN ('yellow', 'hvfhv'))
);
GO

-- -----------------------------------------------------------------------------
-- dim_weather -- hourly ERA5 reanalysis for Central Park (Open-Meteo archive).
-- Grain: one row per (weather_date, weather_hour) in America/New_York local
-- time, which is the clock the TLC timestamps use, so the join to a trip is an
-- exact equality on (pickup_date, pickup_hour).
--
-- The 11 requested ERA5 variables are temperature_2m, apparent_temperature,
-- relative_humidity_2m, precipitation, rain, snowfall, snow_depth, weather_code,
-- cloud_cover, wind_speed_10m and wind_gusts_10m; the analytical flags derived
-- from them are is_precipitating, is_raining, is_snowing, is_heavy_rain,
-- is_freezing, is_high_wind, is_adverse, weather_regime and weather_severity.
-- -----------------------------------------------------------------------------
CREATE TABLE dbo.dim_weather (
    weather_date            DATE           NOT NULL,
    weather_hour            TINYINT        NOT NULL,

    -- 11 raw ERA5 variables -------------------------------------------------
    temperature_2m          FLOAT          NULL,   -- degrees Celsius
    apparent_temperature    FLOAT          NULL,   -- degrees Celsius
    relative_humidity_2m    FLOAT          NULL,   -- percent
    precipitation           FLOAT          NULL,   -- mm in the hour
    rain                    FLOAT          NULL,   -- mm in the hour
    snowfall                FLOAT          NULL,   -- cm in the hour
    snow_depth              FLOAT          NULL,   -- metres on the ground
    weather_code            SMALLINT       NULL,   -- WMO 4677 code
    cloud_cover             FLOAT          NULL,   -- percent
    wind_speed_10m          FLOAT          NULL,   -- mph
    wind_gusts_10m          FLOAT          NULL,   -- mph

    -- derived flags --------------------------------------------------------
    weather_dow             TINYINT        NULL,   -- 0 = Monday .. 6 = Sunday
    is_precipitating        TINYINT        NULL,   -- precipitation > 0
    is_raining              TINYINT        NULL,   -- rain > 0
    is_snowing              TINYINT        NULL,   -- snowfall > 0
    is_heavy_rain           TINYINT        NULL,   -- precipitation >= 2.5 mm/h
    is_freezing             TINYINT        NULL,   -- temperature <= 0 C
    is_high_wind            TINYINT        NULL,   -- wind speed >= 20 mph
    is_adverse              TINYINT        NULL,   -- precipitating OR freezing OR high wind
    weather_regime          VARCHAR(40)    NULL,   -- WMO code mapped to a readable regime
    weather_severity        FLOAT          NULL,   -- composite 0..1+ severity index

    CONSTRAINT PK_dim_weather PRIMARY KEY CLUSTERED (weather_date, weather_hour),
    CONSTRAINT CK_dim_weather_hour CHECK (weather_hour BETWEEN 0 AND 23),
    CONSTRAINT CK_dim_weather_dow  CHECK (weather_dow IS NULL OR weather_dow BETWEEN 0 AND 6)
);
GO

-- =============================================================================
-- SECTION 3 : STAGING BUFFER
-- =============================================================================

-- -----------------------------------------------------------------------------
-- stg_trips -- landing buffer for the cleaned canonical export of the Python
-- pipeline (data/processed/trips_features.parquet projected to the 29 canonical
-- columns). Deliberately a HEAP with no keys, no CHECKs and no indexes: the
-- only thing that ever touches it is a minimally logged bulk load followed by
-- exactly one scan in dbo.usp_load_tlc_warehouse, where every rejection rule is
-- applied. Constraints live on fact_trips, never here, so a rejected record can
-- land in staging without raising.
--
-- Load pattern (executed by the ingestion step, outside this script):
--   BULK INSERT dbo.stg_trips
--   FROM 'C:\...\canonical_trips.csv'
--   WITH (FIELDTERMINATOR = '\t', ROWTERMINATOR = '0x0a', TABLOCK, MAXERRORS = 0);
-- -----------------------------------------------------------------------------
CREATE TABLE dbo.stg_trips (
    service_type            VARCHAR(6)     NULL,
    hvfhv_license_num       VARCHAR(10)    NULL,
    platform                VARCHAR(24)    NULL,
    request_datetime        DATETIME2(0)   NULL,
    on_scene_datetime       DATETIME2(0)   NULL,
    pickup_datetime         DATETIME2(0)   NULL,
    dropoff_datetime        DATETIME2(0)   NULL,
    pu_location_id          SMALLINT       NULL,
    do_location_id          SMALLINT       NULL,
    trip_miles              FLOAT          NULL,
    trip_time_mins          FLOAT          NULL,
    base_passenger_fare     DECIMAL(12,2)  NULL,
    tolls                   DECIMAL(12,2)  NULL,
    bcf                     DECIMAL(12,2)  NULL,
    sales_tax               DECIMAL(12,2)  NULL,
    congestion_surcharge    DECIMAL(12,2)  NULL,
    airport_fee             DECIMAL(12,2)  NULL,
    tips                    DECIMAL(12,2)  NULL,
    driver_pay              DECIMAL(12,2)  NULL,
    cbd_congestion_fee      DECIMAL(12,2)  NULL,
    total_amount            DECIMAL(12,2)  NULL,
    shared_request_flag     VARCHAR(1)     NULL,
    shared_match_flag       VARCHAR(1)     NULL,
    wav_request_flag        VARCHAR(1)     NULL,
    wav_match_flag          VARCHAR(1)     NULL,
    access_a_ride_flag      VARCHAR(1)     NULL,
    passenger_count         TINYINT        NULL,
    payment_type            TINYINT        NULL,
    source_file             VARCHAR(80)    NULL
);
GO

-- =============================================================================
-- SECTION 4 : TRIP-LEVEL FACT
-- =============================================================================

-- -----------------------------------------------------------------------------
-- fact_trips -- grain: one cleaned trip (yellow medallion or HVFHV).
--
-- TYPE POLICY
--   * Monetary fields are DECIMAL(12,2): the TLC publishes cents, so a decimal
--     type stores them exactly and SUM() does not accumulate binary noise
--     across 95.6 M rows (the float SUM in the Python run drifts by about one
--     cent on the 3.08 bn USD passenger-spend total).
--   * Distances, durations and every derived ratio are FLOAT (IEEE double), the
--     same type the DuckDB/Python pipeline uses, so the T-SQL arithmetic is the
--     same arithmetic rather than an approximation of it.
--
-- DERIVED COLUMNS are materialised here (not computed at query time) so that
-- the fact table is the single definition every aggregate and every KPI query
-- reads: speed_mph, is_unknown_zone, the temporal spine (pickup_hour ..
-- time_slot), the financial ratios (revenue_per_min .. take_rate) and the
-- weather context joined from dim_weather.
-- -----------------------------------------------------------------------------
CREATE TABLE dbo.fact_trips (
    -- surrogate key -------------------------------------------------------
    trip_key                BIGINT         IDENTITY(1,1) NOT NULL,

    -- 29 canonical columns ------------------------------------------------
    service_type            VARCHAR(6)     NOT NULL,
    hvfhv_license_num       VARCHAR(10)    NULL,
    platform                VARCHAR(24)    NOT NULL,
    request_datetime        DATETIME2(0)   NULL,      -- HVFHV only
    on_scene_datetime       DATETIME2(0)   NULL,      -- HVFHV only
    pickup_datetime         DATETIME2(0)   NOT NULL,
    dropoff_datetime        DATETIME2(0)   NOT NULL,
    pu_location_id          SMALLINT       NOT NULL,
    do_location_id          SMALLINT       NOT NULL,
    trip_miles              FLOAT          NOT NULL,
    trip_time_mins          FLOAT          NOT NULL,
    base_passenger_fare     DECIMAL(12,2)  NOT NULL,
    tolls                   DECIMAL(12,2)  NOT NULL CONSTRAINT DF_fact_trips_tolls    DEFAULT (0),
    bcf                     DECIMAL(12,2)  NOT NULL CONSTRAINT DF_fact_trips_bcf      DEFAULT (0),
    sales_tax               DECIMAL(12,2)  NOT NULL CONSTRAINT DF_fact_trips_sales    DEFAULT (0),
    congestion_surcharge    DECIMAL(12,2)  NULL,
    airport_fee             DECIMAL(12,2)  NULL,
    tips                    DECIMAL(12,2)  NULL,      -- nullable in the contract
    driver_pay              DECIMAL(12,2)  NOT NULL,  -- TOTAL pay, already includes tips
    cbd_congestion_fee      DECIMAL(12,2)  NOT NULL CONSTRAINT DF_fact_trips_cbd      DEFAULT (0),
    total_amount            DECIMAL(12,2)  NOT NULL,
    shared_request_flag     VARCHAR(1)     NULL,
    shared_match_flag       VARCHAR(1)     NULL,
    wav_request_flag        VARCHAR(1)     NULL,
    wav_match_flag          VARCHAR(1)     NULL,
    access_a_ride_flag      VARCHAR(1)     NULL,
    passenger_count         TINYINT        NULL,      -- yellow only
    payment_type            TINYINT        NULL,      -- yellow only
    source_file             VARCHAR(80)    NOT NULL,

    -- derived: physical ---------------------------------------------------
    speed_mph               FLOAT          NULL,      -- NULL when trip_miles = 0
    is_unknown_zone         TINYINT        NOT NULL CONSTRAINT DF_fact_trips_unknown_zone DEFAULT (0),

    -- derived: temporal spine --------------------------------------------
    pickup_hour             TINYINT        NOT NULL,
    pickup_dow              TINYINT        NOT NULL,  -- 0 = MONDAY .. 6 = Sunday
    pickup_isodow           TINYINT        NOT NULL,  -- 1 = Monday .. 7 = Sunday
    pickup_month            TINYINT        NOT NULL,
    pickup_year             SMALLINT       NOT NULL,
    pickup_date             DATE           NOT NULL,
    pickup_period           VARCHAR(7)     NOT NULL,  -- 'YYYY-MM'
    day_name                VARCHAR(9)     NOT NULL,

    -- derived: spatial ----------------------------------------------------
    pickup_zone             VARCHAR(60)    NOT NULL,
    pickup_borough          VARCHAR(20)    NOT NULL,
    dropoff_zone            VARCHAR(60)    NOT NULL,
    dropoff_borough         VARCHAR(20)    NOT NULL,

    -- derived: operational flags -----------------------------------------
    time_slot               VARCHAR(20)    NOT NULL,
    is_weekend              TINYINT        NOT NULL CONSTRAINT DF_fact_trips_weekend   DEFAULT (0),
    is_rush_hour            TINYINT        NOT NULL CONSTRAINT DF_fact_trips_rush      DEFAULT (0),
    is_airport_pickup       TINYINT        NOT NULL CONSTRAINT DF_fact_trips_air_pu    DEFAULT (0),
    is_airport_dropoff      TINYINT        NOT NULL CONSTRAINT DF_fact_trips_air_do    DEFAULT (0),
    is_manhattan_pickup     TINYINT        NOT NULL CONSTRAINT DF_fact_trips_manhattan DEFAULT (0),

    -- derived: financial ratios ------------------------------------------
    revenue_per_min         FLOAT          NULL,      -- driver_pay / trip_time_mins
    revenue_per_mile        FLOAT          NULL,      -- driver_pay / trip_miles
    fare_per_mile           FLOAT          NULL,      -- base_passenger_fare / trip_miles
    tip_ratio               FLOAT          NULL,      -- tips / base_passenger_fare
    tip_ratio_total         FLOAT          NULL,      -- tips / total_amount
    platform_gross          DECIMAL(12,2)  NULL,      -- fare + congestion + airport fee
    take_rate               FLOAT          NULL,      -- HVFHV only, NULL for yellow
    approach_minutes        FLOAT          NULL,      -- HVFHV only: pickup - request
    on_scene_wait_minutes   FLOAT          NULL,      -- HVFHV only: pickup - on_scene
    approach_minutes_capped FLOAT          NULL,      -- capped at 60, NULL preserved

    -- derived: weather context (left join on pickup_date + pickup_hour) ---
    precipitation           FLOAT          NULL,      -- mm/h
    snowfall                FLOAT          NULL,
    temperature_2m          FLOAT          NULL,      -- degrees Celsius
    wind_speed_10m          FLOAT          NULL,      -- mph
    is_precipitating        TINYINT        NULL,
    is_adverse              TINYINT        NULL,
    weather_regime          VARCHAR(40)    NULL,

    -- audit ---------------------------------------------------------------
    loaded_at               DATETIME2(3)   NOT NULL CONSTRAINT DF_fact_trips_loaded DEFAULT (SYSUTCDATETIME()),

    CONSTRAINT PK_fact_trips PRIMARY KEY CLUSTERED (trip_key),

    -- referential integrity ----------------------------------------------
    CONSTRAINT FK_fact_trips_pu_zone  FOREIGN KEY (pu_location_id) REFERENCES dbo.dim_zone (location_id),
    CONSTRAINT FK_fact_trips_do_zone  FOREIGN KEY (do_location_id) REFERENCES dbo.dim_zone (location_id),
    CONSTRAINT FK_fact_trips_date     FOREIGN KEY (pickup_date)    REFERENCES dbo.dim_date (date_key),
    CONSTRAINT FK_fact_trips_hour     FOREIGN KEY (pickup_hour)    REFERENCES dbo.dim_hour (hour_of_day),
    CONSTRAINT FK_fact_trips_platform FOREIGN KEY (platform)       REFERENCES dbo.dim_platform (platform),

    -- quality rules mirrored from src/config.py::QualityRules ------------
    CONSTRAINT CK_fact_trips_service_type
        CHECK (service_type IN ('yellow', 'hvfhv')),
    CONSTRAINT CK_fact_trips_pu_location_id
        CHECK (pu_location_id BETWEEN 1 AND 265),
    CONSTRAINT CK_fact_trips_do_location_id
        CHECK (do_location_id BETWEEN 1 AND 265),
    CONSTRAINT CK_fact_trips_trip_miles
        CHECK (trip_miles >= 0 AND trip_miles <= 150),
    CONSTRAINT CK_fact_trips_trip_time_mins
        CHECK (trip_time_mins >= 1 AND trip_time_mins <= 180),
    CONSTRAINT CK_fact_trips_base_passenger_fare
        CHECK (base_passenger_fare >= 0 AND base_passenger_fare <= 2000),
    CONSTRAINT CK_fact_trips_driver_pay
        CHECK (driver_pay >= 0),
    CONSTRAINT CK_fact_trips_total_amount
        CHECK (total_amount >= 0),
    CONSTRAINT CK_fact_trips_tips
        CHECK (tips IS NULL OR tips >= 0),
    -- Pass-through amounts (tolls, bcf, sales_tax, congestion_surcharge,
    -- airport_fee, cbd_congestion_fee) are deliberately NOT sign-constrained:
    -- the TLC publishes fee adjustments, and the real window already contains
    -- three negative cbd_congestion_fee records that survive every rejection
    -- rule. A CHECK there would fail the load on valid data.
    CONSTRAINT CK_fact_trips_timestamps
        CHECK (dropoff_datetime >= pickup_datetime),

    -- domain rules on the derived spine ----------------------------------
    CONSTRAINT CK_fact_trips_pickup_hour
        CHECK (pickup_hour BETWEEN 0 AND 23),
    CONSTRAINT CK_fact_trips_pickup_dow
        CHECK (pickup_dow BETWEEN 0 AND 6),
    CONSTRAINT CK_fact_trips_pickup_isodow
        CHECK (pickup_isodow BETWEEN 1 AND 7),
    CONSTRAINT CK_fact_trips_flags
        CHECK (is_unknown_zone IN (0, 1) AND is_weekend IN (0, 1)
           AND is_rush_hour IN (0, 1) AND is_airport_pickup IN (0, 1)
           AND is_airport_dropoff IN (0, 1) AND is_manhattan_pickup IN (0, 1)),
    -- take_rate is a platform concept: it is present for HVFHV and always NULL
    -- for yellow. It is NULL in two further cases by construction -- a fare base
    -- below USD 5.00, or a ratio outside [-1, 1] -- so the surviving values are
    -- economically possible by definition and can be range-constrained.
    CONSTRAINT CK_fact_trips_take_rate
        CHECK (take_rate IS NULL
               OR (service_type = 'hvfhv' AND take_rate BETWEEN -1.0 AND 1.0))
);
GO

-- =============================================================================
-- SECTION 5 : AGGREGATE FACTS
-- =============================================================================

-- -----------------------------------------------------------------------------
-- fact_zone_hour -- grain: pickup zone x date x hour. The BI workhorse.
-- Restricted to the 263 real zones (264/265 are excluded from zone analytics
-- but remain visible in fact_trips volume totals).
-- -----------------------------------------------------------------------------
CREATE TABLE dbo.fact_zone_hour (
    pu_location_id          SMALLINT       NOT NULL,
    pickup_date             DATE           NOT NULL,
    pickup_hour             TINYINT        NOT NULL,
    pickup_dow              TINYINT        NOT NULL,   -- 0 = Monday
    trips                   BIGINT         NOT NULL,
    driver_pay              FLOAT          NOT NULL,
    tips                    FLOAT          NOT NULL,
    base_fare               FLOAT          NOT NULL,
    trip_minutes            FLOAT          NOT NULL,
    trip_miles              FLOAT          NOT NULL,
    avg_speed_mph           FLOAT          NULL,
    avg_take_rate           FLOAT          NULL,       -- NULL for yellow-only cells
    avg_revenue_per_min     FLOAT          NULL,
    avg_precipitation       FLOAT          NULL,
    any_precipitation       TINYINT        NULL,

    CONSTRAINT PK_fact_zone_hour PRIMARY KEY CLUSTERED (pu_location_id, pickup_date, pickup_hour),
    CONSTRAINT FK_fact_zone_hour_zone FOREIGN KEY (pu_location_id) REFERENCES dbo.dim_zone (location_id),
    CONSTRAINT FK_fact_zone_hour_date FOREIGN KEY (pickup_date)    REFERENCES dbo.dim_date (date_key),
    CONSTRAINT FK_fact_zone_hour_hour FOREIGN KEY (pickup_hour)    REFERENCES dbo.dim_hour (hour_of_day),
    CONSTRAINT CK_fact_zone_hour_pu   CHECK (pu_location_id BETWEEN 1 AND 263),
    CONSTRAINT CK_fact_zone_hour_hour CHECK (pickup_hour BETWEEN 0 AND 23),
    CONSTRAINT CK_fact_zone_hour_dow  CHECK (pickup_dow BETWEEN 0 AND 6),
    CONSTRAINT CK_fact_zone_hour_trips CHECK (trips > 0)
);
GO

-- -----------------------------------------------------------------------------
-- fact_zone_dow_hour -- grain: pickup zone x day-of-week x hour. Seasonal
-- shape of demand per zone, independent of the calendar.
-- -----------------------------------------------------------------------------
CREATE TABLE dbo.fact_zone_dow_hour (
    pu_location_id          SMALLINT       NOT NULL,
    pickup_dow              TINYINT        NOT NULL,   -- 0 = Monday
    pickup_hour             TINYINT        NOT NULL,
    trips                   BIGINT         NOT NULL,
    driver_pay              FLOAT          NOT NULL,
    avg_speed_mph           FLOAT          NULL,
    avg_revenue_per_min     FLOAT          NULL,
    avg_trip_mins           FLOAT          NULL,

    CONSTRAINT PK_fact_zone_dow_hour PRIMARY KEY CLUSTERED (pu_location_id, pickup_dow, pickup_hour),
    CONSTRAINT FK_fact_zone_dow_hour_zone FOREIGN KEY (pu_location_id) REFERENCES dbo.dim_zone (location_id),
    CONSTRAINT FK_fact_zone_dow_hour_hour FOREIGN KEY (pickup_hour)    REFERENCES dbo.dim_hour (hour_of_day),
    CONSTRAINT CK_fact_zone_dow_hour_pu   CHECK (pu_location_id BETWEEN 1 AND 263),
    CONSTRAINT CK_fact_zone_dow_hour_dow  CHECK (pickup_dow BETWEEN 0 AND 6),
    CONSTRAINT CK_fact_zone_dow_hour_trips CHECK (trips > 0)
);
GO

-- -----------------------------------------------------------------------------
-- fact_platform_daily -- grain: platform x date. Platform economics over time.
-- Clustered on (pickup_date, platform) because every consumer reads a date
-- range; the platform-first access path is served by the nonclustered index in
-- Section 6 (index 4).
-- -----------------------------------------------------------------------------
CREATE TABLE dbo.fact_platform_daily (
    platform                VARCHAR(24)    NOT NULL,
    service_type            VARCHAR(6)     NOT NULL,
    pickup_date             DATE           NOT NULL,
    trips                   BIGINT         NOT NULL,
    driver_pay              FLOAT          NOT NULL,
    tips                    FLOAT          NOT NULL,
    base_fare               FLOAT          NOT NULL,
    avg_take_rate           FLOAT          NULL,       -- NULL for the yellow medallion
    avg_revenue_per_min     FLOAT          NULL,
    avg_approach_minutes    FLOAT          NULL,       -- NULL for the yellow medallion

    CONSTRAINT PK_fact_platform_daily PRIMARY KEY CLUSTERED (pickup_date, platform),
    CONSTRAINT FK_fact_platform_daily_platform FOREIGN KEY (platform)    REFERENCES dbo.dim_platform (platform),
    CONSTRAINT FK_fact_platform_daily_date     FOREIGN KEY (pickup_date) REFERENCES dbo.dim_date (date_key),
    CONSTRAINT CK_fact_platform_daily_service  CHECK (service_type IN ('yellow', 'hvfhv')),
    CONSTRAINT CK_fact_platform_daily_trips    CHECK (trips > 0)
);
GO

-- -----------------------------------------------------------------------------
-- fact_zone_score -- grain: one row per pickup zone (1..263). The ranked
-- composite score S_z, rebuilt from fact_trips by the load procedure:
--
--   earnings_per_working_min = (base_pay_total + tips_total)
--                              / (trip_minutes_total + expected_deadhead_mins * total_trips)
--   composite_score          = 0.55 * norm(earnings_per_working_min)
--                            + 0.20 * norm(avg_tip_ratio)
--                            + 0.25 * norm(demand_density_factor)
--
-- expected_deadhead_mins is the MEASURED median HVFHV approach time per zone
-- (pickup_datetime - request_datetime), not a modelled Poisson wait.
-- -----------------------------------------------------------------------------
CREATE TABLE dbo.fact_zone_score (
    pu_location_id          SMALLINT       NOT NULL,
    zone                    VARCHAR(60)    NOT NULL,
    borough                 VARCHAR(20)    NOT NULL,
    total_trips             BIGINT         NOT NULL,
    driver_pay_total        FLOAT          NOT NULL,
    tips_total              FLOAT          NOT NULL,
    trip_minutes_total      FLOAT          NOT NULL,
    trip_miles_total        FLOAT          NOT NULL,
    avg_driver_pay          FLOAT          NULL,
    avg_fare                FLOAT          NULL,
    avg_revenue_per_min     FLOAT          NULL,
    avg_revenue_per_mile    FLOAT          NULL,
    avg_tip_ratio           FLOAT          NULL,
    avg_speed_mph           FLOAT          NULL,
    median_duration_mins    FLOAT          NULL,
    p75_fare                FLOAT          NULL,
    std_revenue_per_min     FLOAT          NULL,
    expected_deadhead_mins  FLOAT          NULL,
    p_no_trip_within_10min  FLOAT          NULL,
    p90_approach_mins       FLOAT          NULL,
    pickups_per_hour        FLOAT          NULL,
    wait_rank               INT            NULL,
    base_pay_total          FLOAT          NOT NULL,
    demand_density_factor   FLOAT          NOT NULL,
    earnings_per_working_min  FLOAT        NULL,
    earnings_per_working_hour FLOAT        NULL,
    composite_score         FLOAT          NOT NULL,
    zone_rank               INT            NOT NULL,
    is_nyc_zone             BIT            NOT NULL,
    eligible_for_ranking    BIT            NOT NULL,
    rank_eligible           INT            NULL,

    CONSTRAINT PK_fact_zone_score PRIMARY KEY CLUSTERED (pu_location_id),
    CONSTRAINT FK_fact_zone_score_zone FOREIGN KEY (pu_location_id) REFERENCES dbo.dim_zone (location_id),
    CONSTRAINT CK_fact_zone_score_pu   CHECK (pu_location_id BETWEEN 1 AND 263),
    CONSTRAINT CK_fact_zone_score_trips CHECK (total_trips > 0),
    CONSTRAINT CK_fact_zone_score_rank CHECK (zone_rank >= 1)
);
GO

-- =============================================================================
-- SECTION 6 : NONCLUSTERED INDEXES FOR THE REAL ACCESS PATTERNS
-- =============================================================================

-- 1) Time-slice scans across ALL zones for one or more days (daily demand,
--    heatmap, weather regression). The clustered PK is zone-first, so a
--    date-range predicate would otherwise scan every zone before filtering.
CREATE NONCLUSTERED INDEX IX_fact_zone_hour_date_zone_hour
    ON dbo.fact_zone_hour (pickup_date, pu_location_id, pickup_hour)
    INCLUDE (pickup_dow, trips, driver_pay, tips, trip_minutes, avg_revenue_per_min, avg_speed_mph)
    WITH (FILLFACTOR = 90, DATA_COMPRESSION = PAGE);
GO

-- 2) Time-series analytics on the trip grain: "trips in window X by hour".
--    Covers the KPI block, service comparison and every temporal roll-up
--    without touching the 68-column row.
CREATE NONCLUSTERED INDEX IX_fact_trips_date_hour
    ON dbo.fact_trips (pickup_date, pickup_hour)
    INCLUDE (service_type, platform, driver_pay, tips, base_passenger_fare, trip_time_mins, trip_miles, speed_mph)
    WITH (FILLFACTOR = 90, DATA_COMPRESSION = PAGE);
GO

-- 3) Zone-level analytics: Pareto concentration, zone scoring and deadhead risk
--    all filter or group by pu_location_id and read the financial ratios.
CREATE NONCLUSTERED INDEX IX_fact_trips_pu_location_id
    ON dbo.fact_trips (pu_location_id)
    INCLUDE (service_type, driver_pay, tips, trip_time_mins, trip_miles, speed_mph, revenue_per_min, take_rate, approach_minutes)
    WITH (FILLFACTOR = 90, DATA_COMPRESSION = PAGE);
GO

-- 4) Platform time series (platform economics, take-rate trend). The clustered
--    PK is date-first, so "one platform over the whole window" needs this
--    complementary order.
CREATE NONCLUSTERED INDEX IX_fact_platform_daily_platform_date
    ON dbo.fact_platform_daily (platform, pickup_date)
    INCLUDE (service_type, trips, driver_pay, tips, base_fare, avg_take_rate)
    WITH (FILLFACTOR = 90, DATA_COMPRESSION = PAGE);
GO

-- =============================================================================
-- SECTION 7 : POST-CREATE VERIFICATION
-- =============================================================================

SELECT  t.name                          AS table_name,
        p.rows                          AS row_count,
        COUNT(c.column_id)              AS column_count
FROM        sys.tables  AS t
INNER JOIN  sys.partitions AS p ON p.object_id = t.object_id AND p.index_id IN (0, 1)
INNER JOIN  sys.columns AS c    ON c.object_id = t.object_id
WHERE       t.schema_id = SCHEMA_ID(N'dbo')
GROUP BY    t.name, p.rows
ORDER BY    t.name;
GO

PRINT 'Script 01 complete: TLC_Data star schema (version 2.0.0) is ready.';
GO
