-- ==============================================================================
-- PROYECTO: Optimización de Demanda y Eficiencia Operativa — NYC TLC
-- SCRIPT 03: Consultas Analíticas Avanzadas — Business KPIs & Intelligence
-- Motor : Microsoft SQL Server 2019+ (T-SQL)
-- ==============================================================================

USE TLC_Data;
GO

-- ==============================================================================
-- QUERY 1: EXECUTIVE OVERVIEW — KPIs Globales de la Flota
-- Responde: ¿Cuál es la salud general de las operaciones?
-- ==============================================================================
SELECT
    COUNT(TripID)                                        AS Total_Trips,
    CAST(SUM(TotalAmount) AS DECIMAL(18,2))              AS Total_Revenue_USD,
    CAST(AVG(FareAmount) AS DECIMAL(10,2))               AS Avg_Fare_USD,
    CAST(AVG(TipAmount) AS DECIMAL(10,2))                AS Avg_Tip_USD,
    CAST(AVG(TipRatio) * 100 AS DECIMAL(10,2))           AS Avg_Tip_Rate_Pct,
    CAST(AVG(TripDuration_Mins) AS DECIMAL(10,1))        AS Avg_Duration_Mins,
    CAST(AVG(TripDistance_Miles) AS DECIMAL(10,2))       AS Avg_Distance_Miles,
    CAST(AVG(AvgSpeed_MPH) AS DECIMAL(10,1))             AS Avg_Speed_MPH,
    CAST(AVG(RevenuePerMinute) AS DECIMAL(10,4))         AS Avg_Revenue_Per_Min,
    CAST(AVG(DriverGrossHourly) AS DECIMAL(10,2))        AS Avg_Driver_Gross_Per_Hr,
    CAST(SUM(CAST(IsRushHour AS INT)) * 100.0
         / COUNT(TripID) AS DECIMAL(10,1))               AS Rush_Hour_Trip_Pct,
    CAST(SUM(CAST(IsWeekend AS INT)) * 100.0
         / COUNT(TripID) AS DECIMAL(10,1))               AS Weekend_Trip_Pct
FROM dbo.Fact_Trips;
GO


-- ==============================================================================
-- QUERY 2: SUPPLY/DEMAND GAP & ZONE PROFITABILITY RANKING
-- CTE Multietapa — Responde: ¿Cuáles son las 10 zonas más rentables para
-- un conductor que quiere maximizar su ingreso por minuto?
-- ==============================================================================
WITH ZonePickupStats AS (
    -- Actividad de recogida (Demanda → cuánto trabaja un conductor por zona)
    SELECT
        F.PULocationID,
        L.ZoneName,
        L.Borough,
        COUNT(F.TripID)                                       AS Total_Pickups,
        AVG(F.RevenuePerMinute)                               AS Avg_Rev_Per_Min,
        AVG(F.TipRatio)                                       AS Avg_Tip_Ratio,
        AVG(F.AvgSpeed_MPH)                                   AS Avg_Speed,
        AVG(F.TripDuration_Mins)                              AS Avg_Duration,
        PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY F.FareAmount)
            OVER (PARTITION BY F.PULocationID)                AS P75_Fare
    FROM dbo.Fact_Trips F
    INNER JOIN dbo.Dim_Location L ON F.PULocationID = L.LocationID
    GROUP BY F.PULocationID, L.ZoneName, L.Borough
    HAVING COUNT(F.TripID) >= 50
),
ZoneDropoffStats AS (
    -- Actividad de destino (Oferta potencial → cuántos conductores llegan vacíos)
    SELECT
        DOLocationID AS ZoneID,
        COUNT(TripID) AS Total_Dropoffs
    FROM dbo.Fact_Trips
    GROUP BY DOLocationID
),
ZoneComposite AS (
    -- Score compuesto: penaliza zonas con muchos drop-offs pero pocos pick-ups
    SELECT
        P.PULocationID,
        P.ZoneName,
        P.Borough,
        P.Total_Pickups,
        P.Avg_Rev_Per_Min,
        P.Avg_Tip_Ratio,
        P.Avg_Speed,
        COALESCE(D.Total_Dropoffs, 0)         AS Total_Dropoffs,
        -- Índice de desequilibrio: alto = más conductores varados que recogidas
        CAST(COALESCE(D.Total_Dropoffs, 0) AS FLOAT)
            / NULLIF(P.Total_Pickups, 0)      AS Imbalance_Index,
        -- Score compuesto de rentabilidad (ponderado)
        (0.50 * P.Avg_Rev_Per_Min
       + 0.30 * P.Avg_Tip_Ratio * 100
       + 0.20 / NULLIF(P.Avg_Speed, 0))      AS Composite_Profitability_Score
    FROM ZonePickupStats P
    LEFT JOIN ZoneDropoffStats D ON P.PULocationID = D.ZoneID
)
SELECT TOP 10
    PULocationID         AS Zone_ID,
    ZoneName,
    Borough,
    Total_Pickups,
    Total_Dropoffs,
    CAST(Avg_Rev_Per_Min AS DECIMAL(10,4))             AS Avg_Revenue_Per_Min,
    CAST(Avg_Tip_Ratio * 100 AS DECIMAL(10,2))         AS Avg_Tip_Rate_Pct,
    CAST(Imbalance_Index AS DECIMAL(10,3))             AS Imbalance_Index,
    CAST(Composite_Profitability_Score AS DECIMAL(10,4)) AS Profitability_Score,
    -- Ranking global vs ranking sin congestión (velocidad baja = alta congestión)
    RANK()       OVER (ORDER BY Composite_Profitability_Score DESC) AS Overall_Rank,
    DENSE_RANK() OVER (ORDER BY Avg_Rev_Per_Min DESC)               AS Revenue_Rank,
    ROW_NUMBER() OVER (ORDER BY Total_Pickups DESC)                 AS Volume_Rank
FROM ZoneComposite
ORDER BY Profitability_Score DESC;
GO


-- ==============================================================================
-- QUERY 3: HEATMAP DE RENTABILIDAD — Día de la Semana × Hora del Día
-- Responde: ¿En qué franja horaria y día debe trabajar un conductor para
-- maximizar su ingreso neto por hora?
-- ==============================================================================
WITH HourlyRevenue AS (
    SELECT
        PickupDayOfWeek,
        PickupHour,
        COUNT(TripID)                    AS Total_Trips,
        AVG(RevenuePerMinute)            AS Avg_Rev_Per_Min,
        AVG(DriverGrossHourly)           AS Avg_Gross_Per_Hour,
        AVG(TipRatio)                    AS Avg_Tip_Ratio,
        AVG(AvgSpeed_MPH)               AS Avg_Speed
    FROM dbo.Fact_Trips
    WHERE PickupDayOfWeek IS NOT NULL
      AND PickupHour IS NOT NULL
    GROUP BY PickupDayOfWeek, PickupHour
)
SELECT
    CASE PickupDayOfWeek
        WHEN 0 THEN 'Lunes'    WHEN 1 THEN 'Martes'
        WHEN 2 THEN 'Miércoles' WHEN 3 THEN 'Jueves'
        WHEN 4 THEN 'Viernes'  WHEN 5 THEN 'Sábado'
        WHEN 6 THEN 'Domingo'  ELSE 'N/A'
    END                                                AS Dia_Semana,
    PickupHour                                         AS Hora,
    Total_Trips,
    CAST(Avg_Rev_Per_Min AS DECIMAL(10,4))             AS Rev_Por_Min,
    CAST(Avg_Gross_Per_Hour AS DECIMAL(10,2))          AS Ingreso_Bruto_Por_Hora,
    CAST(Avg_Tip_Ratio * 100 AS DECIMAL(10,2))         AS Tip_Rate_Pct,
    CAST(Avg_Speed AS DECIMAL(10,1))                   AS Velocidad_Media_MPH,
    -- Percentil del slot dentro del universo de 168 horas semanales
    PERCENT_RANK() OVER (ORDER BY Avg_Rev_Per_Min)     AS Percentil_Rentabilidad,
    -- Acumulado de ingresos a lo largo del día (ventana por día de semana)
    SUM(Total_Trips) OVER (
        PARTITION BY PickupDayOfWeek
        ORDER BY PickupHour
        ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
    )                                                  AS Viajes_Acum_En_Dia
FROM HourlyRevenue
ORDER BY PickupDayOfWeek, PickupHour;
GO


-- ==============================================================================
-- QUERY 4: DEADHEAD RISK — Zonas con Alto Riesgo de Tiempo Muerto
-- Responde: ¿Dónde es más probable que un conductor se quede sin viajes
-- tras dejar a un pasajero?
-- ==============================================================================
WITH Dropoffs AS (
    SELECT DOLocationID AS ZoneID, COUNT(*) AS Total_Dropoffs
    FROM dbo.Fact_Trips GROUP BY DOLocationID
),
Pickups AS (
    SELECT PULocationID AS ZoneID, COUNT(*) AS Total_Pickups
    FROM dbo.Fact_Trips GROUP BY PULocationID
),
DeadheadRisk AS (
    SELECT
        D.ZoneID,
        COALESCE(L.ZoneName, 'Unknown')     AS ZoneName,
        COALESCE(L.Borough, 'Unknown')      AS Borough,
        D.Total_Dropoffs,
        COALESCE(P.Total_Pickups, 0)        AS Total_Pickups,
        -- Imbalance: > 1 = más conductores llegan que los que salen con pasajero
        CAST(D.Total_Dropoffs AS FLOAT)
            / NULLIF(COALESCE(P.Total_Pickups, 0), 0) AS Deadhead_Index,
        D.Total_Dropoffs - COALESCE(P.Total_Pickups, 0) AS Net_Stranded_Drivers
    FROM Dropoffs D
    LEFT JOIN Pickups P ON D.ZoneID = P.ZoneID
    LEFT JOIN dbo.Dim_Location L ON D.ZoneID = L.LocationID
    WHERE D.Total_Dropoffs > 30
)
SELECT TOP 15
    ZoneID,
    ZoneName,
    Borough,
    Total_Dropoffs,
    Total_Pickups,
    Net_Stranded_Drivers,
    CAST(Deadhead_Index AS DECIMAL(10,3))  AS Deadhead_Index,
    CASE
        WHEN Deadhead_Index >= 3.0 THEN 'CRITICAL — Evitar tras el viaje'
        WHEN Deadhead_Index >= 2.0 THEN 'HIGH — Reposicionarse inmediatamente'
        WHEN Deadhead_Index >= 1.5 THEN 'MEDIUM — Monitorear demanda'
        ELSE 'LOW — Zona balanceada'
    END                                    AS Risk_Level
FROM DeadheadRisk
ORDER BY Deadhead_Index DESC;
GO


-- ==============================================================================
-- QUERY 5: SEGMENTACIÓN DE CONDUCTORES POR CUARTIL DE EFICIENCIA
-- Responde: ¿Qué perfil de viajes genera el Top 25% de ingresos?
-- ==============================================================================
WITH TripSegments AS (
    SELECT
        TripID,
        PULocationID,
        FareAmount,
        TipAmount,
        TotalAmount,
        TripDuration_Mins,
        RevenuePerMinute,
        AvgSpeed_MPH,
        TipRatio,
        IsRushHour,
        -- Cuartil de eficiencia por ingreso/minuto
        NTILE(4) OVER (ORDER BY RevenuePerMinute ASC) AS Revenue_Quartile
    FROM dbo.Fact_Trips
    WHERE RevenuePerMinute IS NOT NULL AND RevenuePerMinute > 0
)
SELECT
    CASE Revenue_Quartile
        WHEN 1 THEN 'Q1 — Baja Eficiencia (< P25)'
        WHEN 2 THEN 'Q2 — Eficiencia Media-Baja (P25-P50)'
        WHEN 3 THEN 'Q3 — Eficiencia Media-Alta (P50-P75)'
        WHEN 4 THEN 'Q4 — Alta Eficiencia (> P75)'
    END                                               AS Efficiency_Segment,
    COUNT(TripID)                                     AS Total_Trips,
    CAST(MIN(RevenuePerMinute) AS DECIMAL(10,4))      AS Min_Rev_Per_Min,
    CAST(MAX(RevenuePerMinute) AS DECIMAL(10,4))      AS Max_Rev_Per_Min,
    CAST(AVG(RevenuePerMinute) AS DECIMAL(10,4))      AS Avg_Rev_Per_Min,
    CAST(AVG(FareAmount) AS DECIMAL(10,2))            AS Avg_Fare,
    CAST(AVG(TipRatio) * 100 AS DECIMAL(10,2))        AS Avg_Tip_Pct,
    CAST(AVG(AvgSpeed_MPH) AS DECIMAL(10,1))          AS Avg_Speed_MPH,
    CAST(AVG(TripDuration_Mins) AS DECIMAL(10,1))     AS Avg_Duration_Mins,
    CAST(SUM(CAST(IsRushHour AS INT)) * 100.0
         / COUNT(TripID) AS DECIMAL(10,1))            AS Rush_Hour_Pct
FROM TripSegments
GROUP BY Revenue_Quartile
ORDER BY Revenue_Quartile;
GO


-- ==============================================================================
-- QUERY 6: ROLLING 3-HOUR MOVING AVERAGE — Tendencia Intradiaria
-- Responde: ¿A qué hora del día la demanda y el ingreso alcanzan su pico?
-- ==============================================================================
WITH HourlyStats AS (
    SELECT
        PickupHour,
        COUNT(TripID)          AS Trips,
        AVG(TotalAmount)       AS Avg_Revenue,
        AVG(AvgSpeed_MPH)      AS Avg_Speed
    FROM dbo.Fact_Trips
    WHERE PickupHour IS NOT NULL
    GROUP BY PickupHour
)
SELECT
    PickupHour                                         AS Hour,
    Trips,
    CAST(Avg_Revenue AS DECIMAL(10,2))                 AS Avg_Revenue_USD,
    CAST(Avg_Speed AS DECIMAL(10,1))                   AS Avg_Speed_MPH,
    -- Media móvil de 3 horas (ventana simétrica ±1 hora)
    CAST(AVG(Avg_Revenue) OVER (
        ORDER BY PickupHour
        ROWS BETWEEN 1 PRECEDING AND 1 FOLLOWING
    ) AS DECIMAL(10,2))                                AS Revenue_3hr_MovAvg,
    -- Suma acumulada de viajes a lo largo del día
    SUM(Trips) OVER (
        ORDER BY PickupHour
        ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
    )                                                  AS Cumulative_Trips,
    -- Indicador de pico de demanda (Top 3 horas)
    CASE WHEN RANK() OVER (ORDER BY Trips DESC) <= 3
         THEN 'PEAK HOUR' ELSE '' END                  AS Peak_Indicator
FROM HourlyStats
ORDER BY PickupHour;
GO

PRINT 'Script 03 — Consultas Analíticas de KPIs ejecutado correctamente.';
GO
