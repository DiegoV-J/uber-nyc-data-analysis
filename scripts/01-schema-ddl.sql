-- ==============================================================================
-- PROYECTO: Optimización de Demanda y Eficiencia Operativa — NYC TLC
-- SCRIPT 01: Modelo Dimensional (Esquema Estrella) — DDL Completo
-- Motor : Microsoft SQL Server 2019+ (T-SQL)
-- Autor : Portfolio Project — Data Engineering / BI
-- Fecha : 2023-2024
-- ==============================================================================

-- Crear la base de datos si no existe
IF NOT EXISTS (SELECT name FROM sys.databases WHERE name = 'TLC_Data')
BEGIN
    CREATE DATABASE TLC_Data
    COLLATE SQL_Latin1_General_CP1_CI_AS;
END
GO

USE TLC_Data;
GO

-- ==============================================================================
-- SECCIÓN 1: TABLAS DIMENSIONALES
-- ==============================================================================

-- ──────────────────────────────────────────────────────────────────────────────
-- DIM_LOCATION: Zonas geográficas NYC TLC (263 zonas registradas)
-- ──────────────────────────────────────────────────────────────────────────────
IF OBJECT_ID('dbo.Dim_Location', 'U') IS NOT NULL DROP TABLE dbo.Dim_Location;

CREATE TABLE dbo.Dim_Location (
    LocationID      INT           NOT NULL,
    Borough         NVARCHAR(50)  NOT NULL CONSTRAINT DF_Location_Borough DEFAULT 'Unknown',
    ZoneName        NVARCHAR(100) NOT NULL CONSTRAINT DF_Location_Zone DEFAULT 'Unknown',
    ServiceZone     NVARCHAR(50)  NOT NULL CONSTRAINT DF_Location_Service DEFAULT 'Unknown',

    CONSTRAINT PK_Dim_Location PRIMARY KEY CLUSTERED (LocationID),
    CONSTRAINT CK_Location_ID  CHECK (LocationID BETWEEN 1 AND 300)
);
GO

-- ──────────────────────────────────────────────────────────────────────────────
-- DIM_TIME: Granularidad horaria para análisis de patrones de demanda
-- ──────────────────────────────────────────────────────────────────────────────
IF OBJECT_ID('dbo.Dim_Time', 'U') IS NOT NULL DROP TABLE dbo.Dim_Time;

CREATE TABLE dbo.Dim_Time (
    TimeID       INT          NOT NULL IDENTITY(1,1),
    FullDate     DATE         NOT NULL,
    [Year]       SMALLINT     NOT NULL,
    [Quarter]    TINYINT      NOT NULL,
    [Month]      TINYINT      NOT NULL,
    MonthName    NVARCHAR(15) NOT NULL,
    [Week]       TINYINT      NOT NULL,
    DayOfMonth   TINYINT      NOT NULL,
    DayOfWeek    TINYINT      NOT NULL,   -- 1=Domingo … 7=Sábado (T-SQL DATEPART)
    DayName      NVARCHAR(15) NOT NULL,
    HourOfDay    TINYINT      NOT NULL,
    TimeSlot     NVARCHAR(20) NOT NULL,   -- 'Rush Hour', 'Midday', 'Late Night', etc.
    IsWeekend    BIT          NOT NULL CONSTRAINT DF_Time_Weekend DEFAULT 0,
    IsRushHour   BIT          NOT NULL CONSTRAINT DF_Time_Rush DEFAULT 0,
    IsHoliday    BIT          NOT NULL CONSTRAINT DF_Time_Holiday DEFAULT 0,

    CONSTRAINT PK_Dim_Time    PRIMARY KEY CLUSTERED (TimeID),
    CONSTRAINT UQ_Time_DateHr UNIQUE (FullDate, HourOfDay),
    CONSTRAINT CK_Time_Hour   CHECK (HourOfDay BETWEEN 0 AND 23),
    CONSTRAINT CK_Time_Month  CHECK ([Month]   BETWEEN 1 AND 12)
);
GO

-- ──────────────────────────────────────────────────────────────────────────────
-- DIM_RATECODE: Tipos de tarifa TLC (Standard, JFK, Newark, Negotiated…)
-- ──────────────────────────────────────────────────────────────────────────────
IF OBJECT_ID('dbo.Dim_RateCode', 'U') IS NOT NULL DROP TABLE dbo.Dim_RateCode;

CREATE TABLE dbo.Dim_RateCode (
    RateCodeID          TINYINT      NOT NULL,
    RateCodeDescription NVARCHAR(50) NOT NULL,
    IsSurchargeApplied  BIT          NOT NULL CONSTRAINT DF_Rate_Surcharge DEFAULT 0,

    CONSTRAINT PK_Dim_RateCode PRIMARY KEY CLUSTERED (RateCodeID)
);
GO

-- ──────────────────────────────────────────────────────────────────────────────
-- DIM_PAYMENTTYPE: Medios de pago (Tarjeta, Efectivo, Sin cargo, Disputa)
-- ──────────────────────────────────────────────────────────────────────────────
IF OBJECT_ID('dbo.Dim_PaymentType', 'U') IS NOT NULL DROP TABLE dbo.Dim_PaymentType;

CREATE TABLE dbo.Dim_PaymentType (
    PaymentTypeID          TINYINT      NOT NULL,
    PaymentTypeDescription NVARCHAR(50) NOT NULL,
    IsElectronic           BIT          NOT NULL CONSTRAINT DF_Pay_Electronic DEFAULT 0,

    CONSTRAINT PK_Dim_PaymentType PRIMARY KEY CLUSTERED (PaymentTypeID)
);
GO

-- ==============================================================================
-- SECCIÓN 2: TABLA DE HECHOS
-- ==============================================================================

-- ──────────────────────────────────────────────────────────────────────────────
-- FACT_TRIPS: Grain = 1 viaje completado de NYC Yellow Taxi
-- ──────────────────────────────────────────────────────────────────────────────
IF OBJECT_ID('dbo.Fact_Trips', 'U') IS NOT NULL DROP TABLE dbo.Fact_Trips;

CREATE TABLE dbo.Fact_Trips (
    TripID                   BIGINT        NOT NULL IDENTITY(1,1),
    VendorID                 TINYINT       NULL,

    -- Claves foráneas dimensionales
    PULocationID             SMALLINT      NOT NULL,
    DOLocationID             SMALLINT      NOT NULL,
    RateCodeID               TINYINT       NULL,
    PaymentTypeID            TINYINT       NULL,

    -- Atributos del viaje
    PassengerCount           TINYINT       NULL,
    TripDistance_Miles       DECIMAL(10,4) NOT NULL,
    TripDuration_Mins        DECIMAL(10,4) NOT NULL,

    -- Métricas financieras (en USD)
    FareAmount               DECIMAL(10,2) NOT NULL,
    Extra                    DECIMAL(10,2) NOT NULL CONSTRAINT DF_Trip_Extra DEFAULT 0,
    MTA_Tax                  DECIMAL(10,2) NOT NULL CONSTRAINT DF_Trip_MTA DEFAULT 0.50,
    TipAmount                DECIMAL(10,2) NOT NULL CONSTRAINT DF_Trip_Tip DEFAULT 0,
    TollsAmount              DECIMAL(10,2) NOT NULL CONSTRAINT DF_Trip_Tolls DEFAULT 0,
    ImprovementSurcharge     DECIMAL(10,2) NOT NULL CONSTRAINT DF_Trip_Improve DEFAULT 0.30,
    CongestionSurcharge      DECIMAL(10,2) NOT NULL CONSTRAINT DF_Trip_Cong DEFAULT 0,
    TotalAmount              DECIMAL(10,2) NOT NULL,

    -- Features de Ingeniería de Datos (calculados en Python)
    AvgSpeed_MPH             DECIMAL(10,2) NULL,
    RevenuePerMinute         DECIMAL(10,4) NULL,
    RevenuePerMile           DECIMAL(10,4) NULL,
    TipRatio                 DECIMAL(10,4) NULL,
    DriverGrossHourly        DECIMAL(10,2) NULL,
    PickupHour               TINYINT       NULL,
    PickupDayOfWeek          TINYINT       NULL,
    PickupMonth              TINYINT       NULL,
    IsWeekend                BIT           NULL,
    IsRushHour               BIT           NULL,
    TimeSlot                 NVARCHAR(20)  NULL,

    -- Metadata
    LoadedAt                 DATETIME2     NOT NULL CONSTRAINT DF_Trip_Load DEFAULT SYSUTCDATETIME(),

    -- PK
    CONSTRAINT PK_Fact_Trips PRIMARY KEY CLUSTERED (TripID),

    -- Integridad Referencial
    CONSTRAINT FK_Trips_PULocation  FOREIGN KEY (PULocationID)  REFERENCES dbo.Dim_Location(LocationID),
    CONSTRAINT FK_Trips_DOLocation  FOREIGN KEY (DOLocationID)  REFERENCES dbo.Dim_Location(LocationID),
    CONSTRAINT FK_Trips_RateCode    FOREIGN KEY (RateCodeID)    REFERENCES dbo.Dim_RateCode(RateCodeID),
    CONSTRAINT FK_Trips_PaymentType FOREIGN KEY (PaymentTypeID) REFERENCES dbo.Dim_PaymentType(PaymentTypeID),

    -- Restricciones de negocio
    CONSTRAINT CK_Trips_Fare     CHECK (FareAmount      >= 0),
    CONSTRAINT CK_Trips_Distance CHECK (TripDistance_Miles > 0),
    CONSTRAINT CK_Trips_Duration CHECK (TripDuration_Mins  > 0),
    CONSTRAINT CK_Trips_Total    CHECK (TotalAmount      >= 0)
);
GO

-- ==============================================================================
-- SECCIÓN 3: ÍNDICES DE RENDIMIENTO (Optimización de queries analíticas)
-- ==============================================================================

-- Índice compuesto para filtros geoespaciales + financieros (el más consultado)
CREATE NONCLUSTERED INDEX IX_FactTrips_PULocation_Revenue
    ON dbo.Fact_Trips (PULocationID)
    INCLUDE (FareAmount, TipAmount, TotalAmount, TripDuration_Mins, RevenuePerMinute, IsRushHour)
WITH (FILLFACTOR = 85, ONLINE = OFF);
GO

-- Índice para análisis temporal por hora
CREATE NONCLUSTERED INDEX IX_FactTrips_Temporal
    ON dbo.Fact_Trips (PickupHour, PickupDayOfWeek, IsWeekend, IsRushHour)
    INCLUDE (PULocationID, TotalAmount, TripDuration_Mins)
WITH (FILLFACTOR = 85, ONLINE = OFF);
GO

-- Índice para análisis de rutas (Origen → Destino)
CREATE NONCLUSTERED INDEX IX_FactTrips_Routes
    ON dbo.Fact_Trips (PULocationID, DOLocationID)
    INCLUDE (TripDistance_Miles, TripDuration_Mins, AvgSpeed_MPH)
WITH (FILLFACTOR = 85, ONLINE = OFF);
GO

PRINT 'Esquema estrella TLC_Data creado correctamente.';
GO
