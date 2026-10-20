-- =============================================================================
-- PROJECT     : NYC TLC Mobility Intelligence
-- SCRIPT      : 03-business-kpis-analytical-queries.sql
-- VERSION     : 2.0.0
-- ENGINE      : Microsoft SQL Server 2019 or later (T-SQL)
-- TARGET DB   : TLC_Data
--
-- DATA SOURCE : NYC TLC open data, 2025 January / April / July / October
--               (yellow_tripdata_2025-{01,04,07,10},
--                fhvhv_tripdata_2025-{01,04,07,10}), taxi_zone_lookup.csv
--               (1..265) and Open-Meteo ERA5 hourly weather for Central Park.
--
-- These queries read ONLY the star schema built by scripts 01 and 02. Each one
-- is independently runnable, states the business question it answers and names
-- the mart or KPI artefact in data/processed for which it is the SQL Server
-- reproduction.
--
-- CONVENTIONS THAT MAKE THE NUMBERS MATCH THE PYTHON PIPELINE
--   * driver_pay is total compensation and ALREADY INCLUDES tips; no query
--     adds tips to it.
--   * take_rate is NULL for yellow and is never COALESCEd to 0.
--   * pickup_dow is 0 = MONDAY everywhere.
--   * zones 264/265 are excluded from zone-level analytics (1..263) and kept in
--     volume totals; EWR (zone 1) is excluded from the five borough ranking.
--   * money is DECIMAL(12,2) in the schema, so SUM() is exact; every division
--     casts to FLOAT first, which is why the aggregates agree with DuckDB to
--     every digit the reports print.
--   * no SELECT * anywhere: every column is named explicitly.
-- =============================================================================

USE TLC_Data;
GO

SET NOCOUNT ON;
GO

-- =============================================================================
-- QUERY 1 : HEADLINE KPI BLOCK
-- Business question : how large is the market, and how is the passenger's
--                     dollar split between the driver, the platform and taxes?
-- Reproduces        : data/processed/kpi_snapshot.json (headline keys) and the
--                     long-format mart data/processed/marts/kpi_table.csv.
-- =============================================================================
WITH trip_kpi AS (
    SELECT
        COUNT_BIG(*)                                                     AS total_trips,
        CAST(SUM(f.total_amount) AS DECIMAL(38,2))                       AS total_passenger_spend_usd,
        CAST(SUM(f.driver_pay) AS DECIMAL(38,2))                         AS total_driver_pay_usd,
        CAST(SUM(COALESCE(f.tips, 0)) AS DECIMAL(38,2))                  AS total_tips_usd,
        CAST(SUM(f.base_passenger_fare) AS DECIMAL(38,2))                AS total_base_fare_usd,
        CAST(SUM(f.trip_miles) AS FLOAT)                                 AS total_miles,
        CAST(SUM(f.trip_time_mins) AS FLOAT)                             AS total_minutes,
        CAST(AVG(f.base_passenger_fare) AS FLOAT)                        AS avg_fare_usd,
        CAST(AVG(f.driver_pay) AS FLOAT)                                 AS avg_driver_pay_usd,
        CAST(AVG(COALESCE(f.tips, 0)) AS FLOAT)                          AS avg_tip_usd,
        CAST(AVG(f.trip_time_mins) AS FLOAT)                             AS avg_duration_mins,
        CAST(AVG(f.trip_miles) AS FLOAT)                                 AS avg_distance_miles,
        CAST(AVG(f.speed_mph) AS FLOAT)                                  AS avg_speed_mph,
        CAST(AVG(f.revenue_per_min) AS FLOAT)                            AS avg_revenue_per_min_usd,
        CAST(CAST(SUM(COALESCE(f.tips, 0)) AS FLOAT)
             / NULLIF(CAST(SUM(f.base_passenger_fare) AS FLOAT), 0) AS FLOAT)  AS overall_tip_ratio,
        CAST(100.0 * AVG(CAST(f.is_rush_hour AS FLOAT)) AS FLOAT)        AS pct_rush_hour,
        CAST(100.0 * AVG(CAST(f.is_weekend AS FLOAT)) AS FLOAT)          AS pct_weekend,
        CAST(100.0 * AVG(CAST(f.is_airport_pickup AS FLOAT)) AS FLOAT)   AS pct_airport_pickup,
        CAST(100.0 * AVG(CAST(f.is_manhattan_pickup AS FLOAT)) AS FLOAT) AS pct_manhattan_pickup,
        CAST(100.0 * AVG(CAST(f.is_precipitating AS FLOAT)) AS FLOAT)    AS pct_precipitating,
        -- platform_gross = base_passenger_fare + congestion_surcharge + airport_fee
        -- Tolls are a pass-through: driver_pay includes toll reimbursement while the
        -- fare base does not, so tolls are removed from the numerator to keep both
        -- sides of the ratio symmetric. Omitting this produced take-rates of -2.6 on
        -- toll-heavy trips (see src/feature_engineering.py::take_rate).
        CAST(1 - CAST(SUM(CASE WHEN f.service_type = 'hvfhv'
                               THEN f.driver_pay - COALESCE(f.tolls, 0) END) AS FLOAT)
                 / NULLIF(CAST(SUM(CASE WHEN f.service_type = 'hvfhv' THEN f.platform_gross END) AS FLOAT), 0)
            AS FLOAT)                                                    AS hvfhv_take_rate,
        CAST(AVG(f.approach_minutes) AS FLOAT)                           AS avg_approach_minutes,
        COUNT(DISTINCT f.pu_location_id)                                 AS pickup_zones_active,
        CONVERT(VARCHAR(19), MIN(f.pickup_datetime), 120)                AS analysis_window_start,
        CONVERT(VARCHAR(19), MAX(f.dropoff_datetime), 120)               AS analysis_window_end
    FROM dbo.fact_trips AS f
),
zone_kpi AS (
    -- Deadhead-aware economics: only zones eligible for the ranking (five
    -- boroughs, >= 250 trips), as in src/kpis.py::compute_kpi_snapshot.
    SELECT
        CAST(SUM(s.trip_minutes_total
                 + s.expected_deadhead_mins * s.total_trips) AS FLOAT) AS weighted_minutes,
        CAST(SUM(s.base_pay_total + s.tips_total) AS FLOAT)            AS weighted_pay,
        CAST(SUM(s.expected_deadhead_mins * s.total_trips) AS FLOAT)   AS weighted_deadhead_minutes
    FROM dbo.fact_zone_score AS s
    WHERE s.eligible_for_ranking = 1
)
SELECT
    t.total_trips,
    t.total_passenger_spend_usd,
    t.total_driver_pay_usd,
    t.total_tips_usd,
    t.total_base_fare_usd,
    ROUND(t.avg_fare_usd, 2)                                             AS avg_fare_usd,
    ROUND(t.avg_driver_pay_usd, 2)                                       AS avg_driver_pay_usd,
    ROUND(t.avg_tip_usd, 2)                                              AS avg_tip_usd,
    ROUND(t.avg_duration_mins, 2)                                        AS avg_duration_mins,
    ROUND(t.avg_distance_miles, 2)                                       AS avg_distance_miles,
    ROUND(t.avg_speed_mph, 2)                                            AS avg_speed_mph,
    ROUND(t.avg_revenue_per_min_usd, 4)                                  AS avg_revenue_per_min_usd,
    ROUND(t.overall_tip_ratio, 4)                                        AS overall_tip_ratio,
    ROUND(t.pct_rush_hour, 2)                                            AS pct_rush_hour,
    ROUND(t.pct_weekend, 2)                                              AS pct_weekend,
    ROUND(t.pct_airport_pickup, 2)                                       AS pct_airport_pickup,
    ROUND(t.pct_manhattan_pickup, 2)                                     AS pct_manhattan_pickup,
    ROUND(t.pct_precipitating, 2)                                        AS pct_precipitating,
    ROUND(t.hvfhv_take_rate, 4)                                          AS hvfhv_take_rate,
    ROUND(t.avg_approach_minutes, 2)                                     AS avg_approach_minutes,
    -- Deadhead share of working time and the two earnings rates the executive
    -- summary quotes: 17.0 % of a driver's working time is spent approaching.
    ROUND(CAST(z.weighted_deadhead_minutes AS FLOAT)
          / NULLIF(z.weighted_minutes, 0), 4)                            AS deadhead_share_of_working_time,
    ROUND(60.0 * CAST(z.weighted_pay AS FLOAT)
          / NULLIF(z.weighted_minutes, 0), 2)                            AS earnings_per_working_hour_usd,
    ROUND(60.0 * CAST(t.total_driver_pay_usd AS FLOAT)
          / NULLIF(t.total_minutes, 1), 2)                               AS earnings_per_productive_hour_usd,
    ROUND(CAST(t.total_miles AS FLOAT)
          / NULLIF(CAST(t.total_minutes AS FLOAT) / 60.0, 1), 3)         AS miles_per_hour,
    t.pickup_zones_active,
    t.analysis_window_start,
    t.analysis_window_end
FROM trip_kpi AS t
CROSS JOIN zone_kpi AS z;
GO

-- =============================================================================
-- QUERY 2 : SERVICE COMPARISON -- YELLOW MEDALLION vs HIGH-VOLUME FHV
-- Business question : is street hail still economically better for the driver
--                     than app dispatch?
-- Reproduces        : data/processed/marts/service_comparison.csv
-- =============================================================================
SELECT
    f.service_type,
    COUNT_BIG(*)                                                       AS trips,
    CAST(SUM(f.driver_pay) AS FLOAT)                                   AS driver_pay,
    CAST(AVG(f.base_passenger_fare) AS FLOAT)                          AS avg_fare,
    CAST(AVG(f.driver_pay) AS FLOAT)                                   AS avg_driver_pay,
    CAST(AVG(COALESCE(f.tips, 0)) AS FLOAT)                            AS avg_tip,
    CAST(AVG(f.tip_ratio) AS FLOAT)                                    AS avg_tip_ratio,
    CAST(AVG(f.trip_time_mins) AS FLOAT)                               AS avg_duration_mins,
    CAST(AVG(f.trip_miles) AS FLOAT)                                   AS avg_distance_miles,
    CAST(AVG(f.speed_mph) AS FLOAT)                                    AS avg_speed_mph,
    CAST(AVG(f.revenue_per_min) AS FLOAT)                              AS avg_revenue_per_min,
    CAST(AVG(f.revenue_per_min) * 60 AS FLOAT)                         AS implied_hourly_usd,
    CAST(AVG(CAST(f.is_rush_hour AS FLOAT)) AS FLOAT)                  AS pct_rush_hour,
    CAST(AVG(CAST(f.is_weekend AS FLOAT)) AS FLOAT)                    AS pct_weekend,
    CAST(AVG(CAST(f.is_airport_pickup AS FLOAT)) AS FLOAT)             AS pct_airport,
    CAST(AVG(CAST(f.is_manhattan_pickup AS FLOAT)) AS FLOAT)           AS pct_manhattan
FROM dbo.fact_trips AS f
GROUP BY f.service_type
ORDER BY trips DESC;
GO

-- =============================================================================
-- QUERY 3 : PLATFORM ECONOMICS WITH TAKE-RATE
-- Business question : how much of the gross booking does each platform retain,
--                     and what does the driver actually keep per minute?
-- Reproduces        : data/processed/marts/platform_economics.csv
-- Note              : take_rate is NULL for Yellow Medallion -- a street-hail
--                     medallion has no platform to take a cut. It is NOT 0.
-- =============================================================================
SELECT
    f.platform,
    f.service_type,
    COUNT_BIG(*)                                                     AS trips,
    CAST(SUM(f.base_passenger_fare) AS FLOAT)                        AS base_fare,
    CAST(SUM(COALESCE(f.tips, 0)) AS FLOAT)                          AS tips,
    CAST(SUM(f.driver_pay) AS FLOAT)                                 AS driver_pay,
    CAST(SUM(f.platform_gross) AS FLOAT)                             AS platform_gross,
    CAST(CASE WHEN f.service_type = 'hvfhv'
              -- Tolls are pass-through on both sides of the ratio (see Query 1).
              THEN 1 - CAST(SUM(f.driver_pay - COALESCE(f.tolls, 0)) AS FLOAT)
                       / NULLIF(CAST(SUM(f.platform_gross) AS FLOAT), 0)
         END AS FLOAT)                                               AS take_rate,
    CAST(AVG(f.revenue_per_min) AS FLOAT)                            AS avg_revenue_per_min,
    CAST(AVG(f.revenue_per_min) * 60 AS FLOAT)                       AS implied_hourly_usd,
    CAST(AVG(f.trip_time_mins) AS FLOAT)                             AS avg_duration_mins,
    CAST(AVG(f.trip_miles) AS FLOAT)                                 AS avg_distance_miles,
    CAST(AVG(f.tip_ratio) AS FLOAT)                                  AS avg_tip_ratio,
    CAST(AVG(f.approach_minutes) AS FLOAT)                           AS avg_approach_minutes
FROM dbo.fact_trips AS f
GROUP BY f.platform, f.service_type
ORDER BY trips DESC;
GO

-- =============================================================================
-- QUERY 4 : ZONE RANKING BY THE COMPOSITE SCORE S_z (FIVE BOROUGHS ONLY)
-- Business question : where should a driver start the shift to maximise dollars
--                     per WORKING minute, after paying the deadhead?
-- Reproduces        : data/processed/marts/zone_scores.csv (rank_eligible)
-- Excludes          : zones 264/265 (sentinels) and zone 1 EWR (New Jersey):
--                     a valid TLC zone, but not a five-borough neighbourhood.
-- =============================================================================
WITH ranked AS (
    SELECT
        s.pu_location_id,
        z.zone,
        z.borough,
        s.total_trips,
        s.driver_pay_total,
        s.tips_total,
        s.expected_deadhead_mins,
        s.earnings_per_working_min,
        s.earnings_per_working_hour,
        s.avg_tip_ratio,
        s.demand_density_factor,
        s.composite_score,
        DENSE_RANK() OVER (ORDER BY s.composite_score DESC)              AS score_dense_rank,
        RANK()       OVER (ORDER BY s.earnings_per_working_hour DESC)    AS earnings_rank,
        RANK()       OVER (ORDER BY s.total_trips DESC)                  AS volume_rank
    FROM dbo.fact_zone_score AS s
    INNER JOIN dbo.dim_zone AS z ON z.location_id = s.pu_location_id
    WHERE s.eligible_for_ranking = 1
      AND z.borough IN ('Manhattan', 'Brooklyn', 'Queens', 'Bronx', 'Staten Island')
)
SELECT TOP (20)
    score_dense_rank,
    pu_location_id,
    zone,
    borough,
    total_trips,
    ROUND(driver_pay_total, 2)                                           AS driver_pay_total,
    ROUND(earnings_per_working_min, 4)                                   AS earnings_per_working_min,
    ROUND(earnings_per_working_hour, 2)                                  AS earnings_per_working_hour,
    ROUND(expected_deadhead_mins, 2)                                     AS expected_deadhead_mins,
    ROUND(avg_tip_ratio, 4)                                              AS avg_tip_ratio,
    ROUND(demand_density_factor, 4)                                      AS demand_density_factor,
    ROUND(composite_score, 6)                                            AS composite_score,
    earnings_rank,
    volume_rank
FROM ranked
ORDER BY composite_score DESC;
GO

-- =============================================================================
-- QUERY 5 : DEADHEAD RISK BY ZONE (NTILE(10) DECILES OF EXPECTED WAIT)
-- Business question : where does a driver risk the longest empty run to the
--                     next passenger?
-- Reproduces        : data/processed/marts/zone_deadhead_risk.csv
-- Method            : expected_deadhead_mins is the MEASURED median HVFHV
--                     approach time (pickup - request), clipped to 0.25..30 and
--                     rounded to 2 decimals -- not a modelled Poisson wait.
-- =============================================================================
WITH span AS (
    SELECT CAST(CASE WHEN ISNULL(DATEDIFF(HOUR, MIN(f.pickup_datetime), MAX(f.pickup_datetime)), 0) < 1
                     THEN 1
                     ELSE DATEDIFF(HOUR, MIN(f.pickup_datetime), MAX(f.pickup_datetime)) END AS FLOAT)
               AS observed_hours
    FROM dbo.fact_trips AS f
),
zone_total AS (
    -- Demand base: every service, real zones only.
    SELECT f.pu_location_id, COUNT_BIG(*) AS trips
    FROM dbo.fact_trips AS f
    WHERE f.pu_location_id BETWEEN 1 AND 263
    GROUP BY f.pu_location_id
),
approach AS (
    SELECT
        f.pu_location_id,
        COUNT_BIG(*) OVER (PARTITION BY f.pu_location_id)                   AS hvfhv_trips,
        AVG(f.approach_minutes) OVER (PARTITION BY f.pu_location_id)        AS mean_approach_mins,
        PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY f.approach_minutes)
            OVER (PARTITION BY f.pu_location_id)                            AS median_approach_mins,
        PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY f.approach_minutes)
            OVER (PARTITION BY f.pu_location_id)                            AS p90_approach_mins,
        AVG(CASE WHEN f.approach_minutes > 10 THEN 1.0 ELSE 0.0 END)
            OVER (PARTITION BY f.pu_location_id)                            AS pct_approach_over_10min
    FROM dbo.fact_trips AS f
    WHERE f.service_type = 'hvfhv'
      AND f.pu_location_id BETWEEN 1 AND 263
      AND f.approach_minutes IS NOT NULL
),
zone_wait AS (
    SELECT
        a.pu_location_id,
        MAX(a.hvfhv_trips)                    AS hvfhv_trips,
        MAX(a.mean_approach_mins)             AS mean_approach_mins,
        MAX(a.median_approach_mins)           AS median_approach_mins,
        MAX(a.p90_approach_mins)              AS p90_approach_mins,
        MAX(a.pct_approach_over_10min)        AS pct_approach_over_10min
    FROM approach AS a
    GROUP BY a.pu_location_id
),
citywide AS (
    -- Fallback for a zone with no measured HVFHV approach: the median of the
    -- per-zone medians, exactly as the Python feature stage fills it.
    SELECT MAX(x.citywide_median) AS citywide_median
    FROM (
        SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY w.median_approach_mins)
                   OVER () AS citywide_median
        FROM zone_wait AS w
    ) AS x
),
zone_level AS (
    SELECT
        t.pu_location_id,
        t.trips,
        w.hvfhv_trips,
        w.mean_approach_mins,
        w.median_approach_mins,
        w.p90_approach_mins,
        w.pct_approach_over_10min,
        CASE WHEN w.median_approach_mins IS NULL THEN 'citywide_median_fallback'
             ELSE 'measured_hvfhv_approach' END                             AS deadhead_source,
        CAST(ROUND(CASE WHEN COALESCE(w.median_approach_mins, c.citywide_median, 3.0) < 0.25 THEN 0.25
                        WHEN COALESCE(w.median_approach_mins, c.citywide_median, 3.0) > 30.0 THEN 30.0
                        ELSE COALESCE(w.median_approach_mins, c.citywide_median, 3.0) END, 2) AS FLOAT)
                                                                        AS expected_deadhead_mins,
        CAST(t.trips / NULLIF(s.observed_hours, 0) AS FLOAT)             AS pickups_per_hour
    FROM zone_total AS t
    LEFT JOIN zone_wait AS w ON w.pu_location_id = t.pu_location_id
    CROSS JOIN citywide AS c
    CROSS JOIN span AS s
),
filled AS (
    SELECT
        l.pu_location_id,
        l.trips,
        l.hvfhv_trips,
        l.mean_approach_mins,
        l.median_approach_mins,
        l.p90_approach_mins,
        l.pct_approach_over_10min,
        l.deadhead_source,
        l.expected_deadhead_mins,
        l.pickups_per_hour,
        -- p_no_trip_within_10min: the share of approaches longer than the
        -- 10-minute deadhead horizon, median-filled when the zone has no HVFHV.
        COALESCE(l.pct_approach_over_10min,
                 PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY l.pct_approach_over_10min)
                     OVER ())                                            AS p_no_trip_within_10min
    FROM zone_level AS l
),
decile AS (
    SELECT
        f.pu_location_id,
        f.trips,
        f.hvfhv_trips,
        f.mean_approach_mins,
        f.median_approach_mins,
        f.p90_approach_mins,
        f.pct_approach_over_10min,
        f.p_no_trip_within_10min,
        f.pickups_per_hour,
        f.expected_deadhead_mins,
        f.deadhead_source,
        ROW_NUMBER() OVER (ORDER BY f.expected_deadhead_mins ASC, f.pu_location_id ASC) AS wait_rank,
        NTILE(10)    OVER (ORDER BY f.expected_deadhead_mins ASC)                      AS deadhead_risk_decile
    FROM filled AS f
)
SELECT
    d.deadhead_risk_decile,
    d.pu_location_id,
    z.zone,
    z.borough,
    d.trips,
    d.hvfhv_trips,
    ROUND(CAST(d.mean_approach_mins AS FLOAT), 2)                        AS mean_approach_mins,
    ROUND(CAST(d.median_approach_mins AS FLOAT), 2)                      AS median_approach_mins,
    ROUND(CAST(d.p90_approach_mins AS FLOAT), 2)                         AS p90_approach_mins,
    ROUND(100.0 * d.pct_approach_over_10min, 2)                          AS pct_approach_over_10min,
    ROUND(d.p_no_trip_within_10min, 6)                                   AS p_no_trip_within_10min,
    ROUND(d.pickups_per_hour, 4)                                         AS pickups_per_hour,
    ROUND(d.expected_deadhead_mins, 2)                                   AS expected_deadhead_mins,
    d.deadhead_source,
    d.wait_rank,
    CASE WHEN d.expected_deadhead_mins >= 10.0 THEN 'CRITICAL -- reposition before ending the trip'
         WHEN d.expected_deadhead_mins >= 6.0  THEN 'HIGH -- drive to a demand core'
         WHEN d.expected_deadhead_mins >= 4.0  THEN 'MEDIUM -- monitor supply'
         ELSE 'LOW -- balanced zone' END                                 AS risk_band
FROM decile AS d
INNER JOIN dbo.dim_zone AS z ON z.location_id = d.pu_location_id
ORDER BY d.deadhead_risk_decile DESC, d.expected_deadhead_mins DESC;
GO

-- =============================================================================
-- QUERY 6 : 24 x 7 HEATMAP OF SPEED AND REVENUE PER MINUTE
-- Business question : which hour-of-week slots give the driver the highest
--                     dollars per minute and the least congestion?
-- Reproduces        : data/processed/marts/heatmap_dow_hour.csv
-- Technique         : two PIVOTs (revenue per minute and average speed) over the
--                     same cell CTE, pivoted by day name so the grid prints as
--                     24 rows x 7 day-columns instead of 168 rows.
-- =============================================================================
WITH cell AS (
    SELECT
        h.pickup_dow,
        d.day_name,
        h.pickup_hour,
        SUM(h.trips)                                                        AS trips,
        SUM(h.avg_revenue_per_min * h.trips) / NULLIF(SUM(h.trips), 0)      AS rev_per_min,
        SUM(h.avg_speed_mph * h.trips)
            / NULLIF(SUM(CASE WHEN h.avg_speed_mph IS NOT NULL THEN h.trips END), 0) AS speed_mph
    FROM dbo.fact_zone_hour AS h
    INNER JOIN dbo.dim_date AS d ON d.date_key = h.pickup_date
    GROUP BY h.pickup_dow, d.day_name, h.pickup_hour
),
rev_src AS (
    SELECT c.pickup_hour, c.day_name, c.rev_per_min FROM cell AS c
),
spd_src AS (
    SELECT c.pickup_hour, c.day_name, c.speed_mph FROM cell AS c
),
rev AS (
    SELECT pickup_hour, [Monday], [Tuesday], [Wednesday], [Thursday], [Friday], [Saturday], [Sunday]
    FROM rev_src
    PIVOT (MAX(rev_per_min) FOR day_name IN
           ([Monday], [Tuesday], [Wednesday], [Thursday], [Friday], [Saturday], [Sunday])) AS p
),
spd AS (
    SELECT pickup_hour, [Monday], [Tuesday], [Wednesday], [Thursday], [Friday], [Saturday], [Sunday]
    FROM spd_src
    PIVOT (MAX(speed_mph) FOR day_name IN
           ([Monday], [Tuesday], [Wednesday], [Thursday], [Friday], [Saturday], [Sunday])) AS p
),
weekly AS (
    SELECT c.pickup_hour, SUM(c.trips) AS week_trips FROM cell AS c GROUP BY c.pickup_hour
)
SELECT
    r.pickup_hour,
    w.week_trips,
    ROUND(r.[Monday], 4)    AS rev_mon, ROUND(r.[Tuesday], 4)   AS rev_tue,
    ROUND(r.[Wednesday], 4) AS rev_wed, ROUND(r.[Thursday], 4)  AS rev_thu,
    ROUND(r.[Friday], 4)    AS rev_fri, ROUND(r.[Saturday], 4)  AS rev_sat,
    ROUND(r.[Sunday], 4)    AS rev_sun,
    ROUND(s.[Monday], 2)    AS mph_mon, ROUND(s.[Tuesday], 2)   AS mph_tue,
    ROUND(s.[Wednesday], 2) AS mph_wed, ROUND(s.[Thursday], 2)  AS mph_thu,
    ROUND(s.[Friday], 2)    AS mph_fri, ROUND(s.[Saturday], 2)  AS mph_sat,
    ROUND(s.[Sunday], 2)    AS mph_sun
FROM rev AS r
INNER JOIN spd AS s        ON s.pickup_hour = r.pickup_hour
INNER JOIN weekly AS w     ON w.pickup_hour = r.pickup_hour
ORDER BY r.pickup_hour;
GO

-- =============================================================================
-- QUERY 7 : BOROUGH SUMMARY
-- Business question : which borough generates the demand, and at what yield?
-- Reproduces        : data/processed/marts/borough_summary.csv
-- Note              : EWR (Newark, New Jersey) is a real TLC zone and appears
--                     here with its 190 trips; it is excluded from rankings.
-- =============================================================================
SELECT
    z.borough,
    COUNT_BIG(*)                                                        AS trips,
    CAST(SUM(f.driver_pay) AS FLOAT)                                    AS driver_pay,
    CAST(SUM(COALESCE(f.tips, 0)) AS FLOAT)                             AS tips,
    CAST(AVG(f.revenue_per_min) AS FLOAT)                               AS avg_revenue_per_min,
    CAST(AVG(f.speed_mph) AS FLOAT)                                     AS avg_speed_mph,
    CAST(AVG(f.trip_miles) AS FLOAT)                                    AS avg_distance_miles,
    CAST(AVG(f.trip_time_mins) AS FLOAT)                                AS avg_duration_mins,
    CAST(AVG(f.tip_ratio) AS FLOAT)                                     AS avg_tip_ratio,
    CAST(100.0 * COUNT_BIG(*) / SUM(COUNT_BIG(*)) OVER () AS FLOAT)     AS pct_of_city_trips
FROM dbo.fact_trips AS f
INNER JOIN dbo.dim_zone AS z ON z.location_id = f.pu_location_id
GROUP BY z.borough
ORDER BY trips DESC;
GO

-- =============================================================================
-- QUERY 8 : PARETO 80/20 OF ZONES
-- Business question : how concentrated is driver income? How many zones must a
--                     driver cover to reach 80 % of the city's driver pay?
-- Reproduces        : data/processed/marts/pareto_zones.csv
-- Expected answer   : 108 of 261 active zones (41.4 %) carry 80.27 % of the pay.
-- =============================================================================
WITH zone_pay AS (
    SELECT
        f.pu_location_id,
        COUNT_BIG(*)                                                    AS trips,
        CAST(SUM(f.driver_pay) AS FLOAT)                                AS driver_pay
    FROM dbo.fact_trips AS f
    WHERE f.pu_location_id BETWEEN 1 AND 263
    GROUP BY f.pu_location_id
),
ranked AS (
    SELECT
        zp.pu_location_id,
        zp.trips,
        zp.driver_pay,
        ROW_NUMBER() OVER (ORDER BY zp.driver_pay DESC)                 AS revenue_rank,
        SUM(zp.driver_pay) OVER (ORDER BY zp.driver_pay DESC
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)           AS cumulative_pay,
        SUM(zp.driver_pay) OVER ()                                      AS total_pay,
        COUNT_BIG(*) OVER ()                                            AS zone_count
    FROM zone_pay AS zp
),
shares AS (
    SELECT
        r.pu_location_id,
        r.trips,
        r.driver_pay,
        r.revenue_rank,
        r.zone_count,
        CAST(r.cumulative_pay / NULLIF(r.total_pay, 0) AS FLOAT)        AS cumulative_share,
        CAST(CAST(r.revenue_rank AS FLOAT) / NULLIF(r.zone_count, 0) AS FLOAT) AS cumulative_zone_share
    FROM ranked AS r
),
crossing AS (
    SELECT
        s.pu_location_id,
        s.trips,
        s.driver_pay,
        s.revenue_rank,
        s.zone_count,
        s.cumulative_share,
        s.cumulative_zone_share,
        -- LAG finds the exact zone where the cumulative curve crosses 80 %.
        LAG(s.cumulative_share) OVER (ORDER BY s.revenue_rank)          AS prior_cumulative_share
    FROM shares AS s
)
SELECT
    c.revenue_rank,
    c.pu_location_id,
    dz.zone,
    dz.borough,
    c.trips,
    ROUND(c.driver_pay, 2)                                              AS driver_pay,
    c.cumulative_share,
    c.cumulative_zone_share,
    CASE WHEN ISNULL(c.prior_cumulative_share, 0) < 0.8
              AND c.cumulative_share >= 0.8 THEN 1 ELSE 0 END           AS crosses_80pct,
    SUM(CASE WHEN ISNULL(c.prior_cumulative_share, 0) < 0.8
                  AND c.cumulative_share >= 0.8 THEN 1 ELSE 0 END) OVER () AS is_80pct_zone
FROM crossing AS c
INNER JOIN dbo.dim_zone AS dz ON dz.location_id = c.pu_location_id
ORDER BY c.revenue_rank;
GO

-- =============================================================================
-- QUERY 9 : AIRPORT vs STREET ECONOMICS
-- Business question : is an airport pickup worth the queue?
-- Reproduces        : data/processed/marts/airport_economics.csv
-- Note              : airport = pickup in EWR (1), JFK (132) or LaGuardia (138),
--                     the AIRPORT_LOCATION_IDS of src/config.py.
-- =============================================================================
SELECT
    CASE WHEN f.is_airport_pickup = 1 THEN 'Airport pickup' ELSE 'Street pickup' END AS segment,
    COUNT_BIG(*)                                                        AS trips,
    CAST(100.0 * COUNT_BIG(*) / SUM(COUNT_BIG(*)) OVER () AS FLOAT)     AS pct_of_trips,
    CAST(AVG(f.base_passenger_fare) AS FLOAT)                           AS avg_fare,
    CAST(AVG(f.driver_pay) AS FLOAT)                                    AS avg_driver_pay,
    CAST(AVG(f.trip_miles) AS FLOAT)                                    AS avg_distance_miles,
    CAST(AVG(f.trip_time_mins) AS FLOAT)                                AS avg_duration_mins,
    CAST(AVG(f.revenue_per_min) AS FLOAT)                               AS avg_revenue_per_min,
    CAST(AVG(f.revenue_per_min) * 60 AS FLOAT)                          AS implied_hourly_usd,
    CAST(AVG(f.tip_ratio) AS FLOAT)                                     AS avg_tip_ratio,
    CAST(AVG(f.speed_mph) AS FLOAT)                                     AS avg_speed_mph
FROM dbo.fact_trips AS f
GROUP BY CASE WHEN f.is_airport_pickup = 1 THEN 'Airport pickup' ELSE 'Street pickup' END
ORDER BY trips DESC;
GO

-- =============================================================================
-- QUERY 10 : TIME-OF-DAY x SERVICE MATRIX
-- Business question : when does each service family own the street, and is the
--                     demand shape the same for yellow and for the apps?
-- Reproduces        : the day-part cut of data/processed/marts/service_comparison.csv
-- Technique         : conditional aggregation (a PIVOT cannot carry four
--                     measures across the same column set).
-- =============================================================================
WITH slot_service AS (
    SELECT
        h.time_slot,
        MIN(h.hour_of_day)                                              AS slot_first_hour,
        f.service_type,
        COUNT_BIG(*)                                                    AS trips,
        AVG(f.base_passenger_fare)                                      AS avg_fare,
        AVG(f.driver_pay)                                               AS avg_driver_pay,
        AVG(f.revenue_per_min)                                          AS avg_revenue_per_min,
        AVG(f.trip_time_mins)                                           AS avg_duration_mins
    FROM dbo.fact_trips AS f
    INNER JOIN dbo.dim_hour AS h ON h.hour_of_day = f.pickup_hour
    GROUP BY h.time_slot, f.service_type
)
SELECT
    s.time_slot,
    MIN(s.slot_first_hour)                                              AS first_hour,
    SUM(CASE WHEN s.service_type = 'yellow' THEN s.trips END)           AS yellow_trips,
    SUM(CASE WHEN s.service_type = 'hvfhv'  THEN s.trips END)           AS hvfhv_trips,
    CAST(SUM(CASE WHEN s.service_type = 'yellow' THEN s.trips ELSE 0 END) AS FLOAT)
        / NULLIF(SUM(s.trips), 0)                                       AS yellow_share,
    ROUND(CAST(SUM(CASE WHEN s.service_type = 'yellow' THEN s.avg_fare * s.trips END)
               / NULLIF(SUM(CASE WHEN s.service_type = 'yellow' THEN s.trips END), 0) AS FLOAT), 2)
                                                                        AS yellow_avg_fare,
    ROUND(CAST(SUM(CASE WHEN s.service_type = 'hvfhv' THEN s.avg_fare * s.trips END)
               / NULLIF(SUM(CASE WHEN s.service_type = 'hvfhv' THEN s.trips END), 0) AS FLOAT), 2)
                                                                        AS hvfhv_avg_fare,
    ROUND(CAST(SUM(CASE WHEN s.service_type = 'yellow' THEN s.avg_revenue_per_min * s.trips END)
               / NULLIF(SUM(CASE WHEN s.service_type = 'yellow' THEN s.trips END), 0) AS FLOAT), 4)
                                                                        AS yellow_rev_per_min,
    ROUND(CAST(SUM(CASE WHEN s.service_type = 'hvfhv' THEN s.avg_revenue_per_min * s.trips END)
               / NULLIF(SUM(CASE WHEN s.service_type = 'hvfhv' THEN s.trips END), 0) AS FLOAT), 4)
                                                                        AS hvfhv_rev_per_min,
    ROUND(CAST(SUM(CASE WHEN s.service_type = 'yellow' THEN s.avg_duration_mins * s.trips END)
               / NULLIF(SUM(CASE WHEN s.service_type = 'yellow' THEN s.trips END), 0) AS FLOAT), 2)
                                                                        AS yellow_avg_duration_mins,
    ROUND(CAST(SUM(CASE WHEN s.service_type = 'hvfhv' THEN s.avg_duration_mins * s.trips END)
               / NULLIF(SUM(CASE WHEN s.service_type = 'hvfhv' THEN s.trips END), 0) AS FLOAT), 2)
                                                                        AS hvfhv_avg_duration_mins
FROM slot_service AS s
GROUP BY s.time_slot
ORDER BY first_hour;
GO

-- =============================================================================
-- QUERY 11 : WEATHER REGIME IMPACT ON DEMAND AND FARE
-- Business question : does rain or snow really move demand, and does it move
--                     the price the passenger pays?
-- Reproduces        : data/processed/marts/weather_impact.csv
-- Note              : hourly_observations comes from dim_weather, so this query
--                     needs dim_weather to be loaded; the trip side degrades to
--                     'Unknown' when the weather join produced NULLs.
-- =============================================================================
WITH regime_trips AS (
    SELECT
        COALESCE(f.weather_regime, 'Unknown')                            AS weather_regime,
        COUNT_BIG(*)                                                     AS trips,
        AVG(f.base_passenger_fare)                                       AS avg_fare,
        AVG(f.driver_pay)                                                AS avg_driver_pay,
        AVG(f.revenue_per_min)                                           AS avg_revenue_per_min,
        AVG(f.trip_time_mins)                                            AS avg_duration_mins,
        AVG(f.speed_mph)                                                 AS avg_speed_mph,
        SUM(CAST(f.is_adverse AS BIGINT))                                AS adverse_trips
    FROM dbo.fact_trips AS f
    GROUP BY COALESCE(f.weather_regime, 'Unknown')
),
regime_hours AS (
    SELECT
        COALESCE(w.weather_regime, 'Unknown')                            AS weather_regime,
        COUNT_BIG(*)                                                     AS hourly_observations,
        AVG(w.precipitation)                                             AS avg_precipitation_mm,
        AVG(w.temperature_2m)                                            AS avg_temperature_c,
        AVG(w.wind_speed_10m)                                            AS avg_wind_mph
    FROM dbo.dim_weather AS w
    GROUP BY COALESCE(w.weather_regime, 'Unknown')
)
SELECT
    t.weather_regime,
    ISNULL(h.hourly_observations, 0)                                     AS hourly_observations,
    t.trips,
    CAST(CAST(t.trips AS FLOAT) / NULLIF(SUM(t.trips) OVER (), 0) AS FLOAT) AS share_of_trips,
    ROUND(CAST(h.avg_precipitation_mm AS FLOAT), 4)                      AS avg_precipitation_mm,
    ROUND(CAST(h.avg_temperature_c AS FLOAT), 2)                         AS avg_temperature_c,
    ROUND(CAST(h.avg_wind_mph AS FLOAT), 2)                              AS avg_wind_mph,
    ROUND(CAST(t.avg_fare AS FLOAT), 4)                                  AS avg_fare,
    ROUND(CAST(t.avg_driver_pay AS FLOAT), 4)                            AS avg_driver_pay,
    ROUND(CAST(t.avg_revenue_per_min AS FLOAT), 4)                       AS avg_revenue_per_min,
    ROUND(CAST(t.avg_duration_mins AS FLOAT), 2)                         AS avg_duration_mins,
    ROUND(CAST(t.avg_speed_mph AS FLOAT), 2)                             AS avg_speed_mph,
    CAST(CAST(t.adverse_trips AS FLOAT) / NULLIF(t.trips, 0) AS FLOAT)   AS share_adverse_flag
FROM regime_trips AS t
LEFT JOIN regime_hours AS h ON h.weather_regime = t.weather_regime
ORDER BY t.trips DESC;
GO

-- =============================================================================
-- QUERY 12 : TLC MINIMUM-PAY FLOOR COVERAGE UNDER THREE PUBLISHED SCHEDULES
-- Business question : what share of HVFHV trips clears the NYC TLC minimum
--                     driver-pay floor at each published rate schedule?
-- Reproduces        : data/processed/marts/tlc_min_pay_sensitivity.csv
-- Definition        : floor = per_minute * trip_time_mins
--                           + per_mile   * trip_miles
--                     compared against driver pay NET OF TOLLS (tolls are a
--                     pass-through and are not driver compensation).
-- Schedules         : 2024 = 0.70 / 1.13; 2025 CPI +5 % = 0.735 / 1.1865;
--                     2025 adopted amendment = 0.770 / 1.2400.
-- =============================================================================
WITH rates AS (
    SELECT v.per_minute, v.per_mile, v.schedule
    FROM (VALUES
        (CAST(0.700 AS FLOAT), CAST(1.1300 AS FLOAT), CAST('2024 schedule' AS VARCHAR(60))),
        (CAST(0.735 AS FLOAT), CAST(1.1865 AS FLOAT), CAST('2025 CPI +5% (effective 2025-08-01)' AS VARCHAR(60))),
        (CAST(0.770 AS FLOAT), CAST(1.2400 AS FLOAT), CAST('2025 adopted amendment (vote 2025-09-09)' AS VARCHAR(60)))
    ) AS v (per_minute, per_mile, schedule)
)
SELECT
    r.schedule,
    r.per_minute,
    r.per_mile,
    COUNT_BIG(*)                                                        AS trips,
    CAST(AVG(CASE WHEN CAST(f.driver_pay AS FLOAT) - COALESCE(f.tolls, 0)
                        >= r.per_minute * f.trip_time_mins + r.per_mile * f.trip_miles
                  THEN 1.0 ELSE 0.0 END) AS FLOAT)                      AS coverage_rate,
    CAST(AVG(CAST(f.driver_pay AS FLOAT) - COALESCE(f.tolls, 0)) AS FLOAT)
                                                                        AS avg_driver_pay_net_tolls,
    CAST(AVG(r.per_minute * f.trip_time_mins + r.per_mile * f.trip_miles) AS FLOAT)
                                                                        AS avg_floor_usd,
    COUNT_BIG(*) - CAST(SUM(CASE WHEN CAST(f.driver_pay AS FLOAT) - COALESCE(f.tolls, 0)
                                      >= r.per_minute * f.trip_time_mins + r.per_mile * f.trip_miles
                                 THEN 1 ELSE 0 END) AS BIGINT)          AS trips_below_floor
FROM dbo.fact_trips AS f
CROSS JOIN rates AS r
WHERE f.service_type = 'hvfhv'
GROUP BY r.schedule, r.per_minute, r.per_mile
ORDER BY r.per_minute;
GO

-- =============================================================================
-- QUERY 13 : DATA QUALITY -- REJECTION WATERFALL AND CONFORMANCE
-- Business question : what did the pipeline reject, and is the warehouse exactly
--                     the set of records that passed every rule?
-- Reproduces        : data/processed/data_quality_audit.json
--                      (cleaning.waterfall and rules_applied)
-- Run with          : @keep_staging = 1 on dbo.usp_load_tlc_warehouse, otherwise
--                     PART A has no input (the staging buffer is consumed).
-- =============================================================================

-- ---- PART A : the waterfall, recomputed from the staging buffer ------------
WITH flagged AS (
    SELECT
        s.pickup_datetime,
        s.dropoff_datetime,
        s.pu_location_id,
        s.do_location_id,
        s.base_passenger_fare,
        s.total_amount,
        s.driver_pay,
        s.tips,
        s.trip_miles,
        s.trip_time_mins,
        CASE
            WHEN s.pickup_datetime IS NULL OR s.dropoff_datetime IS NULL
                THEN 'missing_timestamp'
            WHEN s.pickup_datetime < CAST('2024-12-30T00:00:00' AS DATETIME2(0))
              OR s.pickup_datetime >= CAST('2025-11-03T00:00:00' AS DATETIME2(0))
                THEN 'timestamp_outside_window'
            WHEN s.pu_location_id IS NULL OR s.pu_location_id < 1 OR s.pu_location_id > 265
                THEN 'invalid_pickup_zone'
            WHEN s.do_location_id IS NULL OR s.do_location_id < 1 OR s.do_location_id > 265
                THEN 'invalid_dropoff_zone'
            WHEN s.base_passenger_fare < 0 OR s.total_amount < 0
                 OR s.driver_pay < 0 OR COALESCE(s.tips, 0) < 0
                THEN 'negative_fare'
            WHEN s.base_passenger_fare > 2000.0
                THEN 'fare_above_ceiling'
            WHEN s.trip_time_mins IS NULL OR s.trip_time_mins <= 0
                THEN 'nonpositive_duration'
            WHEN s.trip_time_mins < 1.0
                THEN 'duration_below_1_min'
            WHEN s.trip_time_mins > 180.0
                THEN 'duration_above_180_min'
            WHEN s.trip_miles < 0
                THEN 'negative_distance'
            WHEN s.trip_miles > 150.0
                THEN 'distance_above_150_miles'
            WHEN s.trip_miles > 0 AND s.trip_time_mins > 0
                 AND s.trip_miles / (NULLIF(s.trip_time_mins, 0) / 60.0) > 80.0
                THEN 'speed_above_80_mph'
            WHEN s.trip_miles > 0 AND s.trip_time_mins >= 1.0
                 AND s.trip_miles / (NULLIF(s.trip_time_mins, 0) / 60.0) < 0.5
                THEN 'speed_below_0.5_mph'
            WHEN s.trip_miles = 0 AND s.trip_time_mins > 30
                THEN 'zero_distance_long_trip'
            ELSE NULL
        END AS reason
    FROM dbo.stg_trips AS s
),
tally AS (
    SELECT COALESCE(f.reason, 'RETAINED') AS reason, COUNT_BIG(*) AS row_count
    FROM flagged AS f
    GROUP BY f.reason
)
SELECT
    t.reason,
    t.row_count,
    CAST(100.0 * t.row_count / NULLIF(SUM(t.row_count) OVER (), 0) AS DECIMAL(9,6)) AS share_pct,
    CAST(SUM(t.row_count) OVER (ORDER BY CASE WHEN t.reason = 'RETAINED' THEN 0 ELSE 1 END,
                                         t.row_count DESC
                                ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) * 100.0
         / NULLIF(SUM(t.row_count) OVER (), 0) AS DECIMAL(9,6))          AS cumulative_share_pct
FROM tally AS t
ORDER BY CASE WHEN t.reason = 'RETAINED' THEN 0 ELSE 1 END,
         t.row_count DESC;

-- ---- PART B : conformance of the loaded warehouse (every row must PASS) ----
WITH checks AS (
    SELECT 'pickup zone outside 1..265'                     AS check_name,
           COUNT_BIG(*)                                     AS violations
    FROM dbo.fact_trips AS f WHERE f.pu_location_id < 1 OR f.pu_location_id > 265
    UNION ALL
    SELECT 'dropoff zone outside 1..265', COUNT_BIG(*)
    FROM dbo.fact_trips AS f WHERE f.do_location_id < 1 OR f.do_location_id > 265
    UNION ALL
    SELECT 'service_type not in (yellow, hvfhv)', COUNT_BIG(*)
    FROM dbo.fact_trips AS f WHERE f.service_type NOT IN ('yellow', 'hvfhv')
    UNION ALL
    SELECT 'negative fare / total / driver pay / tips', COUNT_BIG(*)
    FROM dbo.fact_trips AS f
    WHERE f.base_passenger_fare < 0 OR f.total_amount < 0
       OR f.driver_pay < 0 OR COALESCE(f.tips, 0) < 0
    UNION ALL
    SELECT 'trip_time_mins outside 1..180', COUNT_BIG(*)
    FROM dbo.fact_trips AS f WHERE f.trip_time_mins < 1 OR f.trip_time_mins > 180
    UNION ALL
    SELECT 'trip_miles outside 0..150', COUNT_BIG(*)
    FROM dbo.fact_trips AS f WHERE f.trip_miles < 0 OR f.trip_miles > 150
    UNION ALL
    SELECT 'speed out of bounds (0.5..80 mph on positive distance)', COUNT_BIG(*)
    FROM dbo.fact_trips AS f
    WHERE (f.trip_miles > 0 AND f.speed_mph IS NOT NULL
           AND (f.speed_mph < 0.5 OR f.speed_mph > 80.0))
       OR (f.trip_miles > 0 AND f.trip_time_mins > 0 AND f.speed_mph IS NULL)
    UNION ALL
    SELECT 'zero distance with more than 30 minutes', COUNT_BIG(*)
    FROM dbo.fact_trips AS f WHERE f.trip_miles = 0 AND f.trip_time_mins > 30
    UNION ALL
    SELECT 'pickup_datetime outside the analysis window', COUNT_BIG(*)
    FROM dbo.fact_trips AS f
    WHERE f.pickup_datetime < CAST('2024-12-30T00:00:00' AS DATETIME2(0))
       OR f.pickup_datetime >= CAST('2025-11-03T00:00:00' AS DATETIME2(0))
    UNION ALL
    SELECT 'take_rate present on a yellow trip (must be NULL)', COUNT_BIG(*)
    FROM dbo.fact_trips AS f
    WHERE f.service_type = 'yellow' AND f.take_rate IS NOT NULL
    UNION ALL
    SELECT 'pickup_dow outside 0..6', COUNT_BIG(*)
    FROM dbo.fact_trips AS f WHERE f.pickup_dow < 0 OR f.pickup_dow > 6
    UNION ALL
    SELECT 'zone-hour trips do not reconcile to fact_trips', ABS(
           ISNULL((SELECT SUM(h.trips) FROM dbo.fact_zone_hour AS h), 0)
         - ISNULL((SELECT COUNT_BIG(*) FROM dbo.fact_trips AS f
                   WHERE f.pu_location_id BETWEEN 1 AND 263), 0))
    UNION ALL
    SELECT 'platform-day trips do not reconcile to fact_trips', ABS(
           ISNULL((SELECT SUM(p.trips) FROM dbo.fact_platform_daily AS p), 0)
         - ISNULL((SELECT COUNT_BIG(*) FROM dbo.fact_trips AS f), 0))
    UNION ALL
    SELECT 'zone-score trips do not reconcile to fact_trips (1..263)', ABS(
           ISNULL((SELECT SUM(s.total_trips) FROM dbo.fact_zone_score AS s), 0)
         - ISNULL((SELECT COUNT_BIG(*) FROM dbo.fact_trips AS f
                   WHERE f.pu_location_id BETWEEN 1 AND 263), 0))
)
SELECT
    c.check_name,
    c.violations,
    CASE WHEN c.violations = 0 THEN 'PASS' ELSE 'FAIL' END              AS status
FROM checks AS c
ORDER BY CASE WHEN c.violations = 0 THEN 1 ELSE 0 END, c.check_name;
GO

-- =============================================================================
-- QUERY 14 : DAILY DEMAND AND WEATHER TIME SERIES
-- Business question : how do volume, driver pay and weather co-move day by day,
--                     and how large is each day's move against the previous
--                     OBSERVED day (the four sampled months are not contiguous)?
-- Reproduces        : data/processed/marts/daily_demand.csv
-- =============================================================================
WITH daily AS (
    SELECT
        f.pickup_date,
        COUNT_BIG(*)                                                     AS trips,
        CAST(SUM(f.driver_pay) AS FLOAT)                                 AS driver_pay,
        CAST(AVG(f.revenue_per_min) AS FLOAT)                            AS avg_revenue_per_min,
        CAST(AVG(f.speed_mph) AS FLOAT)                                  AS avg_speed_mph,
        CAST(AVG(f.precipitation) AS FLOAT)                              AS avg_precipitation_mm,
        CAST(AVG(f.temperature_2m) AS FLOAT)                             AS avg_temperature_c,
        MAX(f.is_precipitating)                                          AS any_precipitation,
        CAST(AVG(CAST(f.is_weekend AS FLOAT)) AS FLOAT)                  AS is_weekend,
        CAST(AVG(CAST(f.is_adverse AS FLOAT)) AS FLOAT)                  AS adverse_share
    FROM dbo.fact_trips AS f
    GROUP BY f.pickup_date
)
SELECT
    d.pickup_date                                                        AS date_key,
    d.trips,
    ROUND(d.driver_pay, 2)                                               AS driver_pay,
    ROUND(d.avg_revenue_per_min, 4)                                      AS avg_revenue_per_min,
    ROUND(d.avg_speed_mph, 2)                                            AS avg_speed_mph,
    ROUND(d.avg_precipitation_mm, 4)                                     AS avg_precipitation_mm,
    ROUND(d.avg_temperature_c, 2)                                        AS avg_temperature_c,
    d.any_precipitation,
    d.is_weekend,
    ROUND(d.adverse_share, 4)                                            AS adverse_share,
    LAG(d.trips) OVER (ORDER BY d.pickup_date)                           AS prior_day_trips,
    CAST(100.0 * (d.trips - LAG(d.trips) OVER (ORDER BY d.pickup_date))
         / NULLIF(LAG(d.trips) OVER (ORDER BY d.pickup_date), 0) AS DECIMAL(9,2))
                                                                         AS pct_change_vs_prior_day
FROM daily AS d
ORDER BY d.pickup_date;
GO

-- =============================================================================
-- QUERY 15 : PLATFORM SEASONALITY WITH PERIOD-OVER-PERIOD CHANGE (LAG)
-- Business question : how did each platform's volume move between the four
--                     sampled months, and is the series consistent with the
--                     trip-grain fact?
-- Reproduces        : the monthly roll-up of
--                     data/processed/marts/daily_demand.csv and
--                     data/processed/marts/platform_economics.csv
-- =============================================================================
WITH monthly AS (
    SELECT
        p.platform,
        p.service_type,
        d.[year],
        d.[month],
        SUM(p.trips)                                                    AS trips,
        CAST(SUM(p.driver_pay) AS FLOAT)                                AS driver_pay,
        CAST(SUM(p.tips) AS FLOAT)                                      AS tips,
        CAST(AVG(p.avg_take_rate) AS FLOAT)                             AS avg_take_rate,
        CAST(AVG(p.avg_revenue_per_min) AS FLOAT)                       AS avg_revenue_per_min
    FROM dbo.fact_platform_daily AS p
    INNER JOIN dbo.dim_date AS d ON d.date_key = p.pickup_date
    GROUP BY p.platform, p.service_type, d.[year], d.[month]
),
stepped AS (
    SELECT
        m.platform,
        m.service_type,
        m.[year],
        m.[month],
        m.trips,
        m.driver_pay,
        m.tips,
        m.avg_take_rate,
        m.avg_revenue_per_min,
        LAG(m.trips) OVER (PARTITION BY m.platform ORDER BY m.[year], m.[month])       AS prior_month_trips,
        LAG(m.avg_revenue_per_min) OVER (PARTITION BY m.platform ORDER BY m.[year], m.[month])
                                                                        AS prior_month_rev_per_min
    FROM monthly AS m
)
SELECT
    s.platform,
    s.service_type,
    s.[year],
    s.[month],
    s.trips,
    s.prior_month_trips,
    CAST(100.0 * (s.trips - s.prior_month_trips)
         / NULLIF(s.prior_month_trips, 0) AS DECIMAL(9,2))               AS pct_change_trips,
    ROUND(s.driver_pay, 2)                                               AS driver_pay,
    ROUND(s.tips, 2)                                                     AS tips,
    ROUND(s.avg_revenue_per_min, 4)                                      AS avg_revenue_per_min,
    ROUND(s.avg_take_rate, 4)                                            AS avg_take_rate,
    ROUND(s.avg_revenue_per_min - s.prior_month_rev_per_min, 4)          AS rev_per_min_delta
FROM stepped AS s
ORDER BY s.platform, s.[year], s.[month];
GO

PRINT 'Script 03 complete: 15 analytical queries over the TLC_Data star schema.';
GO
