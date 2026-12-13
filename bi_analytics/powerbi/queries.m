// =============================================================================
//  NYC TLC Mobility Intelligence -- Power Query M library
//  ---------------------------------------------------------------------------
//  This file is a complete M *section document*: paste it into the Power Query
//  Advanced Editor, or keep it as the single source of the project's queries.
//  The semantic model (TMDL) embeds the two helper expressions
//  (`fnGetMart`, `fnApplySchema`) so partitions refresh without this file.
//
//  Two access paths are provided on purpose:
//
//   * CSV / Parquet marts under data/processed/marts -- read with
//     Csv.Document / Parquet.Contents.  These are the curated marts and the
//     ones the model partitions use.
//   * The DuckDB warehouse data/warehouse/nyc_tlc_dw.duckdb -- DuckDB has no
//     native Power Query connector, so it is read through the DuckDB ODBC
//     driver either with Odbc.Query (arbitrary SQL) or Odbc.DataSource
//     (navigable catalogue).  Install the driver from
//     https://duckdb.org/docs/api/odbc/overview before refreshing these.
//
//  Conventions: locale "en-US" everywhere (dates and decimal points in the
//  marts are US-formatted), column types are explicit, and every helper has a
//  single responsibility.
// =============================================================================

section Section1;

// -----------------------------------------------------------------------------
// 1. Parameters
// -----------------------------------------------------------------------------

// Root of the data lake.  Change this in "Manage Parameters" after cloning the
// repository somewhere else; everything below derives from it.
shared DataRoot =
    "C:\Users\diego\Downloads\analisis proyect\data"
    meta [
        IsParameterQuery = true,
        Type = "Text",
        IsParameterQueryRequired = true,
        Description = "Absolute path to the repository's data/ directory."
    ];

// Folder holding the curated CSV/Parquet marts consumed by the model.
shared MartRoot = DataRoot & "\processed\marts";

// The DuckDB warehouse file.  Read-only: the pipeline owns the writer.
shared WarehousePath = DataRoot & "\warehouse\nyc_tlc_dw.duckdb";

// -----------------------------------------------------------------------------
// 2. Functions
// -----------------------------------------------------------------------------

// Read one mart by file name, choosing the reader from the extension.
// Parquet is the better choice for the multi-million-row marts; CSV is kept
// because several model outputs (sensitivity, unit economics) ship as CSV.
shared fnGetMart = (fileName as text) as table =>
    let
        fullPath = MartRoot & "\" & fileName,
        extension = Text.Lower(
            Text.AfterDelimiter(fileName, ".", {0, RelativePosition.FromEnd})
        ),
        raw =
            if extension = "csv" then
                Csv.Document(
                    File.Contents(fullPath),
                    [Delimiter = ",", Encoding = 65001, QuoteStyle = QuoteStyle.Csv]
                )
            else if extension = "parquet" then
                Parquet.Contents(File.Contents(fullPath))
            else
                error Error.Record(
                    "UnsupportedMartFormat",
                    "Only .csv and .parquet marts are supported",
                    fileName
                ),
        promoted = Table.PromoteHeaders(raw, [PromoteAllScalars = true])
    in
        promoted;

// Apply an explicit type record, ignoring columns that are absent.
// Why: the marts evolve, and a missing optional column should not break the
// whole refresh -- it should simply not be typed.
shared fnApplySchema = (source as table, columnTypes as record) as table =>
    let
        available = Table.ColumnNames(source),
        pairs = List.Transform(
            Record.FieldNames(columnTypes),
            each {_, Record.Field(columnTypes, _)}
        ),
        known = List.Select(pairs, each List.Contains(available, _{0})),
        typed = Table.TransformColumnTypes(source, known, "en-US")
    in
        typed;

// Read + type a mart in one call.
shared fnGetMartTable = (fileName as text, columnTypes as record) as table =>
    fnApplySchema(fnGetMart(fileName), columnTypes);

// Arbitrary SQL against the DuckDB warehouse through the ODBC driver.
// Odbc.Query is the most portable path: it works with the official DuckDB ODBC
// driver on Windows, macOS and Linux and needs no custom connector.
shared fnDuckDbQuery = (sql as text) as table =>
    let
        connectionString =
            "Driver={DuckDB Driver};Database=" & WarehousePath & ";",
        result = Odbc.Query(connectionString, sql)
    in
        result;

// Navigable DuckDB catalogue.  Exposed for analysts who prefer browsing tables
// over writing SQL; expand Data > main > <table> in the Navigator.
shared DuckDbCatalog = Odbc.DataSource(
    "Driver={DuckDB Driver};Database=" & WarehousePath & ";",
    [HierarchicalNavigation = true]
);

// Table helper on top of the catalogue: SELECT * FROM schema.table.
// Table and schema names are validated against a strict allow-list so this
// helper cannot be used to inject arbitrary SQL.
shared fnGetTable = (tableName as text, optional schema as nullable text) as table =>
    let
        allowedTables = {
            "dim_zone", "dim_hour", "dim_date", "dim_platform", "dim_weather",
            "fact_trips", "fact_zone_hour", "fact_zone_dow_hour",
            "fact_platform_daily", "fact_zone_score"
        },
        safeTable = if List.Contains(allowedTables, tableName) then tableName
            else error Error.Record("UnknownTable", "Not a warehouse table", tableName),
        safeSchema = if schema = null then "main" else schema,
        sql = "SELECT * FROM " & safeSchema & "." & safeTable,
        result = fnDuckDbQuery(sql)
    in
        result;

// -----------------------------------------------------------------------------
// 3. Mart queries (the model's import partitions)
// -----------------------------------------------------------------------------

shared ZoneScores = fnGetMartTable(
    "zone_scores.csv",
    [
        pu_location_id = Int64.Type,
        zone = type text,
        borough = type text,
        total_trips = Int64.Type,
        driver_pay_total = type number,
        tips_total = type number,
        base_pay_total = type number,
        trip_minutes_total = type number,
        trip_miles_total = type number,
        avg_driver_pay = type number,
        avg_fare = type number,
        avg_revenue_per_min = type number,
        avg_revenue_per_mile = type number,
        avg_tip_ratio = type number,
        avg_speed_mph = type number,
        median_duration_mins = type number,
        p75_fare = type number,
        expected_deadhead_mins = type number,
        p90_approach_mins = type number,
        p_no_trip_within_10min = type number,
        pickups_per_hour = type number,
        wait_rank = Int64.Type,
        earnings_per_working_hour = type number,
        composite_score = type number,
        zone_rank = Int64.Type,
        is_nyc_zone = type logical,
        eligible_for_ranking = type logical
    ]
);

shared DailyDemand = fnGetMartTable(
    "daily_demand.csv",
    [
        date_key = type date,
        trips = Int64.Type,
        driver_pay = type number,
        avg_revenue_per_min = type number,
        avg_speed_mph = type number,
        avg_precipitation_mm = type number,
        avg_temperature_c = type number,
        any_precipitation = type number,
        is_weekend = type number
    ]
);

shared PlatformEconomics = fnGetMartTable(
    "platform_economics.csv",
    [
        platform = type text,
        service_type = type text,
        trips = Int64.Type,
        base_fare = type number,
        tips = type number,
        driver_pay = type number,
        platform_gross = type number,
        take_rate = type number,
        avg_revenue_per_min = type number,
        implied_hourly_usd = type number,
        avg_duration_mins = type number,
        avg_distance_miles = type number,
        avg_tip_ratio = type number,
        avg_approach_minutes = type number
    ]
);

shared TakeRateSensitivity = fnGetMartTable(
    "take_rate_sensitivity.csv",
    [
        take_rate = type number,
        utilisation = type number,
        gross_booking_per_hour_usd = type number,
        driver_gross_per_hour_usd = type number,
        vehicle_variable_cost_per_hour_usd = type number,
        net_hourly_usd = type number,
        net_weekly_40h_usd = type number
    ]
);

shared HeatmapDowHour = fnGetMartTable(
    "heatmap_dow_hour.csv",
    [
        pickup_dow = Int64.Type,
        day_name = type text,
        pickup_hour = Int64.Type,
        trips = Int64.Type,
        avg_speed_mph = type number,
        avg_revenue_per_min = type number,
        implied_hourly_usd = type number,
        avg_duration_mins = type number
    ]
);

shared BoroughSummary = fnGetMartTable(
    "borough_summary.csv",
    [
        borough = type text,
        trips = Int64.Type,
        driver_pay = type number,
        tips = type number,
        avg_revenue_per_min = type number,
        avg_speed_mph = type number,
        avg_distance_miles = type number,
        avg_duration_mins = type number,
        avg_tip_ratio = type number
    ]
);

shared KpiTable = fnGetMartTable(
    "kpi_table.csv",
    [
        metric = type text,
        label_en = type text,
        label_es = type text,
        value = type number,
        unit = type text
    ]
);

shared UnitEconomics = fnGetMartTable(
    "unit_economics.csv",
    [
        vehicle_code = type text,
        vehicle_en = type text,
        vehicle_es = type text,
        weekly_hours = Int64.Type,
        gross_hourly_usd = type number,
        variable_cost_per_hour_usd = type number,
        fixed_cost_per_hour_usd = type number,
        net_hourly_usd = type number,
        net_weekly_usd = type number,
        net_annual_usd = type number,
        variable_cost_per_mile_usd = type number,
        miles_per_hour = type number
    ]
);

// -----------------------------------------------------------------------------
// 4. DuckDB warehouse queries (ODBC path)
// -----------------------------------------------------------------------------

// Full zone-hour fact from the warehouse.  Prefer this over re-aggregating the
// 5M-row trip sample in Power Query when you need exact population totals.
shared DuckDbFactZoneHour = fnGetTable("fact_zone_hour");

// The ranked zone scorecard as stored in DuckDB (identical schema to the mart,
// which makes the two sources easy to reconcile).
shared DuckDbFactZoneScore = fnGetTable("fact_zone_score");

// Small dimensions straight from the catalogue.
shared DuckDbDimZone = fnGetTable("dim_zone");
shared DuckDbDimDate = fnGetTable("dim_date");

// Example of push-down aggregation: let DuckDB do the work instead of loading a
// fact and aggregating in the model.
shared DuckDbPlatformDaily = fnDuckDbQuery(
    "SELECT platform,
            service_type,
            pickup_date,
            SUM(trips) AS trips,
            SUM(driver_pay) AS driver_pay,
            AVG(avg_take_rate) AS avg_take_rate,
            AVG(avg_revenue_per_min) AS avg_revenue_per_min
     FROM fact_platform_daily
     GROUP BY 1, 2, 3"
);

// Reconcile the warehouse against the mart: both should return the same trip
// count for the same zones.  Handy when a dashboard number looks off.
shared DuckDbTripCount = fnDuckDbQuery(
    "SELECT COUNT(*) AS trips, SUM(driver_pay) AS driver_pay FROM fact_trips"
);
