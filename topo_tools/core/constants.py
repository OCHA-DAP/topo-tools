"""Shared, tool-neutral constants used by more than one pipeline."""

import re

SNAP_TOLERANCE = 0.00000001
WORLD_BOUNDS_WKT = "POLYGON((-180 -90, 180 -90, 180 90, -180 90, -180 -90))"
# A clip-detached piece merges into a neighbour only below this fraction of its
# own source part's kept piece; else it is reported.
DETACHED_MERGE_MAX_RATIO = 0.01
# A detached piece mostly outside its unit's original footprint is extension fill.
DETACHED_MAX_ORIGINAL_SHARE = 0.5
# Original land clipped away next to a piece, over its area; below this the
# original drew the piece as a lobe joined only at a pinch point.
DETACHED_MIN_NECK_RATIO = 0.1
# Notches: unshared edges of two units within NOTCH_SPACING / 8 of each other
# for at least NOTCH_MIN_SCORE spacings, edge-extend's default point spacing.
NOTCH_SPACING = 0.0002
NOTCH_MIN_SCORE = 2
# A flagged segment's endpoint moves onto the other unit only within this
# share of the segment's own length.
NOTCH_MAX_GAP_RATIO = 1 / 10
# An enclosed gap is a sliver when its mean width is at most this share of its
# edges' mean segment length (2 * area * vertices / perimeter^2).
SLIVER_GAP_MAX_RATIO = 0.2
# Degrees around a notch inside which its two units are cut and rebuilt.
NOTCH_WINDOW_MARGIN = 0.002
# NSIDC EASE-Grid 2.0 equal-area (EPSG:6933), used by match/change to rank/compute
# areas for cross-polygon area comparison (never stored).
EQUAL_AREA_CRS = "EPSG:6933"
# Every geometry is read, stored, and written tagged with this CRS (WGS84
# lon/lat, the GeoParquet default, so its `geo` metadata omits the crs key).
CRS = "OGC:CRS84"
# Shapefile/GPKG/GeoJSON exports; GDAL writes the standard WGS84 definition for it.
GDAL_CRS = "EPSG:4326"
GEOMETRY_TYPE = f"GEOMETRY('{CRS}')"
# Intermediate (subprocess hand-off) Parquet; V1 GeoParquet tags CRS-less as CRS84.
PARQUET_OPTS = "(FORMAT PARQUET, GEOPARQUET_VERSION 'V2')"
# Column names DuckDB's GDAL COPY writer treats specially as the feature's
# implicit FID; COPY (FORMAT GDAL) fails outright if either is present.
RESERVED_COLUMN_NAMES = ("fid", "OGC_FID")

# GIS bookkeeping columns map/refactor exclude as noise, not "real" source
# data: case-insensitive exact match, not a heuristic.
NOISE_COLUMNS = frozenset(
    {
        "objectid",
        "globalid",
        "fid",
        "shape_leng",
        "shape_length",
        "shape__length",
        "shape_area",
        "shape__area",
        "bbox",
        # GRASS GIS's per-feature category ID.
        "cat",
        # GDAL's own synthesized feature index, see RESERVED_COLUMN_NAMES.
        "ogc_fid",
        "ogc_fid_orig",
        "fid_orig",
    }
)

NUMERIC_DUCKDB_TYPE_PREFIXES = (
    "TINYINT",
    "SMALLINT",
    "INTEGER",
    "BIGINT",
    "HUGEINT",
    "UTINYINT",
    "USMALLINT",
    "UINTEGER",
    "UBIGINT",
    "UHUGEINT",
    "FLOAT",
    "DOUBLE",
    "DECIMAL",
    "REAL",
)


def is_numeric_duckdb_type(duckdb_type: str) -> bool:
    """Check a `DESCRIBE`-reported DuckDB column type is a numeric one."""
    return duckdb_type.upper().startswith(NUMERIC_DUCKDB_TYPE_PREFIXES)


FLOATING_DUCKDB_TYPE_PREFIXES = ("FLOAT", "DOUBLE", "DECIMAL", "REAL")


def is_floating_duckdb_type(duckdb_type: str) -> bool:
    """Check a `DESCRIBE`-reported DuckDB column type is a continuous/fractional one."""
    return duckdb_type.upper().startswith(FLOATING_DUCKDB_TYPE_PREFIXES)


TEMPORAL_DUCKDB_TYPE_PREFIXES = ("DATE", "TIME", "TIMESTAMP", "INTERVAL")


def is_temporal_duckdb_type(duckdb_type: str) -> bool:
    """Check a `DESCRIBE`-reported DuckDB column type is a date/time one."""
    return duckdb_type.upper().startswith(TEMPORAL_DUCKDB_TYPE_PREFIXES)


_NOISE_SUFFIX_RE = re.compile(r"_(\d+)$")
# ESRI Shapefile's DBF driver caps field names at this many characters total,
# truncating the base name to make room for a disambiguating "_N" suffix.
_DBF_FIELD_NAME_LIMIT = 10


def is_noise_column(name: str) -> bool:
    """Check name, or its GDAL collision-suffixed/DBF-truncated form, is noise."""
    lowered = name.lower()
    if lowered in NOISE_COLUMNS:
        return True
    match = _NOISE_SUFFIX_RE.search(lowered)
    if not match:
        return False
    base = lowered[: match.start()]
    if base in NOISE_COLUMNS:
        return True
    return len(lowered) == _DBF_FIELD_NAME_LIMIT and any(
        noise.startswith(base) for noise in NOISE_COLUMNS
    )


# Geometries with at least this many vertices are split before per-row joins.
SUBDIVIDE_MIN_VERTICES = 5000
# Most vertices any split piece may have.
SUBDIVIDE_MAX_VERTICES = 1350
# An overlay polygon whose clipped rows' area falls short by more than this
# share of its own area is checked for uncovered (gap) area.
UNCOVERED_AREA_RATIO = 1e-9
# Input vertices one batch of clip input/tile pairs may carry.
CLIP_PAIR_VERTEX_BUDGET = 20_000_000
# core.coverage.invalid_edge_issues stops a batch of part pairs after this long.
INVALID_EDGE_BATCH_SECONDS = 300

PARQUET_COPY = "(FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL 15)"
GEOPARQUET_COPY = (
    "(FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL 15, GEOPARQUET_VERSION 'V2')"
)
COPY_OPTS = {
    ".parquet": GEOPARQUET_COPY,
    ".gpkg": "WITH (FORMAT GDAL, DRIVER 'GPKG')",
    ".geojson": "WITH (FORMAT GDAL, DRIVER 'GeoJSON')",
    ".shp": "WITH (FORMAT GDAL, DRIVER 'ESRI Shapefile')",
}
TABLE_COPY_OPTS = {
    ".csv": "(FORMAT CSV, HEADER)",
    ".parquet": PARQUET_COPY,
}
