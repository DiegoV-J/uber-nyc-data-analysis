-- =============================================================================
-- PROJECT     : NYC TLC Mobility Intelligence
-- SCRIPT      : 02-data-transformation.sql -- idempotent load of the star schema
-- VERSION     : 2.0.0
-- ENGINE      : Microsoft SQL Server 2019 or later (T-SQL)
-- TARGET DB   : TLC_Data
--
-- DATA SOURCE
--   NYC TLC open data (CloudFront Parquet), four representative months of 2025
--   (January, April, July, October): yellow_tripdata_2025-{01,04,07,10} and
--   fhvhv_tripdata_2025-{01,04,07,10}, enriched with taxi_zone_lookup.csv
--   (1..265) and Open-Meteo ERA5 hourly weather for Central Park.
--   The Python/DuckDB pipeline is the source of truth; this procedure is its
--   T-SQL compatibility layer and must produce the same numbers.
--
-- WHAT IT DOES (dbo.usp_load_tlc_warehouse)
--   STEP 1  clear the fact tables (children first, inside the transaction)
--   STEP 2  refresh the dimensions idempotently (date spine, hours, zones,
--           platforms); dim_weather is an external reference load and is
--           preserved, never truncated
--   STEP 3  apply the 14-rule first-match rejection waterfall to dbo.stg_trips
--           and insert the survivors into dbo.fact_trips
--   STEP 4  rebuild fact_zone_hour, fact_zone_dow_hour, fact_platform_daily
--   STEP 5  rebuild fact_zone_score with the deadhead-aware earnings rate
--   STEP 6  recompute the rejection waterfall from staging and assert that the
--           RETAINED count equals the fact row count (a hard cross-check)
--   STEP 7  consume staging (optional, @keep_staging)
--   STEP 8  print the reconciliation report and the waterfall
--
-- MODELLING RULES ENFORCED HERE
--   * driver_pay is TOTAL driver compensation and ALREADY INCLUDES TIPS. No
--     expression in this script adds tips to driver_pay.
--   * Yellow driver pay is fare_amount + extra + tip_amount at ingest. The
--     pass-throughs (mta_tax, improvement_surcharge, congestion_surcharge,
--     cbd_congestion_fee, Airport_fee, tolls_amount) are folded into
--     base_passenger_fare / congestion_surcharge / airport_fee / tolls /
--     cbd_congestion_fee by the canonical projection and are not driver pay.
--   * take_rate is NULL for yellow: a street-hail medallion has no platform.
--   * pickup_dow is 0 = MONDAY. DATEPART(WEEKDAY) is session-dependent, so
--     every derivation uses ((DATEPART(WEEKDAY, d) + @@DATEFIRST - 2) % 7),
--     which is invariant under SET DATEFIRST.
--   * Zones 264/265 are retained in the fact (volume totals) and excluded from
--     fact_zone_hour / fact_zone_dow_hour / fact_zone_score (1..263).
--   * EWR (location_id 1) stays in the data and is excluded from the five
--     borough ranking by eligible_for_ranking.
--
-- PERFORMANCE NOTE
--   A full-population run inserts ~95.6 M rows. For the fastest load, drop or
--   disable the nonclustered indexes on dbo.fact_trips before STEP 3 and
--   rebuild them afterwards; this script keeps them enabled so that it is safe
--   to run in any state and every statement stays valid on an empty warehouse.
-- =============================================================================

USE TLC_Data;
GO

SET NOCOUNT ON;
SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

CREATE OR ALTER PROCEDURE dbo.usp_load_tlc_warehouse
    @window_start   DATETIME2(0) = '2024-12-30T00:00:00',   -- calendar guard, inclusive
    @window_end     DATETIME2(0) = '2025-11-03T00:00:00',   -- calendar guard, exclusive
    @keep_staging   BIT          = 0                        -- 0 = truncate stg_trips after the load
AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;

    DECLARE @started_at   DATETIME2(3) = SYSUTCDATETIME();
    DECLARE @rows_in      BIGINT = 0;
    DECLARE @rows_out     BIGINT = 0;
    DECLARE @retained     BIGINT = 0;
    DECLARE @observed_hours FLOAT = 1.0;   -- observed pickup span, in hours

    DECLARE @waterfall TABLE (
        reason      VARCHAR(40) NOT NULL,
        row_count   BIGINT      NOT NULL
    );

    -- -------------------------------------------------------------------------
    -- STEP 0 : parameter guard
    -- -------------------------------------------------------------------------
    IF @window_start IS NULL OR @window_end IS NULL OR @window_start >= @window_end
    BEGIN
        THROW 50001, 'usp_load_tlc_warehouse: the analysis window is invalid. @window_start must be earlier than @window_end.', 1;
    END

    BEGIN TRY
        BEGIN TRANSACTION;

        -- =====================================================================
        -- STEP 1 : CLEAR FACT TABLES (children first)
        -- =====================================================================
        -- TRUNCATE is used for the facts so the IDENTITY on fact_trips restarts
        -- and a re-run is byte-for-byte reproducible. Dimensions are emptied
        -- with DELETE because they are referenced by foreign keys (TRUNCATE is
        -- refused on a referenced table).
        TRUNCATE TABLE dbo.fact_zone_score;
        TRUNCATE TABLE dbo.fact_platform_daily;
        TRUNCATE TABLE dbo.fact_zone_dow_hour;
        TRUNCATE TABLE dbo.fact_zone_hour;
        TRUNCATE TABLE dbo.fact_trips;

        -- =====================================================================
        -- STEP 2 : REFRESH DIMENSIONS (idempotent)
        -- =====================================================================

        -- ---- 2.1 dim_hour : 24 explicit rows --------------------------------
        -- Slot boundaries are exactly src/feature_engineering.py::TIME_SLOT_SQL.
        DELETE FROM dbo.dim_hour;

        ;WITH hours AS (
            SELECT h
            FROM (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9),
                         (10), (11), (12), (13), (14), (15), (16), (17), (18), (19),
                         (20), (21), (22), (23)) AS v (h)
        )
        INSERT INTO dbo.dim_hour (hour_of_day, time_slot, is_peak)
        SELECT  h,
                CASE WHEN h BETWEEN 0  AND 4  THEN 'Late Night'
                     WHEN h BETWEEN 5  AND 8  THEN 'Early Morning'
                     WHEN h BETWEEN 9  AND 15 THEN 'Midday'
                     WHEN h BETWEEN 16 AND 19 THEN 'Rush Hour'
                     ELSE 'Evening' END,
                CASE WHEN h BETWEEN 7 AND 9 OR h BETWEEN 16 AND 19 THEN 1 ELSE 0 END
        FROM hours;

        -- ---- 2.2 dim_date : one row per day of the calendar guard -----------
        -- The spine is built from the guard parameters rather than from the data
        -- so the FK from fact_trips.pickup_date can never fail for a record the
        -- window rule admits, and so the dimension is deterministic on re-run.
        DELETE FROM dbo.dim_date;

        ;WITH digits AS (
            SELECT d FROM (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS v (d)
        ),
        numbers AS (
            SELECT a.d + 10 * b.d + 100 * c.d AS n
            FROM digits AS a
            CROSS JOIN digits AS b
            CROSS JOIN digits AS c
        ),
        calendar AS (
            SELECT DATEADD(DAY, n.n, CAST(@window_start AS DATE)) AS date_key
            FROM numbers AS n
            WHERE n.n < DATEDIFF(DAY, CAST(@window_start AS DATE), CAST(@window_end AS DATE))
        )
        INSERT INTO dbo.dim_date (date_key, [year], [month], iso_dow, dow_sun0, day_name,
                                  month_name, iso_week, [quarter], is_weekend)
        SELECT  c.date_key,
                DATEPART(YEAR, c.date_key),
                DATEPART(MONTH, c.date_key),
                -- ISO day-of-week, 1 = Monday .. 7 = Sunday, DATEFIRST invariant.
                ((DATEPART(WEEKDAY, c.date_key) + @@DATEFIRST - 2) % 7) + 1,
                -- T-SQL's own convention, 0 = Sunday .. 6 = Saturday.
                (DATEPART(WEEKDAY, c.date_key) + @@DATEFIRST - 1) % 7,
                CASE ((DATEPART(WEEKDAY, c.date_key) + @@DATEFIRST - 2) % 7)
                     WHEN 0 THEN 'Monday'    WHEN 1 THEN 'Tuesday'  WHEN 2 THEN 'Wednesday'
                     WHEN 3 THEN 'Thursday'  WHEN 4 THEN 'Friday'   WHEN 5 THEN 'Saturday'
                     ELSE 'Sunday' END,
                CASE DATEPART(MONTH, c.date_key)
                     WHEN 1 THEN 'January'   WHEN 2 THEN 'February' WHEN 3 THEN 'March'
                     WHEN 4 THEN 'April'     WHEN 5 THEN 'May'      WHEN 6 THEN 'June'
                     WHEN 7 THEN 'July'      WHEN 8 THEN 'August'   WHEN 9 THEN 'September'
                     WHEN 10 THEN 'October'  WHEN 11 THEN 'November' ELSE 'December' END,
                DATEPART(ISO_WEEK, c.date_key),
                DATEPART(QUARTER, c.date_key),
                CASE WHEN ((DATEPART(WEEKDAY, c.date_key) + @@DATEFIRST - 2) % 7) IN (5, 6)
                     THEN 1 ELSE 0 END
        FROM calendar AS c;

        -- ---- 2.3 dim_zone : the official taxi_zone_lookup.csv --------------
        -- 263 real zones + 264 (Unknown) + 265 (Outside NYC) = 265 rows, the
        -- same source the DuckDB dim_zone is built from. is_airport and
        -- is_manhattan are derived, not hardcoded:
        --   is_airport   = location_id IN (1 EWR, 132 JFK, 138 LaGuardia)
        --   is_manhattan = borough = 'Manhattan'
        -- In a production deployment this VALUES list is replaced by a
        -- BULK INSERT of the same CSV; it is inline here so the script needs no
        -- server-side file access to be runnable.
        DELETE FROM dbo.dim_zone;

        INSERT INTO dbo.dim_zone (location_id, zone, borough, service_zone, is_airport, is_manhattan)
        SELECT  v.location_id,
                v.zone,
                v.borough,
                v.service_zone,
                CAST(CASE WHEN v.location_id IN (1, 132, 138) THEN 1 ELSE 0 END AS BIT),
                CAST(CASE WHEN v.borough = 'Manhattan' THEN 1 ELSE 0 END AS BIT)
        FROM (VALUES
        (1, 'Newark Airport', 'EWR', 'EWR'),
        (2, 'Jamaica Bay', 'Queens', 'Boro Zone'),
        (3, 'Allerton/Pelham Gardens', 'Bronx', 'Boro Zone'),
        (4, 'Alphabet City', 'Manhattan', 'Yellow Zone'),
        (5, 'Arden Heights', 'Staten Island', 'Boro Zone'),
        (6, 'Arrochar/Fort Wadsworth', 'Staten Island', 'Boro Zone'),
        (7, 'Astoria', 'Queens', 'Boro Zone'),
        (8, 'Astoria Park', 'Queens', 'Boro Zone'),
        (9, 'Auburndale', 'Queens', 'Boro Zone'),
        (10, 'Baisley Park', 'Queens', 'Boro Zone'),
        (11, 'Bath Beach', 'Brooklyn', 'Boro Zone'),
        (12, 'Battery Park', 'Manhattan', 'Yellow Zone'),
        (13, 'Battery Park City', 'Manhattan', 'Yellow Zone'),
        (14, 'Bay Ridge', 'Brooklyn', 'Boro Zone'),
        (15, 'Bay Terrace/Fort Totten', 'Queens', 'Boro Zone'),
        (16, 'Bayside', 'Queens', 'Boro Zone'),
        (17, 'Bedford', 'Brooklyn', 'Boro Zone'),
        (18, 'Bedford Park', 'Bronx', 'Boro Zone'),
        (19, 'Bellerose', 'Queens', 'Boro Zone'),
        (20, 'Belmont', 'Bronx', 'Boro Zone'),
        (21, 'Bensonhurst East', 'Brooklyn', 'Boro Zone'),
        (22, 'Bensonhurst West', 'Brooklyn', 'Boro Zone'),
        (23, 'Bloomfield/Emerson Hill', 'Staten Island', 'Boro Zone'),
        (24, 'Bloomingdale', 'Manhattan', 'Yellow Zone'),
        (25, 'Boerum Hill', 'Brooklyn', 'Boro Zone'),
        (26, 'Borough Park', 'Brooklyn', 'Boro Zone'),
        (27, 'Breezy Point/Fort Tilden/Riis Beach', 'Queens', 'Boro Zone'),
        (28, 'Briarwood/Jamaica Hills', 'Queens', 'Boro Zone'),
        (29, 'Brighton Beach', 'Brooklyn', 'Boro Zone'),
        (30, 'Broad Channel', 'Queens', 'Boro Zone'),
        (31, 'Bronx Park', 'Bronx', 'Boro Zone'),
        (32, 'Bronxdale', 'Bronx', 'Boro Zone'),
        (33, 'Brooklyn Heights', 'Brooklyn', 'Boro Zone'),
        (34, 'Brooklyn Navy Yard', 'Brooklyn', 'Boro Zone'),
        (35, 'Brownsville', 'Brooklyn', 'Boro Zone'),
        (36, 'Bushwick North', 'Brooklyn', 'Boro Zone'),
        (37, 'Bushwick South', 'Brooklyn', 'Boro Zone'),
        (38, 'Cambria Heights', 'Queens', 'Boro Zone'),
        (39, 'Canarsie', 'Brooklyn', 'Boro Zone'),
        (40, 'Carroll Gardens', 'Brooklyn', 'Boro Zone'),
        (41, 'Central Harlem', 'Manhattan', 'Boro Zone'),
        (42, 'Central Harlem North', 'Manhattan', 'Boro Zone'),
        (43, 'Central Park', 'Manhattan', 'Yellow Zone'),
        (44, 'Charleston/Tottenville', 'Staten Island', 'Boro Zone'),
        (45, 'Chinatown', 'Manhattan', 'Yellow Zone'),
        (46, 'City Island', 'Bronx', 'Boro Zone'),
        (47, 'Claremont/Bathgate', 'Bronx', 'Boro Zone'),
        (48, 'Clinton East', 'Manhattan', 'Yellow Zone'),
        (49, 'Clinton Hill', 'Brooklyn', 'Boro Zone'),
        (50, 'Clinton West', 'Manhattan', 'Yellow Zone'),
        (51, 'Co-Op City', 'Bronx', 'Boro Zone'),
        (52, 'Cobble Hill', 'Brooklyn', 'Boro Zone'),
        (53, 'College Point', 'Queens', 'Boro Zone'),
        (54, 'Columbia Street', 'Brooklyn', 'Boro Zone'),
        (55, 'Coney Island', 'Brooklyn', 'Boro Zone'),
        (56, 'Corona', 'Queens', 'Boro Zone'),
        (57, 'Corona', 'Queens', 'Boro Zone'),
        (58, 'Country Club', 'Bronx', 'Boro Zone'),
        (59, 'Crotona Park', 'Bronx', 'Boro Zone'),
        (60, 'Crotona Park East', 'Bronx', 'Boro Zone'),
        (61, 'Crown Heights North', 'Brooklyn', 'Boro Zone'),
        (62, 'Crown Heights South', 'Brooklyn', 'Boro Zone'),
        (63, 'Cypress Hills', 'Brooklyn', 'Boro Zone'),
        (64, 'Douglaston', 'Queens', 'Boro Zone'),
        (65, 'Downtown Brooklyn/MetroTech', 'Brooklyn', 'Boro Zone'),
        (66, 'DUMBO/Vinegar Hill', 'Brooklyn', 'Boro Zone'),
        (67, 'Dyker Heights', 'Brooklyn', 'Boro Zone'),
        (68, 'East Chelsea', 'Manhattan', 'Yellow Zone'),
        (69, 'East Concourse/Concourse Village', 'Bronx', 'Boro Zone'),
        (70, 'East Elmhurst', 'Queens', 'Boro Zone'),
        (71, 'East Flatbush/Farragut', 'Brooklyn', 'Boro Zone'),
        (72, 'East Flatbush/Remsen Village', 'Brooklyn', 'Boro Zone'),
        (73, 'East Flushing', 'Queens', 'Boro Zone'),
        (74, 'East Harlem North', 'Manhattan', 'Boro Zone'),
        (75, 'East Harlem South', 'Manhattan', 'Boro Zone'),
        (76, 'East New York', 'Brooklyn', 'Boro Zone'),
        (77, 'East New York/Pennsylvania Avenue', 'Brooklyn', 'Boro Zone'),
        (78, 'East Tremont', 'Bronx', 'Boro Zone'),
        (79, 'East Village', 'Manhattan', 'Yellow Zone'),
        (80, 'East Williamsburg', 'Brooklyn', 'Boro Zone'),
        (81, 'Eastchester', 'Bronx', 'Boro Zone'),
        (82, 'Elmhurst', 'Queens', 'Boro Zone'),
        (83, 'Elmhurst/Maspeth', 'Queens', 'Boro Zone'),
        (84, 'Eltingville/Annadale/Prince''s Bay', 'Staten Island', 'Boro Zone'),
        (85, 'Erasmus', 'Brooklyn', 'Boro Zone'),
        (86, 'Far Rockaway', 'Queens', 'Boro Zone'),
        (87, 'Financial District North', 'Manhattan', 'Yellow Zone'),
        (88, 'Financial District South', 'Manhattan', 'Yellow Zone'),
        (89, 'Flatbush/Ditmas Park', 'Brooklyn', 'Boro Zone'),
        (90, 'Flatiron', 'Manhattan', 'Yellow Zone'),
        (91, 'Flatlands', 'Brooklyn', 'Boro Zone'),
        (92, 'Flushing', 'Queens', 'Boro Zone'),
        (93, 'Flushing Meadows-Corona Park', 'Queens', 'Boro Zone'),
        (94, 'Fordham South', 'Bronx', 'Boro Zone'),
        (95, 'Forest Hills', 'Queens', 'Boro Zone'),
        (96, 'Forest Park/Highland Park', 'Queens', 'Boro Zone'),
        (97, 'Fort Greene', 'Brooklyn', 'Boro Zone'),
        (98, 'Fresh Meadows', 'Queens', 'Boro Zone'),
        (99, 'Freshkills Park', 'Staten Island', 'Boro Zone'),
        (100, 'Garment District', 'Manhattan', 'Yellow Zone'),
        (101, 'Glen Oaks', 'Queens', 'Boro Zone'),
        (102, 'Glendale', 'Queens', 'Boro Zone'),
        (103, 'Governor''s Island/Ellis Island/Liberty Island', 'Manhattan', 'Yellow Zone'),
        (104, 'Governor''s Island/Ellis Island/Liberty Island', 'Manhattan', 'Yellow Zone'),
        (105, 'Governor''s Island/Ellis Island/Liberty Island', 'Manhattan', 'Yellow Zone'),
        (106, 'Gowanus', 'Brooklyn', 'Boro Zone'),
        (107, 'Gramercy', 'Manhattan', 'Yellow Zone'),
        (108, 'Gravesend', 'Brooklyn', 'Boro Zone'),
        (109, 'Great Kills', 'Staten Island', 'Boro Zone'),
        (110, 'Great Kills Park', 'Staten Island', 'Boro Zone'),
        (111, 'Green-Wood Cemetery', 'Brooklyn', 'Boro Zone'),
        (112, 'Greenpoint', 'Brooklyn', 'Boro Zone'),
        (113, 'Greenwich Village North', 'Manhattan', 'Yellow Zone'),
        (114, 'Greenwich Village South', 'Manhattan', 'Yellow Zone'),
        (115, 'Grymes Hill/Clifton', 'Staten Island', 'Boro Zone'),
        (116, 'Hamilton Heights', 'Manhattan', 'Boro Zone'),
        (117, 'Hammels/Arverne', 'Queens', 'Boro Zone'),
        (118, 'Heartland Village/Todt Hill', 'Staten Island', 'Boro Zone'),
        (119, 'Highbridge', 'Bronx', 'Boro Zone'),
        (120, 'Highbridge Park', 'Manhattan', 'Boro Zone'),
        (121, 'Hillcrest/Pomonok', 'Queens', 'Boro Zone'),
        (122, 'Hollis', 'Queens', 'Boro Zone'),
        (123, 'Homecrest', 'Brooklyn', 'Boro Zone'),
        (124, 'Howard Beach', 'Queens', 'Boro Zone'),
        (125, 'Hudson Sq', 'Manhattan', 'Yellow Zone'),
        (126, 'Hunts Point', 'Bronx', 'Boro Zone'),
        (127, 'Inwood', 'Manhattan', 'Boro Zone'),
        (128, 'Inwood Hill Park', 'Manhattan', 'Boro Zone'),
        (129, 'Jackson Heights', 'Queens', 'Boro Zone'),
        (130, 'Jamaica', 'Queens', 'Boro Zone'),
        (131, 'Jamaica Estates', 'Queens', 'Boro Zone'),
        (132, 'JFK Airport', 'Queens', 'Airports'),
        (133, 'Kensington', 'Brooklyn', 'Boro Zone'),
        (134, 'Kew Gardens', 'Queens', 'Boro Zone'),
        (135, 'Kew Gardens Hills', 'Queens', 'Boro Zone'),
        (136, 'Kingsbridge Heights', 'Bronx', 'Boro Zone'),
        (137, 'Kips Bay', 'Manhattan', 'Yellow Zone'),
        (138, 'LaGuardia Airport', 'Queens', 'Airports'),
        (139, 'Laurelton', 'Queens', 'Boro Zone'),
        (140, 'Lenox Hill East', 'Manhattan', 'Yellow Zone'),
        (141, 'Lenox Hill West', 'Manhattan', 'Yellow Zone'),
        (142, 'Lincoln Square East', 'Manhattan', 'Yellow Zone'),
        (143, 'Lincoln Square West', 'Manhattan', 'Yellow Zone'),
        (144, 'Little Italy/NoLiTa', 'Manhattan', 'Yellow Zone'),
        (145, 'Long Island City/Hunters Point', 'Queens', 'Boro Zone'),
        (146, 'Long Island City/Queens Plaza', 'Queens', 'Boro Zone'),
        (147, 'Longwood', 'Bronx', 'Boro Zone'),
        (148, 'Lower East Side', 'Manhattan', 'Yellow Zone'),
        (149, 'Madison', 'Brooklyn', 'Boro Zone'),
        (150, 'Manhattan Beach', 'Brooklyn', 'Boro Zone'),
        (151, 'Manhattan Valley', 'Manhattan', 'Yellow Zone'),
        (152, 'Manhattanville', 'Manhattan', 'Boro Zone'),
        (153, 'Marble Hill', 'Manhattan', 'Boro Zone'),
        (154, 'Marine Park/Floyd Bennett Field', 'Brooklyn', 'Boro Zone'),
        (155, 'Marine Park/Mill Basin', 'Brooklyn', 'Boro Zone'),
        (156, 'Mariners Harbor', 'Staten Island', 'Boro Zone'),
        (157, 'Maspeth', 'Queens', 'Boro Zone'),
        (158, 'Meatpacking/West Village West', 'Manhattan', 'Yellow Zone'),
        (159, 'Melrose South', 'Bronx', 'Boro Zone'),
        (160, 'Middle Village', 'Queens', 'Boro Zone'),
        (161, 'Midtown Center', 'Manhattan', 'Yellow Zone'),
        (162, 'Midtown East', 'Manhattan', 'Yellow Zone'),
        (163, 'Midtown North', 'Manhattan', 'Yellow Zone'),
        (164, 'Midtown South', 'Manhattan', 'Yellow Zone'),
        (165, 'Midwood', 'Brooklyn', 'Boro Zone'),
        (166, 'Morningside Heights', 'Manhattan', 'Boro Zone'),
        (167, 'Morrisania/Melrose', 'Bronx', 'Boro Zone'),
        (168, 'Mott Haven/Port Morris', 'Bronx', 'Boro Zone'),
        (169, 'Mount Hope', 'Bronx', 'Boro Zone'),
        (170, 'Murray Hill', 'Manhattan', 'Yellow Zone'),
        (171, 'Murray Hill-Queens', 'Queens', 'Boro Zone'),
        (172, 'New Dorp/Midland Beach', 'Staten Island', 'Boro Zone'),
        (173, 'North Corona', 'Queens', 'Boro Zone'),
        (174, 'Norwood', 'Bronx', 'Boro Zone'),
        (175, 'Oakland Gardens', 'Queens', 'Boro Zone'),
        (176, 'Oakwood', 'Staten Island', 'Boro Zone'),
        (177, 'Ocean Hill', 'Brooklyn', 'Boro Zone'),
        (178, 'Ocean Parkway South', 'Brooklyn', 'Boro Zone'),
        (179, 'Old Astoria', 'Queens', 'Boro Zone'),
        (180, 'Ozone Park', 'Queens', 'Boro Zone'),
        (181, 'Park Slope', 'Brooklyn', 'Boro Zone'),
        (182, 'Parkchester', 'Bronx', 'Boro Zone'),
        (183, 'Pelham Bay', 'Bronx', 'Boro Zone'),
        (184, 'Pelham Bay Park', 'Bronx', 'Boro Zone'),
        (185, 'Pelham Parkway', 'Bronx', 'Boro Zone'),
        (186, 'Penn Station/Madison Sq West', 'Manhattan', 'Yellow Zone'),
        (187, 'Port Richmond', 'Staten Island', 'Boro Zone'),
        (188, 'Prospect-Lefferts Gardens', 'Brooklyn', 'Boro Zone'),
        (189, 'Prospect Heights', 'Brooklyn', 'Boro Zone'),
        (190, 'Prospect Park', 'Brooklyn', 'Boro Zone'),
        (191, 'Queens Village', 'Queens', 'Boro Zone'),
        (192, 'Queensboro Hill', 'Queens', 'Boro Zone'),
        (193, 'Queensbridge/Ravenswood', 'Queens', 'Boro Zone'),
        (194, 'Randalls Island', 'Manhattan', 'Yellow Zone'),
        (195, 'Red Hook', 'Brooklyn', 'Boro Zone'),
        (196, 'Rego Park', 'Queens', 'Boro Zone'),
        (197, 'Richmond Hill', 'Queens', 'Boro Zone'),
        (198, 'Ridgewood', 'Queens', 'Boro Zone'),
        (199, 'Rikers Island', 'Bronx', 'Boro Zone'),
        (200, 'Riverdale/North Riverdale/Fieldston', 'Bronx', 'Boro Zone'),
        (201, 'Rockaway Park', 'Queens', 'Boro Zone'),
        (202, 'Roosevelt Island', 'Manhattan', 'Boro Zone'),
        (203, 'Rosedale', 'Queens', 'Boro Zone'),
        (204, 'Rossville/Woodrow', 'Staten Island', 'Boro Zone'),
        (205, 'Saint Albans', 'Queens', 'Boro Zone'),
        (206, 'Saint George/New Brighton', 'Staten Island', 'Boro Zone'),
        (207, 'Saint Michaels Cemetery/Woodside', 'Queens', 'Boro Zone'),
        (208, 'Schuylerville/Edgewater Park', 'Bronx', 'Boro Zone'),
        (209, 'Seaport', 'Manhattan', 'Yellow Zone'),
        (210, 'Sheepshead Bay', 'Brooklyn', 'Boro Zone'),
        (211, 'SoHo', 'Manhattan', 'Yellow Zone'),
        (212, 'Soundview/Bruckner', 'Bronx', 'Boro Zone'),
        (213, 'Soundview/Castle Hill', 'Bronx', 'Boro Zone'),
        (214, 'South Beach/Dongan Hills', 'Staten Island', 'Boro Zone'),
        (215, 'South Jamaica', 'Queens', 'Boro Zone'),
        (216, 'South Ozone Park', 'Queens', 'Boro Zone'),
        (217, 'South Williamsburg', 'Brooklyn', 'Boro Zone'),
        (218, 'Springfield Gardens North', 'Queens', 'Boro Zone'),
        (219, 'Springfield Gardens South', 'Queens', 'Boro Zone'),
        (220, 'Spuyten Duyvil/Kingsbridge', 'Bronx', 'Boro Zone'),
        (221, 'Stapleton', 'Staten Island', 'Boro Zone'),
        (222, 'Starrett City', 'Brooklyn', 'Boro Zone'),
        (223, 'Steinway', 'Queens', 'Boro Zone'),
        (224, 'Stuy Town/Peter Cooper Village', 'Manhattan', 'Yellow Zone'),
        (225, 'Stuyvesant Heights', 'Brooklyn', 'Boro Zone'),
        (226, 'Sunnyside', 'Queens', 'Boro Zone'),
        (227, 'Sunset Park East', 'Brooklyn', 'Boro Zone'),
        (228, 'Sunset Park West', 'Brooklyn', 'Boro Zone'),
        (229, 'Sutton Place/Turtle Bay North', 'Manhattan', 'Yellow Zone'),
        (230, 'Times Sq/Theatre District', 'Manhattan', 'Yellow Zone'),
        (231, 'TriBeCa/Civic Center', 'Manhattan', 'Yellow Zone'),
        (232, 'Two Bridges/Seward Park', 'Manhattan', 'Yellow Zone'),
        (233, 'UN/Turtle Bay South', 'Manhattan', 'Yellow Zone'),
        (234, 'Union Sq', 'Manhattan', 'Yellow Zone'),
        (235, 'University Heights/Morris Heights', 'Bronx', 'Boro Zone'),
        (236, 'Upper East Side North', 'Manhattan', 'Yellow Zone'),
        (237, 'Upper East Side South', 'Manhattan', 'Yellow Zone'),
        (238, 'Upper West Side North', 'Manhattan', 'Yellow Zone'),
        (239, 'Upper West Side South', 'Manhattan', 'Yellow Zone'),
        (240, 'Van Cortlandt Park', 'Bronx', 'Boro Zone'),
        (241, 'Van Cortlandt Village', 'Bronx', 'Boro Zone'),
        (242, 'Van Nest/Morris Park', 'Bronx', 'Boro Zone'),
        (243, 'Washington Heights North', 'Manhattan', 'Boro Zone'),
        (244, 'Washington Heights South', 'Manhattan', 'Boro Zone'),
        (245, 'West Brighton', 'Staten Island', 'Boro Zone'),
        (246, 'West Chelsea/Hudson Yards', 'Manhattan', 'Yellow Zone'),
        (247, 'West Concourse', 'Bronx', 'Boro Zone'),
        (248, 'West Farms/Bronx River', 'Bronx', 'Boro Zone'),
        (249, 'West Village', 'Manhattan', 'Yellow Zone'),
        (250, 'Westchester Village/Unionport', 'Bronx', 'Boro Zone'),
        (251, 'Westerleigh', 'Staten Island', 'Boro Zone'),
        (252, 'Whitestone', 'Queens', 'Boro Zone'),
        (253, 'Willets Point', 'Queens', 'Boro Zone'),
        (254, 'Williamsbridge/Olinville', 'Bronx', 'Boro Zone'),
        (255, 'Williamsburg (North Side)', 'Brooklyn', 'Boro Zone'),
        (256, 'Williamsburg (South Side)', 'Brooklyn', 'Boro Zone'),
        (257, 'Windsor Terrace', 'Brooklyn', 'Boro Zone'),
        (258, 'Woodhaven', 'Queens', 'Boro Zone'),
        (259, 'Woodlawn/Wakefield', 'Bronx', 'Boro Zone'),
        (260, 'Woodside', 'Queens', 'Boro Zone'),
        (261, 'World Trade Center', 'Manhattan', 'Yellow Zone'),
        (262, 'Yorkville East', 'Manhattan', 'Yellow Zone'),
        (263, 'Yorkville West', 'Manhattan', 'Yellow Zone'),
        (264, 'N/A', 'Unknown', 'N/A'),
        (265, 'Outside of NYC', 'N/A', 'N/A')
        ) AS v (location_id, zone, borough, service_zone);

        -- ---- 2.4 dim_platform : observed platforms only --------------------
        -- Mirrors the DuckDB build (SELECT DISTINCT platform, service_type).
        DELETE FROM dbo.dim_platform;

        INSERT INTO dbo.dim_platform (platform, service_type)
        SELECT DISTINCT s.platform, s.service_type
        FROM dbo.stg_trips AS s
        WHERE s.platform IS NOT NULL
          AND s.service_type IS NOT NULL;

        -- dim_weather is NOT truncated: it is an external reference load
        -- (Open-Meteo ERA5 from data/processed/marts/weather_hourly.parquet).
        -- The trip load left-joins it, so weather columns degrade to NULL when
        -- the dimension has not been loaded -- the same graceful degradation
        -- the Python pipeline implements.
        IF NOT EXISTS (SELECT 1 FROM dbo.dim_weather)
        BEGIN
            PRINT 'WARNING: dim_weather is empty. Weather columns on fact_trips will be NULL and the weather mart will be empty.';
        END

        -- =====================================================================
        -- STEP 3 : REJECTION WATERFALL -> fact_trips
        -- =====================================================================
        SELECT @rows_in = COUNT_BIG(*) FROM dbo.stg_trips;

        -- The first-match order below is EXACTLY src/data_cleaning.py::
        -- BASE_REJECTION_RULES with the analysis window injected in position 2,
        -- so every rejection reason names the same rule the Python audit names.
        --
        -- The projection below carries the 29 canonical columns forward by name
        -- (no SELECT * anywhere in this repository), then adds every derived
        -- column and the first-match rejection reason.
        ;WITH enriched AS (
            SELECT  s.service_type,
                    s.hvfhv_license_num,
                    s.platform,
                    s.request_datetime,
                    s.on_scene_datetime,
                    s.pickup_datetime,
                    s.dropoff_datetime,
                    s.pu_location_id,
                    s.do_location_id,
                    s.trip_miles,
                    s.trip_time_mins,
                    s.base_passenger_fare,
                    s.tolls,
                    s.bcf,
                    s.sales_tax,
                    s.congestion_surcharge,
                    s.airport_fee,
                    s.tips,
                    s.driver_pay,
                    s.cbd_congestion_fee,
                    s.total_amount,
                    s.shared_request_flag,
                    s.shared_match_flag,
                    s.wav_request_flag,
                    s.wav_match_flag,
                    s.access_a_ride_flag,
                    s.passenger_count,
                    s.payment_type,
                    s.source_file,
                    -- Speed is undefined at zero distance: NULL, never a divide-by-zero.
                    CASE WHEN s.trip_miles > 0 AND s.trip_time_mins > 0
                         THEN s.trip_miles / (s.trip_time_mins / 60.0)
                    END AS speed_mph,
                    -- 264 = Unknown, 265 = Outside NYC: retained, flagged, excluded from rankings.
                    CASE WHEN s.pu_location_id IN (264, 265) OR s.do_location_id IN (264, 265)
                         THEN 1 ELSE 0 END AS is_unknown_zone,
                    DATEPART(HOUR, s.pickup_datetime)                                  AS pickup_hour,
                    -- 0 = MONDAY. DATEPART(WEEKDAY) depends on @@DATEFIRST, so the
                    -- shift by @@DATEFIRST makes the result deterministic for any
                    -- session setting: (weekday + datefirst - 2) mod 7 -> 0 = Monday.
                    ((DATEPART(WEEKDAY, s.pickup_datetime) + @@DATEFIRST - 2) % 7)      AS pickup_dow,
                    CAST(s.pickup_datetime AS DATE)                                    AS pickup_date,
                    DATEPART(MONTH, s.pickup_datetime)                                 AS pickup_month,
                    DATEPART(YEAR, s.pickup_datetime)                                  AS pickup_year,
                    CONVERT(VARCHAR(7), s.pickup_datetime, 126)                        AS pickup_period,
                    -- Real deadhead proxy: request -> pickup, HVFHV only.
                    CASE WHEN s.request_datetime IS NOT NULL
                              AND s.request_datetime <= s.pickup_datetime
                         THEN CAST(DATEDIFF(SECOND, s.request_datetime, s.pickup_datetime) AS FLOAT) / 60.0
                    END AS approach_minutes,
                    CASE WHEN s.on_scene_datetime IS NOT NULL
                              AND s.on_scene_datetime <= s.pickup_datetime
                         THEN CAST(DATEDIFF(SECOND, s.on_scene_datetime, s.pickup_datetime) AS FLOAT) / 60.0
                    END AS on_scene_wait_minutes,
                    -- Gross booking value as the TLC defines it.
                    s.base_passenger_fare
                        + COALESCE(s.congestion_surcharge, 0)
                        + COALESCE(s.airport_fee, 0)                                   AS platform_gross,
                    CASE
                        WHEN s.pickup_datetime IS NULL OR s.dropoff_datetime IS NULL
                            THEN 'missing_timestamp'
                        WHEN s.pickup_datetime < @window_start OR s.pickup_datetime >= @window_end
                            THEN 'timestamp_outside_window'
                        WHEN s.pu_location_id IS NULL
                             OR s.pu_location_id < 1 OR s.pu_location_id > 265
                            THEN 'invalid_pickup_zone'
                        WHEN s.do_location_id IS NULL
                             OR s.do_location_id < 1 OR s.do_location_id > 265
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
                        -- The divisor is NULLIF-guarded so the predicate is safe even
                        -- if the optimiser evaluates it before the trip_time_mins > 0
                        -- guard. The two guards are exactly the Python predicates.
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
        )
        INSERT INTO dbo.fact_trips (
            service_type, hvfhv_license_num, platform,
            request_datetime, on_scene_datetime, pickup_datetime, dropoff_datetime,
            pu_location_id, do_location_id, trip_miles, trip_time_mins,
            base_passenger_fare, tolls, bcf, sales_tax, congestion_surcharge,
            airport_fee, tips, driver_pay, cbd_congestion_fee, total_amount,
            shared_request_flag, shared_match_flag, wav_request_flag,
            wav_match_flag, access_a_ride_flag, passenger_count, payment_type,
            source_file,
            speed_mph, is_unknown_zone,
            pickup_hour, pickup_dow, pickup_isodow, pickup_month, pickup_year,
            pickup_date, pickup_period, day_name,
            pickup_zone, pickup_borough, dropoff_zone, dropoff_borough,
            time_slot, is_weekend, is_rush_hour, is_airport_pickup,
            is_airport_dropoff, is_manhattan_pickup,
            revenue_per_min, revenue_per_mile, fare_per_mile, tip_ratio,
            tip_ratio_total, platform_gross, take_rate, approach_minutes,
            on_scene_wait_minutes, approach_minutes_capped,
            precipitation, snowfall, temperature_2m, wind_speed_10m,
            is_precipitating, is_adverse, weather_regime
        )
        SELECT
            d.service_type,
            d.hvfhv_license_num,
            d.platform,
            d.request_datetime,
            d.on_scene_datetime,
            d.pickup_datetime,
            d.dropoff_datetime,
            d.pu_location_id,
            d.do_location_id,
            d.trip_miles,
            d.trip_time_mins,
            d.base_passenger_fare,
            COALESCE(d.tolls, 0),
            COALESCE(d.bcf, 0),
            COALESCE(d.sales_tax, 0),
            d.congestion_surcharge,
            d.airport_fee,
            d.tips,
            d.driver_pay,
            COALESCE(d.cbd_congestion_fee, 0),
            d.total_amount,
            d.shared_request_flag,
            d.shared_match_flag,
            d.wav_request_flag,
            d.wav_match_flag,
            d.access_a_ride_flag,
            d.passenger_count,
            d.payment_type,
            d.source_file,
            d.speed_mph,
            d.is_unknown_zone,
            d.pickup_hour,
            d.pickup_dow,
            d.pickup_dow + 1,                                    -- ISO: 1 = Monday .. 7 = Sunday
            d.pickup_month,
            d.pickup_year,
            d.pickup_date,
            d.pickup_period,
            CASE d.pickup_dow
                 WHEN 0 THEN 'Monday'   WHEN 1 THEN 'Tuesday'  WHEN 2 THEN 'Wednesday'
                 WHEN 3 THEN 'Thursday' WHEN 4 THEN 'Friday'   WHEN 5 THEN 'Saturday'
                 ELSE 'Sunday' END,
            zpu.zone,
            zpu.borough,
            zdo.zone,
            zdo.borough,
            CASE WHEN d.pickup_hour BETWEEN 0  AND 4  THEN 'Late Night'
                 WHEN d.pickup_hour BETWEEN 5  AND 8  THEN 'Early Morning'
                 WHEN d.pickup_hour BETWEEN 9  AND 15 THEN 'Midday'
                 WHEN d.pickup_hour BETWEEN 16 AND 19 THEN 'Rush Hour'
                 ELSE 'Evening' END,
            CASE WHEN d.pickup_dow IN (5, 6) THEN 1 ELSE 0 END,
            CASE WHEN d.pickup_dow NOT IN (5, 6)
                      AND (d.pickup_hour BETWEEN 7 AND 9 OR d.pickup_hour BETWEEN 16 AND 19)
                 THEN 1 ELSE 0 END,
            CASE WHEN d.pu_location_id IN (1, 132, 138) THEN 1 ELSE 0 END,
            CASE WHEN d.do_location_id IN (1, 132, 138) THEN 1 ELSE 0 END,
            CASE WHEN zpu.borough = 'Manhattan' THEN 1 ELSE 0 END,
            CAST(d.driver_pay AS FLOAT) / NULLIF(d.trip_time_mins, 0),
            CAST(d.driver_pay AS FLOAT) / NULLIF(d.trip_miles, 0),
            CAST(d.base_passenger_fare AS FLOAT) / NULLIF(d.trip_miles, 0),
            CAST(d.tips AS FLOAT) / NULLIF(CAST(d.base_passenger_fare AS FLOAT), 0),
            CAST(d.tips AS FLOAT) / NULLIF(CAST(d.total_amount AS FLOAT), 0),
            d.platform_gross,
            -- take_rate is a platform metric: NULL for yellow, never 0.
            CASE WHEN d.service_type = 'hvfhv'
                 THEN 1 - CAST(d.driver_pay AS FLOAT)
                          / NULLIF(CAST(d.platform_gross AS FLOAT), 0)
            END,
            d.approach_minutes,
            d.on_scene_wait_minutes,
            CASE WHEN d.approach_minutes IS NULL THEN NULL
                 WHEN d.approach_minutes > 60 THEN 60
                 ELSE d.approach_minutes END,
            w.precipitation,
            w.snowfall,
            w.temperature_2m,
            w.wind_speed_10m,
            w.is_precipitating,
            w.is_adverse,
            w.weather_regime
        FROM enriched AS d
        INNER JOIN dbo.dim_zone AS zpu ON zpu.location_id = d.pu_location_id
        INNER JOIN dbo.dim_zone AS zdo ON zdo.location_id = d.do_location_id
        LEFT JOIN dbo.dim_weather AS w
               ON w.weather_date = d.pickup_date
              AND w.weather_hour = d.pickup_hour
        WHERE d.reason IS NULL;

        SET @rows_out = @@ROWCOUNT;
        PRINT CONCAT('STEP 3: ', @rows_out, ' trips loaded into dbo.fact_trips (staged rows: ', @rows_in, ').');

        -- =====================================================================
        -- STEP 4 : REBUILD THE AGGREGATE FACTS
        -- =====================================================================

        -- ---- 4.1 fact_zone_hour : zone x date x hour ------------------------
        -- Restricted to the 263 real zones; 264/265 stay in fact_trips only.
        INSERT INTO dbo.fact_zone_hour (
            pu_location_id, pickup_date, pickup_hour, pickup_dow, trips,
            driver_pay, tips, base_fare, trip_minutes, trip_miles,
            avg_speed_mph, avg_take_rate, avg_revenue_per_min,
            avg_precipitation, any_precipitation
        )
        SELECT  f.pu_location_id,
                f.pickup_date,
                f.pickup_hour,
                f.pickup_dow,
                COUNT_BIG(*),
                CAST(SUM(f.driver_pay) AS FLOAT),
                CAST(SUM(COALESCE(f.tips, 0)) AS FLOAT),
                CAST(SUM(f.base_passenger_fare) AS FLOAT),
                CAST(SUM(f.trip_time_mins) AS FLOAT),
                CAST(SUM(f.trip_miles) AS FLOAT),
                CAST(AVG(f.speed_mph) AS FLOAT),
                -- Ratio of sums, not a mean of ratios: a mean of per-trip take-rates is
                -- dominated by trips whose fare base is near the materiality floor.
                CAST(1 - CAST(SUM(f.driver_pay - COALESCE(f.tolls, 0)) AS FLOAT)
                         / NULLIF(CAST(SUM(f.platform_gross) AS FLOAT), 0) AS FLOAT),
                CAST(AVG(f.revenue_per_min) AS FLOAT),
                CAST(AVG(f.precipitation) AS FLOAT),
                MAX(f.is_precipitating)
        FROM dbo.fact_trips AS f
        WHERE f.pu_location_id BETWEEN 1 AND 263
        GROUP BY f.pu_location_id, f.pickup_date, f.pickup_hour, f.pickup_dow;

        PRINT CONCAT('STEP 4.1: ', (SELECT COUNT_BIG(*) FROM dbo.fact_zone_hour), ' rows in dbo.fact_zone_hour.');

        -- ---- 4.2 fact_zone_dow_hour : zone x day-of-week x hour -------------
        INSERT INTO dbo.fact_zone_dow_hour (
            pu_location_id, pickup_dow, pickup_hour, trips,
            driver_pay, avg_speed_mph, avg_revenue_per_min, avg_trip_mins
        )
        SELECT  f.pu_location_id,
                f.pickup_dow,
                f.pickup_hour,
                COUNT_BIG(*),
                CAST(SUM(f.driver_pay) AS FLOAT),
                CAST(AVG(f.speed_mph) AS FLOAT),
                CAST(AVG(f.revenue_per_min) AS FLOAT),
                CAST(AVG(f.trip_time_mins) AS FLOAT)
        FROM dbo.fact_trips AS f
        WHERE f.pu_location_id BETWEEN 1 AND 263
        GROUP BY f.pu_location_id, f.pickup_dow, f.pickup_hour;

        PRINT CONCAT('STEP 4.2: ', (SELECT COUNT_BIG(*) FROM dbo.fact_zone_dow_hour), ' rows in dbo.fact_zone_dow_hour.');

        -- ---- 4.3 fact_platform_daily : platform x date ----------------------
        INSERT INTO dbo.fact_platform_daily (
            platform, service_type, pickup_date, trips, driver_pay, tips,
            base_fare, avg_take_rate, avg_revenue_per_min, avg_approach_minutes
        )
        SELECT  f.platform,
                f.service_type,
                f.pickup_date,
                COUNT_BIG(*),
                CAST(SUM(f.driver_pay) AS FLOAT),
                CAST(SUM(COALESCE(f.tips, 0)) AS FLOAT),
                CAST(SUM(f.base_passenger_fare) AS FLOAT),
                CAST(1 - CAST(SUM(f.driver_pay - COALESCE(f.tolls, 0)) AS FLOAT)
                         / NULLIF(CAST(SUM(f.platform_gross) AS FLOAT), 0) AS FLOAT),
                CAST(AVG(f.revenue_per_min) AS FLOAT),
                CAST(AVG(f.approach_minutes) AS FLOAT)
        FROM dbo.fact_trips AS f
        GROUP BY f.platform, f.service_type, f.pickup_date;

        PRINT CONCAT('STEP 4.3: ', (SELECT COUNT_BIG(*) FROM dbo.fact_platform_daily), ' rows in dbo.fact_platform_daily.');

        -- =====================================================================
        -- STEP 5 : REBUILD fact_zone_score (deadhead-aware composite score)
        -- =====================================================================
        -- S_z = 0.55 * norm(earnings_per_working_min)
        --     + 0.20 * norm(avg_tip_ratio)
        --     + 0.25 * norm(demand_density_factor)
        --
        -- earnings_per_working_min = (base_pay_total + tips_total)
        --                            / (trip_minutes_total
        --                               + expected_deadhead_mins * total_trips)
        --
        -- driver_pay_total already includes tips, so base_pay_total is driver pay
        -- NET of tips and the numerator adds tips back exactly once.
        --
        -- The window is the observed pickup span of the fact, in hours, and it
        -- drives pickups_per_hour. PERCENTILE_CONT needs a sort per partition:
        -- it is the expensive step of this procedure, by design.
        --
        -- The score is built as a chain of CTEs (merged -> scored -> paid ->
        -- earnings -> normalised -> composed -> ranked -> flagged_zones). Each
        -- level carries the previous one forward with `SELECT <alias>.*` and
        -- adds exactly one concept, which keeps every formula readable on its
        -- own line. Those carry-forward projections are the only `alias.*`
        -- projections in the repository: the analytical queries in script 03
        -- name every column.
        SELECT @observed_hours = CAST(
                   CASE WHEN ISNULL(DATEDIFF(HOUR, MIN(f.pickup_datetime), MAX(f.pickup_datetime)), 0) < 1
                        THEN 1
                        ELSE DATEDIFF(HOUR, MIN(f.pickup_datetime), MAX(f.pickup_datetime))
                   END AS FLOAT)
        FROM dbo.fact_trips AS f;

        ;WITH zone_agg AS (
            SELECT  f.pu_location_id,
                    COUNT_BIG(*)                                        AS total_trips,
                    CAST(SUM(f.driver_pay) AS FLOAT)                    AS driver_pay_total,
                    CAST(SUM(COALESCE(f.tips, 0)) AS FLOAT)             AS tips_total,
                    CAST(SUM(f.trip_time_mins) AS FLOAT)                AS trip_minutes_total,
                    CAST(SUM(f.trip_miles) AS FLOAT)                    AS trip_miles_total,
                    CAST(AVG(f.driver_pay) AS FLOAT)                    AS avg_driver_pay,
                    CAST(AVG(f.base_passenger_fare) AS FLOAT)           AS avg_fare,
                    CAST(AVG(f.revenue_per_min) AS FLOAT)               AS avg_revenue_per_min,
                    CAST(AVG(f.revenue_per_mile) AS FLOAT)              AS avg_revenue_per_mile,
                    CAST(AVG(f.tip_ratio) AS FLOAT)                     AS avg_tip_ratio,
                    CAST(AVG(f.speed_mph) AS FLOAT)                     AS avg_speed_mph,
                    CAST(STDEVP(f.revenue_per_min) AS FLOAT)            AS std_revenue_per_min
            FROM dbo.fact_trips AS f
            WHERE f.pu_location_id BETWEEN 1 AND 263
            GROUP BY f.pu_location_id
        ),
        zone_pct AS (
            -- PERCENTILE_CONT is a window function, so it is evaluated in the
            -- inner query and collapsed with MAX in the outer one.
            SELECT  x.pu_location_id,
                    MAX(x.median_duration_mins) AS median_duration_mins,
                    MAX(x.p75_fare)             AS p75_fare
            FROM (
                SELECT  f.pu_location_id,
                        PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY f.trip_time_mins)
                            OVER (PARTITION BY f.pu_location_id)  AS median_duration_mins,
                        PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY f.base_passenger_fare)
                            OVER (PARTITION BY f.pu_location_id)  AS p75_fare
                FROM dbo.fact_trips AS f
                WHERE f.pu_location_id BETWEEN 1 AND 263
            ) AS x
            GROUP BY x.pu_location_id
        ),
        deadhead AS (
            -- Measured deadhead: HVFHV approach time (pickup - request) per zone.
            SELECT  y.pu_location_id,
                    MAX(y.median_approach_mins)     AS median_approach_mins,
                    MAX(y.p90_approach_mins)        AS p90_approach_mins,
                    MAX(y.pct_approach_over_10min)  AS pct_approach_over_10min
            FROM (
                SELECT  f.pu_location_id,
                        PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY f.approach_minutes)
                            OVER (PARTITION BY f.pu_location_id) AS median_approach_mins,
                        PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY f.approach_minutes)
                            OVER (PARTITION BY f.pu_location_id) AS p90_approach_mins,
                        AVG(CASE WHEN f.approach_minutes > 10 THEN 1.0 ELSE 0.0 END)
                            OVER (PARTITION BY f.pu_location_id) AS pct_approach_over_10min
                FROM dbo.fact_trips AS f
                WHERE f.pu_location_id BETWEEN 1 AND 263
                  AND f.service_type = 'hvfhv'
                  AND f.approach_minutes IS NOT NULL
            ) AS y
            GROUP BY y.pu_location_id
        ),
        deadhead_city AS (
            -- Citywide fallback = median of the per-zone medians (3.0 if there is
            -- no HVFHV data at all), matching src/feature_engineering.py.
            SELECT MAX(x.citywide_median) AS citywide_median
            FROM (
                SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY d.median_approach_mins)
                           OVER () AS citywide_median
                FROM deadhead AS d
            ) AS x
        ),
        merged AS (
            SELECT  a.pu_location_id,
                    a.total_trips,
                    a.driver_pay_total,
                    a.tips_total,
                    a.trip_minutes_total,
                    a.trip_miles_total,
                    a.avg_driver_pay,
                    a.avg_fare,
                    a.avg_revenue_per_min,
                    a.avg_revenue_per_mile,
                    a.avg_tip_ratio,
                    a.avg_speed_mph,
                    a.std_revenue_per_min,
                    p.median_duration_mins,
                    p.p75_fare,
                    dh.median_approach_mins,
                    dh.p90_approach_mins,
                    dh.pct_approach_over_10min,
                    c.citywide_median,
                    CAST(a.total_trips AS FLOAT) / @observed_hours AS pickups_per_hour,
                    CAST(AVG(CAST(a.total_trips AS FLOAT)) OVER () AS FLOAT) AS mean_zone_trips
            FROM zone_agg AS a
            INNER JOIN zone_pct AS p ON p.pu_location_id = a.pu_location_id
            LEFT JOIN deadhead AS dh ON dh.pu_location_id = a.pu_location_id
            CROSS JOIN deadhead_city AS c
        ),
        scored AS (
            SELECT  m.*,
                    -- Clip to the published 0.25 .. 30 minute band, then round,
                    -- exactly as the Python feature stage does.
                    CAST(ROUND(CASE WHEN COALESCE(m.median_approach_mins, m.citywide_median, 3.0) < 0.25
                                    THEN 0.25
                                    WHEN COALESCE(m.median_approach_mins, m.citywide_median, 3.0) > 30.0
                                    THEN 30.0
                                    ELSE COALESCE(m.median_approach_mins, m.citywide_median, 3.0)
                               END, 2) AS FLOAT) AS expected_deadhead_mins,
                    -- Demand density: zone volume against the citywide per-zone mean.
                    CAST(CASE WHEN (m.total_trips / NULLIF(m.mean_zone_trips, 0)) < 0.05 THEN 0.05
                              WHEN (m.total_trips / NULLIF(m.mean_zone_trips, 0)) > 10.0 THEN 10.0
                              ELSE (m.total_trips / NULLIF(m.mean_zone_trips, 0))
                         END AS FLOAT) AS demand_density_factor
            FROM merged AS m
        ),
        paid AS (
            SELECT  s.*,
                    -- driver_pay already includes tips: split, then add back once.
                    CASE WHEN s.driver_pay_total - s.tips_total < 0 THEN 0
                         ELSE s.driver_pay_total - s.tips_total END AS base_pay_total
            FROM scored AS s
        ),
        earnings AS (
            SELECT  p.*,
                    CAST(ROUND((p.base_pay_total + p.tips_total)
                               / NULLIF(p.trip_minutes_total
                                        + p.expected_deadhead_mins * p.total_trips, 0), 4) AS FLOAT)
                        AS earnings_per_working_min
            FROM paid AS p
        ),
        normalised AS (
            -- Min-max normalisation over all 261 scored zones so that one
            -- component cannot dominate by unit magnitude alone. A constant
            -- component normalises to 1.0, as in the Python implementation.
            SELECT  e.*,
                    CASE WHEN MAX(e.earnings_per_working_min) OVER () = MIN(e.earnings_per_working_min) OVER ()
                         THEN 1.0
                         ELSE (e.earnings_per_working_min - MIN(e.earnings_per_working_min) OVER ())
                              / NULLIF(MAX(e.earnings_per_working_min) OVER ()
                                       - MIN(e.earnings_per_working_min) OVER (), 0)
                    END AS norm_earnings,
                    CASE WHEN MAX(e.avg_tip_ratio) OVER () = MIN(e.avg_tip_ratio) OVER ()
                         THEN 1.0
                         ELSE (e.avg_tip_ratio - MIN(e.avg_tip_ratio) OVER ())
                              / NULLIF(MAX(e.avg_tip_ratio) OVER () - MIN(e.avg_tip_ratio) OVER (), 0)
                    END AS norm_tip,
                    CASE WHEN MAX(e.demand_density_factor) OVER () = MIN(e.demand_density_factor) OVER ()
                         THEN 1.0
                         ELSE (e.demand_density_factor - MIN(e.demand_density_factor) OVER ())
                              / NULLIF(MAX(e.demand_density_factor) OVER ()
                                       - MIN(e.demand_density_factor) OVER (), 0)
                    END AS norm_density
            FROM earnings AS e
        ),
        composed AS (
            SELECT  n.*,
                    CAST(ROUND(0.55 * n.norm_earnings
                               + 0.20 * n.norm_tip
                               + 0.25 * n.norm_density, 6) AS FLOAT) AS composite_score
            FROM normalised AS n
        ),
        ranked AS (
            SELECT  c.*,
                    ROW_NUMBER() OVER (ORDER BY c.composite_score DESC, c.pu_location_id ASC) AS zone_rank,
                    ROW_NUMBER() OVER (ORDER BY c.expected_deadhead_mins ASC, c.pu_location_id ASC) AS wait_rank
            FROM composed AS c
        ),
        flagged_zones AS (
            SELECT  r.*,
                    z.zone,
                    z.borough,
                    CAST(CASE WHEN z.borough <> 'EWR' THEN 1 ELSE 0 END AS BIT) AS is_nyc_zone,
                    CAST(CASE WHEN r.total_trips >= 250 AND z.borough <> 'EWR'
                              THEN 1 ELSE 0 END AS BIT) AS eligible_for_ranking
            FROM ranked AS r
            INNER JOIN dbo.dim_zone AS z ON z.location_id = r.pu_location_id
        )
        INSERT INTO dbo.fact_zone_score (
            pu_location_id, zone, borough, total_trips, driver_pay_total, tips_total,
            trip_minutes_total, trip_miles_total, avg_driver_pay, avg_fare,
            avg_revenue_per_min, avg_revenue_per_mile, avg_tip_ratio, avg_speed_mph,
            median_duration_mins, p75_fare, std_revenue_per_min,
            expected_deadhead_mins, p_no_trip_within_10min, p90_approach_mins,
            pickups_per_hour, wait_rank, base_pay_total, demand_density_factor,
            earnings_per_working_min, earnings_per_working_hour, composite_score,
            zone_rank, is_nyc_zone, eligible_for_ranking, rank_eligible
        )
        SELECT  z.pu_location_id,
                z.zone,
                z.borough,
                z.total_trips,
                z.driver_pay_total,
                z.tips_total,
                z.trip_minutes_total,
                z.trip_miles_total,
                z.avg_driver_pay,
                z.avg_fare,
                z.avg_revenue_per_min,
                z.avg_revenue_per_mile,
                z.avg_tip_ratio,
                z.avg_speed_mph,
                z.median_duration_mins,
                z.p75_fare,
                z.std_revenue_per_min,
                z.expected_deadhead_mins,
                z.pct_approach_over_10min,
                z.p90_approach_mins,
                z.pickups_per_hour,
                CAST(z.wait_rank AS INT),
                z.base_pay_total,
                z.demand_density_factor,
                z.earnings_per_working_min,
                CAST(ROUND(z.earnings_per_working_min * 60, 2) AS FLOAT),
                z.composite_score,
                CAST(z.zone_rank AS INT),
                z.is_nyc_zone,
                z.eligible_for_ranking,
                -- Sequential rank inside the eligible subset (five boroughs and
                -- at least 250 trips); NULL when the zone is not eligible.
                CAST(CASE WHEN z.eligible_for_ranking = 1
                          THEN ROW_NUMBER() OVER (PARTITION BY z.eligible_for_ranking
                                                  ORDER BY z.composite_score DESC, z.pu_location_id ASC)
                     END AS INT)
        FROM flagged_zones AS z;

        PRINT CONCAT('STEP 5: ', (SELECT COUNT_BIG(*) FROM dbo.fact_zone_score), ' rows in dbo.fact_zone_score.');

        -- =====================================================================
        -- STEP 6 : WATERFALL RECOMPUTED FROM STAGING + HARD ASSERTION
        -- =====================================================================
        -- The first-match CASE below is textually identical to STEP 3 (a T-SQL
        -- CTE cannot be shared across statements). The assertion that follows is
        -- what keeps the two honest: if the RETAINED bucket ever stopped
        -- equalling the fact row count, the load fails instead of publishing a
        -- waterfall that contradicts the data.
        ;WITH flagged AS (
            SELECT  s.pickup_datetime,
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
                        WHEN s.pickup_datetime < @window_start OR s.pickup_datetime >= @window_end
                            THEN 'timestamp_outside_window'
                        WHEN s.pu_location_id IS NULL
                             OR s.pu_location_id < 1 OR s.pu_location_id > 265
                            THEN 'invalid_pickup_zone'
                        WHEN s.do_location_id IS NULL
                             OR s.do_location_id < 1 OR s.do_location_id > 265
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
        )
        INSERT INTO @waterfall (reason, row_count)
        SELECT  COALESCE(f.reason, 'RETAINED'), COUNT_BIG(*)
        FROM flagged AS f
        GROUP BY f.reason;

        SELECT @retained = w.row_count
        FROM @waterfall AS w
        WHERE w.reason = 'RETAINED';

        IF @retained IS NULL SET @retained = 0;

        IF @retained <> @rows_out
        BEGIN
            THROW 50003, 'usp_load_tlc_warehouse: waterfall reconciliation failed -- the RETAINED bucket does not equal the number of rows loaded into dbo.fact_trips.', 1;
        END

        -- =====================================================================
        -- STEP 7 : CONSUME STAGING
        -- =====================================================================
        IF @keep_staging = 0
        BEGIN
            TRUNCATE TABLE dbo.stg_trips;
            PRINT 'STEP 7: dbo.stg_trips truncated (the staged rows have been consumed).';
        END
        ELSE
        BEGIN
            PRINT 'STEP 7: dbo.stg_trips retained (@keep_staging = 1) -- query 13 is reproducible.';
        END

        COMMIT TRANSACTION;
    END TRY
    BEGIN CATCH
        IF XACT_STATE() <> 0
        BEGIN
            ROLLBACK TRANSACTION;
        END

        PRINT CONCAT('LOAD FAILED after ', DATEDIFF(MILLISECOND, @started_at, SYSUTCDATETIME()), ' ms. Transaction rolled back.');
        THROW;
    END CATCH

    -- =====================================================================
    -- STEP 8 : RECONCILIATION REPORT (after COMMIT, so it reads committed data)
    -- =====================================================================
    -- 8.1  The rejection waterfall: exact, order-dependent, and it sums to
    --      rows_in. RETAINED is printed first, then the rejections by volume,
    --      the same presentation the Python audit uses.
    SELECT  w.reason,
            w.row_count,
            CAST(100.0 * w.row_count / NULLIF(@rows_in, 0) AS DECIMAL(9,6)) AS share_pct,
            CASE w.reason
                WHEN 'RETAINED'                 THEN 'Passed every rule.'
                WHEN 'missing_timestamp'        THEN 'Pickup or dropoff timestamp is null.'
                WHEN 'timestamp_outside_window' THEN 'Pickup timestamp outside the published analysis window (stray record).'
                WHEN 'invalid_pickup_zone'      THEN 'Pickup LocationID outside the 1..265 TLC domain.'
                WHEN 'invalid_dropoff_zone'     THEN 'Dropoff LocationID outside the 1..265 TLC domain.'
                WHEN 'negative_fare'            THEN 'Negative fare, total or driver pay (refund / chargeback / voided trip).'
                WHEN 'fare_above_ceiling'       THEN 'Base fare above USD 2,000 (data-entry or unit error).'
                WHEN 'nonpositive_duration'     THEN 'Trip duration zero, negative or null.'
                WHEN 'duration_below_1_min'     THEN 'Trip shorter than 1 minute (cancelled / mis-dispatched).'
                WHEN 'duration_above_180_min'   THEN 'Trip longer than 180 minutes (forgotten meter).'
                WHEN 'negative_distance'        THEN 'Negative trip distance.'
                WHEN 'distance_above_150_miles' THEN 'Trip distance above 150 miles (outside plausible NYC range).'
                WHEN 'speed_above_80_mph'       THEN 'Average speed above 80 mph (GPS or timer fault).'
                WHEN 'speed_below_0.5_mph'      THEN 'Average speed below 0.5 mph on a positive-distance trip.'
                WHEN 'zero_distance_long_trip'  THEN 'Zero distance with more than 30 minutes elapsed (stuck meter).'
                ELSE 'Unclassified reason -- investigate.'
            END AS description
    FROM @waterfall AS w
    ORDER BY CASE WHEN w.reason = 'RETAINED' THEN 0 ELSE 1 END,
             w.row_count DESC;

    -- 8.2  The proof: rows_in = rows_out + rejected, and every derived fact is
    --      consistent with the trip grain.
    SELECT  @window_start                                                AS window_start,
            @window_end                                                  AS window_end,
            @rows_in                                                     AS rows_in,
            @rows_out                                                    AS rows_out,
            @rows_in - @rows_out                                         AS rows_rejected,
            CAST(100.0 * @rows_out / NULLIF(@rows_in, 0) AS DECIMAL(9,6)) AS retention_pct,
            CASE WHEN @rows_in - @rows_out = (SELECT SUM(w.row_count) FROM @waterfall AS w WHERE w.reason <> 'RETAINED')
                 THEN 'BALANCED' ELSE 'UNBALANCED' END                   AS waterfall_balance,
            (SELECT COUNT_BIG(*) FROM dbo.fact_trips)                    AS fact_trips_rows,
            (SELECT COUNT_BIG(*) FROM dbo.fact_zone_hour)                AS fact_zone_hour_rows,
            (SELECT COUNT_BIG(*) FROM dbo.fact_zone_dow_hour)            AS fact_zone_dow_hour_rows,
            (SELECT COUNT_BIG(*) FROM dbo.fact_platform_daily)           AS fact_platform_daily_rows,
            (SELECT COUNT_BIG(*) FROM dbo.fact_zone_score)               AS fact_zone_score_rows,
            (SELECT COUNT_BIG(*) FROM dbo.dim_zone)                      AS dim_zone_rows,
            (SELECT COUNT_BIG(*) FROM dbo.dim_date)                      AS dim_date_rows,
            (SELECT COUNT_BIG(*) FROM dbo.dim_weather)                   AS dim_weather_rows,
            (SELECT COUNT_BIG(*) FROM dbo.fact_trips AS f
              WHERE f.weather_regime IS NULL)                            AS trips_without_weather,
            CAST(@observed_hours AS DECIMAL(12,2))                       AS observed_hours,
            DATEDIFF(MILLISECOND, @started_at, SYSUTCDATETIME())         AS elapsed_ms;

    RETURN 0;
END;
GO

-- =============================================================================
-- INVOCATION EXAMPLES
-- =============================================================================
-- Full load with the published calendar guard (defaults):
--     EXEC dbo.usp_load_tlc_warehouse;
--
-- Re-run without consuming staging, so query 13 keeps the waterfall available:
--     EXEC dbo.usp_load_tlc_warehouse @keep_staging = 1;
--
-- Load a different window:
--     EXEC dbo.usp_load_tlc_warehouse
--          @window_start = '2025-01-01T00:00:00',
--          @window_end   = '2025-05-01T00:00:00';
-- =============================================================================
PRINT 'Script 02 complete: dbo.usp_load_tlc_warehouse is deployed.';
GO
