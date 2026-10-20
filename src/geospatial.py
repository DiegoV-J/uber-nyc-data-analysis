"""
geospatial.py
=============
Official NYC TLC geography: zone lookup, polygon geometry and centroids.

The TLC publishes ``taxi_zones.zip`` (an ESRI Shapefile) alongside the
``taxi_zone_lookup.csv`` attribute table. This module turns that pair into
analysis-ready artefacts:

* ``data/lookup_tables/taxi_zones.geojson`` -- a WGS84 ``FeatureCollection``
  of all 263 TLC zones (used by Superset Deck.gl, Tableau and the LaTeX
  choropleth).
* ``data/lookup_tables/taxi_zone_centroids.csv`` -- area-weighted polygon
  centroids plus the haversine distance matrix inputs.
* ``data/lookup_tables/taxi_boroughs.geojson`` -- the five boroughs dissolved
  from the zone polygons, for small-scale context maps.

Reading the Shapefile deliberately avoids a GDAL/GEOS system dependency: the
pure-Python ``pyshp`` reader supplies the geometry, and ``shapely`` (a wheel)
handles centroid and dissolve operations.
"""

from __future__ import annotations

import csv
import json
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from src.config import (
    AIRPORT_LOCATION_IDS,
    LOOKUP_DIR,
    MANHATTAN_BOROUGH,
    QUALITY_RULES,
    TAXI_ZONES_GEOJSON,
    TAXI_ZONES_SHP_URL,
    TAXI_ZONE_LOOKUP_CSV,
)
from src.logging_utils import get_logger

log = get_logger(__name__)

SHAPEFILE_ZIP: Path = LOOKUP_DIR / "taxi_zones.zip"
CENTROIDS_CSV: Path = LOOKUP_DIR / "taxi_zone_centroids.csv"
BOROUGHS_GEOJSON: Path = LOOKUP_DIR / "taxi_boroughs.geojson"

#: NYC boroughs, in the fixed order used by every chart in the report.
BOROUGH_ORDER: tuple[str, ...] = (
    "Manhattan",
    "Brooklyn",
    "Queens",
    "Bronx",
    "Staten Island",
    "EWR",
)


# ---------------------------------------------------------------------------
# Shapefile -> GeoJSON
# ---------------------------------------------------------------------------


def extract_shapefile(zip_path: Path = SHAPEFILE_ZIP, target_dir: Path = LOOKUP_DIR) -> Path:
    """Unzip the official TLC shapefile archive and return the ``.shp`` path."""
    zip_path = Path(zip_path)
    if not zip_path.exists():
        raise FileNotFoundError(
            f"{zip_path} missing. Run `python -m src.real_data_downloader --lookup-only` first."
        )
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(target_dir)
        names = [n for n in zf.namelist() if n.lower().endswith(".shp")]
    if not names:
        raise FileNotFoundError(f"No .shp member inside {zip_path.name}")
    shp = target_dir / names[0]
    log.info("shapefile extracted", extra={"shp": shp.name, "members": len(names)})
    return shp


def _field_index(field_names: list[str], *candidates: str) -> int | None:
    """Locate a field index case-insensitively among the DBF header names."""
    lowered = [f.lower().replace("_", "") for f in field_names]
    for cand in candidates:
        key = cand.lower().replace("_", "")
        if key in lowered:
            return lowered.index(key)
    return None


def _detect_crs(geom_interface: dict[str, Any]) -> str:
    """Infer whether the coordinates are already WGS84 or projected feet.

    The official TLC ``taxi_zones.shp`` ships in **NAD83 / New York Long Island
    (ftUS), EPSG:2263** -- a projected system whose coordinates are around
    ``x ~ 1.0e6, y ~ 2.0e5``. Longitude/latitude would never exceed 180 in
    magnitude, so the test is unambiguous.
    """
    coords = _first_coord(geom_interface)
    if coords is None:
        return "EPSG:4326"
    x, y = coords
    return "EPSG:4326" if abs(x) <= 180 and abs(y) <= 90 else "EPSG:2263"


def _first_coord(geometry: dict[str, Any]) -> tuple[float, float] | None:
    """Return the first (x, y) pair found anywhere in a GeoJSON geometry."""
    stack: list[Any] = [geometry.get("coordinates")]
    while stack:
        node = stack.pop()
        if isinstance(node, (list, tuple)):
            if len(node) == 2 and all(isinstance(v, (int, float)) for v in node):
                return float(node[0]), float(node[1])
            stack.extend(node)
    return None


def _wgs84_transformer(source_crs: str):
    """Build a pyproj transformer to WGS84; identity when already geographic."""
    from pyproj import CRS, Transformer

    if CRS.from_user_input(source_crs) == CRS.from_epsg(4326):
        return None
    return Transformer.from_crs(source_crs, "EPSG:4326", always_xy=True)


def _reproject_geometry(geometry: dict[str, Any], transformer) -> dict[str, Any]:
    """Reproject a GeoJSON geometry in place-safe fashion, rounding to 6 dp."""
    from shapely.geometry import mapping, shape
    from shapely.ops import transform as shapely_transform

    geom = shape(geometry)
    moved = shapely_transform(transformer.transform, geom)

    def _round(obj: Any) -> Any:
        if isinstance(obj, (list, tuple)):
            return [_round(v) for v in obj]
        if isinstance(obj, float):
            return round(obj, 6)
        return obj

    out = mapping(moved)
    return {"type": out["type"], "coordinates": _round(list(out["coordinates"]))}


def build_zone_geojson(
    shp_path: Path | None = None,
    out_path: Path = TAXI_ZONES_GEOJSON,
    lookup_csv: Path = TAXI_ZONE_LOOKUP_CSV,
) -> Path:
    """Convert the official TLC shapefile to a **WGS84** GeoJSON FeatureCollection.

    The source is EPSG:2263 (NY State Plane, US survey feet); every polygon is
    reprojected to EPSG:4326 with ``pyproj`` so the output is directly usable by
    Deck.gl, Tableau, Power BI shape maps and the LaTeX choropleth.
    """
    import shapefile  # pyshp

    shp_path = Path(shp_path) if shp_path else extract_shapefile()
    lookup = load_zone_lookup(lookup_csv).set_index("LocationID")

    reader = shapefile.Reader(str(shp_path))
    field_names = [f[0] for f in reader.fields[1:]]
    idx_locid = _field_index(field_names, "LocationID", "LOCATIONID", "loc_id", "objectid")
    idx_zone = _field_index(field_names, "zone", "ZONE")
    idx_boro = _field_index(field_names, "borough", "BOROUGH")
    idx_service = _field_index(field_names, "service_zone", "SERVICE_ZONE")

    features: list[dict[str, Any]] = []
    transformer = None
    source_crs = "EPSG:2263"
    for sr in reader.iterShapeRecords():
        rec = sr.record
        location_id = int(rec[idx_locid]) if idx_locid is not None else None
        props: dict[str, Any] = {
            "LocationID": location_id,
            "zone": rec[idx_zone] if idx_zone is not None else None,
            "borough": rec[idx_boro] if idx_boro is not None else None,
            "service_zone": rec[idx_service] if idx_service is not None else None,
        }
        if location_id is not None and location_id in lookup.index:
            row = lookup.loc[location_id]
            props["zone"] = row.get("zone", props["zone"])
            props["borough"] = row.get("borough", props["borough"])
            props["service_zone"] = row.get("service_zone", props["service_zone"])

        geometry = sr.shape.__geo_interface__
        if geometry.get("type") not in {"Polygon", "MultiPolygon"}:
            continue

        if transformer is None:
            source_crs = _detect_crs(geometry)
            transformer = _wgs84_transformer(source_crs)
            log.info("shapefile CRS detected", extra={"source_crs": source_crs})

        if transformer is not None:
            geometry = _reproject_geometry(geometry, transformer)

        features.append(
            {"type": "Feature", "id": location_id, "properties": props, "geometry": geometry}
        )

    _assert_wgs84_bounds(features)

    collection = {
        "type": "FeatureCollection",
        "name": "nyc_tlc_taxi_zones",
        "crs": {"type": "name", "properties": {"name": "urn:ogc:def:crs:OGC:1.3:CRS84"}},
        "source_crs": source_crs,
        "features": features,
    }
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(collection, separators=(",", ":")), encoding="utf-8")
    log.info(
        "geojson written",
        extra={
            "path": str(out_path),
            "features": len(features),
            "source_crs": source_crs,
            "mb": round(out_path.stat().st_size / 1048576, 2),
        },
    )
    return out_path


def _assert_wgs84_bounds(features: list[dict[str, Any]]) -> None:
    """Fail loudly if any polygon falls outside the five-boroughs envelope.

    The envelope is the single definition in :class:`src.config.QualityRules`,
    so the geospatial guard and the documented data contract can never drift.
    """
    rules = QUALITY_RULES
    bad = []
    for feat in features:
        coord = _first_coord(feat["geometry"])
        if coord is None:
            continue
        x, y = coord
        if not (rules.bbox_lon_min <= x <= rules.bbox_lon_max and rules.bbox_lat_min <= y <= rules.bbox_lat_max):
            bad.append((feat["properties"].get("LocationID"), round(x, 4), round(y, 4)))
    if bad:
        raise ValueError(
            f"{len(bad)} zones outside the NYC WGS84 envelope after reprojection: {bad[:5]}"
        )


# ---------------------------------------------------------------------------
# Attribute tables
# ---------------------------------------------------------------------------


def load_zone_lookup(csv_path: Path = TAXI_ZONE_LOOKUP_CSV) -> pd.DataFrame:
    """Load ``taxi_zone_lookup.csv`` with normalised column names."""
    csv_path = Path(csv_path)
    if not csv_path.exists():
        raise FileNotFoundError(
            f"{csv_path} missing. Run `python -m src.real_data_downloader --lookup-only` first."
        )
    df = pd.read_csv(csv_path)
    df.columns = [c.strip().lower().replace(" ", "_") for c in df.columns]
    df = df.rename(columns={"locationid": "LocationID"})
    if "LocationID" not in df.columns:
        df = df.rename(columns={df.columns[0]: "LocationID"})
    df["LocationID"] = df["LocationID"].astype(int)
    for col in ("zone", "borough", "service_zone"):
        if col in df.columns:
            df[col] = df[col].astype(str).str.strip().replace({"nan": "Unknown"})
    df = df.sort_values("LocationID").reset_index(drop=True)
    df["is_airport"] = df["LocationID"].isin(AIRPORT_LOCATION_IDS)
    df["is_manhattan"] = df.get("borough", "").eq(MANHATTAN_BOROUGH)
    log.info("zone lookup loaded", extra={"zones": len(df), "csv": csv_path.name})
    return df


def build_zone_centroids(
    geojson_path: Path = TAXI_ZONES_GEOJSON,
    out_path: Path = CENTROIDS_CSV,
) -> pd.DataFrame:
    """Compute area-weighted centroids for every zone polygon."""
    from shapely.geometry import shape

    geojson_path = Path(geojson_path)
    if not geojson_path.exists():
        build_zone_geojson(out_path=geojson_path)
    collection = json.loads(geojson_path.read_text(encoding="utf-8"))

    rows: list[dict[str, Any]] = []
    for feat in collection["features"]:
        geom = shape(feat["geometry"])
        if geom.is_empty:
            continue
        centroid = geom.centroid
        rows.append(
            {
                "LocationID": feat["properties"]["LocationID"],
                "zone": feat["properties"]["zone"],
                "borough": feat["properties"]["borough"],
                "service_zone": feat["properties"]["service_zone"],
                "centroid_lon": round(centroid.x, 6),
                "centroid_lat": round(centroid.y, 6),
                "area_deg2": float(geom.area),
                "is_airport": feat["properties"]["LocationID"] in AIRPORT_LOCATION_IDS,
            }
        )

    df = pd.DataFrame(rows).sort_values("LocationID").reset_index(drop=True)
    out_path = Path(out_path)
    df.to_csv(out_path, index=False)
    log.info("centroids written", extra={"path": str(out_path), "zones": len(df)})
    return df


def build_borough_geojson(
    zone_geojson: Path = TAXI_ZONES_GEOJSON,
    out_path: Path = BOROUGHS_GEOJSON,
) -> Path:
    """Dissolve the zone polygons into the five boroughs for context maps."""
    from shapely.geometry import mapping, shape
    from shapely.ops import unary_union

    collection = json.loads(Path(zone_geojson).read_text(encoding="utf-8"))
    buckets: dict[str, list[Any]] = {}
    for feat in collection["features"]:
        borough = feat["properties"].get("borough") or "Unknown"
        buckets.setdefault(borough, []).append(shape(feat["geometry"]))

    features = []
    for borough, geoms in buckets.items():
        merged = unary_union(geoms)
        if merged.is_empty:
            continue
        features.append(
            {
                "type": "Feature",
                "properties": {"borough": borough},
                "geometry": mapping(merged),
            }
        )

    out = {"type": "FeatureCollection", "name": "nyc_boroughs", "features": features}
    out_path = Path(out_path)
    out_path.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")
    log.info("borough geojson written", extra={"path": str(out_path), "boroughs": len(features)})
    return out_path


# ---------------------------------------------------------------------------
# Distance matrix
# ---------------------------------------------------------------------------


def haversine_matrix(centroids: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """Great-circle distance matrix (miles) between all zone centroids.

    Returns
    -------
    ids : np.ndarray, shape (Z,)
        ``LocationID`` order used by the matrix.
    dist_miles : np.ndarray, shape (Z, Z)
    """
    lat = np.radians(centroids["centroid_lat"].to_numpy(dtype=float))
    lon = np.radians(centroids["centroid_lon"].to_numpy(dtype=float))
    ids = centroids["LocationID"].to_numpy(dtype=int)

    dlat = lat[:, None] - lat[None, :]
    dlon = lon[:, None] - lon[None, :]
    a = np.sin(dlat / 2.0) ** 2 + np.cos(lat[:, None]) * np.cos(lat[None, :]) * np.sin(dlon / 2.0) ** 2
    c = 2.0 * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))
    earth_radius_miles = 3958.7613
    return ids, earth_radius_miles * c


def build_distance_matrix(out_path: Path = LOOKUP_DIR / "zone_distance_matrix.parquet") -> pd.DataFrame:
    """Persist the zone-to-zone distance matrix as a long-format Parquet table."""
    centroids = build_zone_centroids()
    ids, dist = haversine_matrix(centroids)
    n = len(ids)
    frame = pd.DataFrame(
        {
            "origin_zone_id": np.repeat(ids, n),
            "dest_zone_id": np.tile(ids, n),
            "distance_miles": dist.ravel().round(4),
        }
    )
    frame = frame[frame["origin_zone_id"] != frame["dest_zone_id"]]
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(out_path, index=False)
    log.info("distance matrix written", extra={"pairs": len(frame), "path": str(out_path)})
    return frame


# ---------------------------------------------------------------------------
# Convenience
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GeoAssets:
    """Resolved handles to every geospatial artefact."""

    zone_lookup: pd.DataFrame
    geojson_path: Path
    centroids: pd.DataFrame
    boroughs_path: Path


def ensure_geo_assets() -> GeoAssets:
    """Build (idempotently) and return every geospatial artefact."""
    if not TAXI_ZONES_GEOJSON.exists():
        build_zone_geojson()
    lookup = load_zone_lookup()
    centroids = (
        pd.read_csv(CENTROIDS_CSV) if CENTROIDS_CSV.exists() else build_zone_centroids()
    )
    if not BOROUGHS_GEOJSON.exists():
        build_borough_geojson()
    return GeoAssets(
        zone_lookup=lookup,
        geojson_path=TAXI_ZONES_GEOJSON,
        centroids=centroids,
        boroughs_path=BOROUGHS_GEOJSON,
    )


if __name__ == "__main__":  # pragma: no cover - manual utility
    assets = ensure_geo_assets()
    print(f"zones          : {len(assets.zone_lookup)}")
    print(f"geojson        : {assets.geojson_path}")
    print(f"centroids      : {len(assets.centroids)} rows")
    print(f"boroughs       : {assets.boroughs_path}")
    print(assets.zone_lookup.head(10).to_string(index=False))
