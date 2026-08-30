-- ==============================================================================
-- PROYECTO: Optimización de Demanda y Eficiencia Operativa — NYC TLC
-- SCRIPT 02: ETL In-DB — Poblado de Dimensiones y Staging
-- Motor : Microsoft SQL Server 2019+ (T-SQL)
-- ==============================================================================

USE TLC_Data;
GO

-- ==============================================================================
-- SECCIÓN 1: POBLAR DIMENSIONES ESTÁTICAS (Catálogos TLC)
-- ==============================================================================

-- ── Dim_RateCode ─────────────────────────────────────────────────────────────
MERGE dbo.Dim_RateCode AS target
USING (VALUES
    (1, 'Standard Rate',            0),
    (2, 'JFK Airport',              1),
    (3, 'Newark Airport',           1),
    (4, 'Nassau / Westchester',     1),
    (5, 'Negotiated Fare',          0),
    (6, 'Group Ride',               0)
) AS source (RateCodeID, RateCodeDescription, IsSurchargeApplied)
ON target.RateCodeID = source.RateCodeID
WHEN NOT MATCHED THEN
    INSERT (RateCodeID, RateCodeDescription, IsSurchargeApplied)
    VALUES (source.RateCodeID, source.RateCodeDescription, source.IsSurchargeApplied);
GO

-- ── Dim_PaymentType ───────────────────────────────────────────────────────────
MERGE dbo.Dim_PaymentType AS target
USING (VALUES
    (1, 'Credit Card',  1),
    (2, 'Cash',         0),
    (3, 'No Charge',    0),
    (4, 'Dispute',      0),
    (5, 'Unknown',      0),
    (6, 'Voided Trip',  0)
) AS source (PaymentTypeID, PaymentTypeDescription, IsElectronic)
ON target.PaymentTypeID = source.PaymentTypeID
WHEN NOT MATCHED THEN
    INSERT (PaymentTypeID, PaymentTypeDescription, IsElectronic)
    VALUES (source.PaymentTypeID, source.PaymentTypeDescription, source.IsElectronic);
GO

-- ── Dim_Location (cargada desde taxi_zones.csv vía BULK INSERT o Python) ─────
-- Ejemplo de inserción de las principales zonas de Manhattan para validación:
MERGE dbo.Dim_Location AS target
USING (VALUES
    (4,   'Manhattan',   'Alphabet City',                  'Yellow Zone'),
    (12,  'Manhattan',   'Battery Park',                   'Yellow Zone'),
    (13,  'Manhattan',   'Battery Park City',              'Yellow Zone'),
    (24,  'Manhattan',   'Bloomingdale',                   'Yellow Zone'),
    (36,  'Manhattan',   'Central Harlem',                 'Yellow Zone'),
    (40,  'Manhattan',   'Chinatown',                      'Yellow Zone'),
    (41,  'Manhattan',   'Clinton East',                   'Yellow Zone'),
    (43,  'Manhattan',   'Clinton West',                   'Yellow Zone'),
    (53,  'Manhattan',   'East Chelsea',                   'Yellow Zone'),
    (58,  'Manhattan',   'East Harlem North',              'Yellow Zone'),
    (59,  'Manhattan',   'East Harlem South',              'Yellow Zone'),
    (63,  'Manhattan',   'East Village',                   'Yellow Zone'),
    (71,  'Manhattan',   'Financial District North',       'Yellow Zone'),
    (72,  'Manhattan',   'Financial District South',       'Yellow Zone'),
    (83,  'Manhattan',   'Garment District',               'Yellow Zone'),
    (87,  'Manhattan',   'Gowanus',                        'Yellow Zone'),
    (88,  'Manhattan',   'Gramercy',                       'Yellow Zone'),
    (94,  'Manhattan',   'Greenwich Village North',        'Yellow Zone'),
    (95,  'Manhattan',   'Greenwich Village South',        'Yellow Zone'),
    (100, 'Manhattan',   'Hollis',                         'Yellow Zone'),
    (103, 'Manhattan',   'Hudson Sq',                      'Yellow Zone'),
    (107, 'Manhattan',   'Jackson Heights',                'Yellow Zone'),
    (110, 'Manhattan',   'JFK Airport',                    'Airports'),
    (115, 'Manhattan',   'LaGuardia Airport',              'Airports'),
    (117, 'Manhattan',   'Lenox Hill East',                'Yellow Zone'),
    (118, 'Manhattan',   'Lenox Hill West',                'Yellow Zone'),
    (119, 'Manhattan',   'Lincoln Square East',            'Yellow Zone'),
    (120, 'Manhattan',   'Lincoln Square West',            'Yellow Zone'),
    (121, 'Manhattan',   'Little Italy/NoLiTa',            'Yellow Zone'),
    (125, 'Manhattan',   'Lower East Side',                'Yellow Zone'),
    (128, 'Manhattan',   'Manhattan Valley',               'Yellow Zone'),
    (137, 'Manhattan',   'Midtown Center',                 'Yellow Zone'),
    (138, 'Manhattan',   'Midtown East',                   'Yellow Zone'),
    (139, 'Manhattan',   'Midtown North',                  'Yellow Zone'),
    (140, 'Manhattan',   'Midtown South',                  'Yellow Zone'),
    (142, 'Manhattan',   'Morningside Heights',            'Yellow Zone'),
    (146, 'Manhattan',   'Murray Hill',                    'Yellow Zone'),
    (162, 'Manhattan',   'Penn Station/Madison Sq West',   'Yellow Zone'),
    (166, 'Manhattan',   'Penn Station',                   'Yellow Zone'),
    (186, 'Brooklyn',    'Spuyten Duyvil/Kingsbridge',     'Boro Zone'),
    (196, 'Brooklyn',    'Times Sq/Theatre District',      'Boro Zone'),
    (197, 'Brooklyn',    'TriBeCa/Civic Center',           'Boro Zone'),
    (202, 'Brooklyn',    'Upper East Side North',          'Boro Zone'),
    (203, 'Brooklyn',    'Upper East Side South',          'Boro Zone'),
    (204, 'Brooklyn',    'Upper West Side North',          'Boro Zone'),
    (205, 'Brooklyn',    'Upper West Side South',          'Boro Zone'),
    (209, 'Brooklyn',    'Washington Heights North',       'Boro Zone'),
    (210, 'Brooklyn',    'Washington Heights South',       'Boro Zone'),
    (211, 'Brooklyn',    'West Brighton',                  'Boro Zone'),
    (214, 'Brooklyn',    'West Village',                   'Boro Zone'),
    (226, 'Manhattan',   'World Trade Center',             'Yellow Zone'),
    (227, 'Manhattan',   'Yorkville East',                 'Yellow Zone'),
    (228, 'Manhattan',   'Yorkville West',                 'Yellow Zone'),
    (263, 'N/A',         'Outside NYC',                    'N/A')
) AS source (LocationID, Borough, ZoneName, ServiceZone)
ON target.LocationID = source.LocationID
WHEN NOT MATCHED THEN
    INSERT (LocationID, Borough, ZoneName, ServiceZone)
    VALUES (source.LocationID, source.Borough, source.ZoneName, source.ServiceZone);
GO

-- ==============================================================================
-- SECCIÓN 2: TABLA DE STAGING (recibe volcado de Python via db_loader.py)
-- ==============================================================================
-- Esta tabla acepta TODAS las columnas del pipeline Python sin restricciones
-- y actúa como buffer antes de la inserción a Fact_Trips.

IF OBJECT_ID('dbo.Staging_Trips', 'U') IS NOT NULL DROP TABLE dbo.Staging_Trips;

CREATE TABLE dbo.Staging_Trips (
    vendor_id            INT,
    PULocationID         INT,
    DOLocationID         INT,
    rate_code_id         INT,
    payment_type         INT,
    passenger_count      INT,
    trip_distance        FLOAT,
    trip_duration_mins   FLOAT,
    fare_amount          FLOAT,
    extra                FLOAT,
    mta_tax              FLOAT,
    tip_amount           FLOAT,
    tolls_amount         FLOAT,
    improvement_surcharge FLOAT,
    total_amount         FLOAT,
    congestion_surcharge FLOAT,
    avg_speed_mph        FLOAT,
    revenue_per_minute   FLOAT,
    revenue_per_mile     FLOAT,
    tip_ratio            FLOAT,
    driver_gross_hourly  FLOAT,
    pickup_hour          INT,
    pickup_day_of_week   INT,
    pickup_month         INT,
    is_weekend           BIT,
    is_rush_hour         BIT,
    time_slot            NVARCHAR(20),
    pickup_date          DATE,
    day_name             NVARCHAR(15),
    payment_label        NVARCHAR(20),
    tip_segment          NVARCHAR(10),
    revenue_quartile     NVARCHAR(15)
);
GO

-- ==============================================================================
-- SECCIÓN 3: PROCEDIMIENTO ALMACENADO — ETL de Staging a Fact_Trips
-- ==============================================================================
IF OBJECT_ID('dbo.usp_LoadFactTrips', 'P') IS NOT NULL DROP PROCEDURE dbo.usp_LoadFactTrips;
GO

CREATE PROCEDURE dbo.usp_LoadFactTrips
AS
BEGIN
    SET NOCOUNT ON;

    DECLARE @inserted INT = 0, @skipped INT = 0;

    -- Inserción selectiva con validaciones de negocio
    INSERT INTO dbo.Fact_Trips (
        VendorID, PULocationID, DOLocationID, RateCodeID, PaymentTypeID,
        PassengerCount, TripDistance_Miles, TripDuration_Mins,
        FareAmount, Extra, MTA_Tax, TipAmount, TollsAmount,
        ImprovementSurcharge, CongestionSurcharge, TotalAmount,
        AvgSpeed_MPH, RevenuePerMinute, RevenuePerMile, TipRatio, DriverGrossHourly,
        PickupHour, PickupDayOfWeek, PickupMonth, IsWeekend, IsRushHour, TimeSlot
    )
    SELECT
        COALESCE(s.vendor_id, 0),
        s.PULocationID,
        s.DOLocationID,
        COALESCE(s.rate_code_id, 1),
        COALESCE(s.payment_type, 5),
        COALESCE(s.passenger_count, 1),
        s.trip_distance,
        s.trip_duration_mins,
        s.fare_amount,
        COALESCE(s.extra, 0),
        COALESCE(s.mta_tax, 0.50),
        COALESCE(s.tip_amount, 0),
        COALESCE(s.tolls_amount, 0),
        COALESCE(s.improvement_surcharge, 0.30),
        COALESCE(s.congestion_surcharge, 0),
        s.total_amount,
        s.avg_speed_mph,
        s.revenue_per_minute,
        s.revenue_per_mile,
        s.tip_ratio,
        s.driver_gross_hourly,
        s.pickup_hour,
        s.pickup_day_of_week,
        s.pickup_month,
        s.is_weekend,
        s.is_rush_hour,
        s.time_slot
    FROM dbo.Staging_Trips s
    WHERE s.fare_amount    > 0
      AND s.trip_distance  > 0
      AND s.trip_duration_mins > 0
      AND s.total_amount   > 0
      AND s.PULocationID BETWEEN 1 AND 300
      AND s.DOLocationID BETWEEN 1 AND 300
      -- Evitar duplicados si ya existe el registro
      AND NOT EXISTS (
            SELECT 1 FROM dbo.Fact_Trips f
            WHERE f.PULocationID = s.PULocationID
              AND f.DOLocationID = s.DOLocationID
              AND f.FareAmount   = s.fare_amount
              AND f.TripDuration_Mins = s.trip_duration_mins
      );

    SET @inserted = @@ROWCOUNT;
    RAISERROR('ETL completado. Insertados: %d registros en Fact_Trips.', 0, 1, @inserted) WITH NOWAIT;

    -- Limpiar staging
    TRUNCATE TABLE dbo.Staging_Trips;
END;
GO

PRINT 'Script 02 ejecutado correctamente.';
GO
