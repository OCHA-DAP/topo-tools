# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "duckdb",
#     "pyogrio",
# ]
# ///
"""Convert source layers to GeoParquet, or GeoParquet layers to one candidate GDB.

uv run <skill-dir>/scripts/convert.py to-parquet <src> <dst-dir>
uv run <skill-dir>/scripts/convert.py to-gdb <out.gdb> [<name>=]<layer.parquet>...
"""

import argparse
import json
import logging
import re
import sys
import unicodedata
from collections.abc import Iterable
from pathlib import Path

import duckdb
import numpy as np
import pyogrio.raw

logging.basicConfig(format="%(message)s", level=logging.INFO)
log = logging.getLogger(__name__)

_CHUNK_SIZE = 10_000
_GDB_LAYER_OPTIONS = {"TARGET_ARCGIS_VERSION": "ARCGIS_PRO_3_2_OR_LATER"}
_COPY_OPTIONS = (
    "FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL 15, GEOPARQUET_VERSION 'V2'"
)
_DTYPE_KIND_TO_SQL = {
    "O": "VARCHAR",
    "i": "BIGINT",
    "u": "BIGINT",
    "f": "DOUBLE",
    "b": "BOOLEAN",
    "M": "TIMESTAMP",
}


def _connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute("INSTALL spatial; LOAD spatial; SET geometry_always_xy = true;")
    return con


def _sql_str(value: str | Path) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _ascii_name(name: str) -> str:
    return unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()


def _source_layers(con: duckdb.DuckDBPyConnection, src: Path) -> dict[str, dict]:
    """Layer name to GDAL's own layer metadata (count, fields, geometry fields)."""
    (layers,) = con.execute(
        f"SELECT layers FROM ST_Read_Meta({_sql_str(src)})"
    ).fetchone()
    return {layer["name"]: layer for layer in layers}


def get_layers(path: Path) -> list[str]:
    """Return layer names from a spatial archive."""
    return [name for name, _geom_type in pyogrio.list_layers(str(path))]


def _field_sql_types(
    path: Path, layer: str, encoding: str | None = None
) -> dict[str, str]:
    """Map each field name to its DuckDB SQL type, from the layer's own definitions."""
    info = pyogrio.read_info(str(path), layer=layer, encoding=encoding)
    return {
        name: _DTYPE_KIND_TO_SQL.get(np.dtype(dtype).kind, "VARCHAR")
        for name, dtype in zip(info["fields"], info["dtypes"], strict=True)
    }


def _read_chunk(
    gdb_path: Path, layer: str, offset: int, encoding: str | None = None
) -> tuple[dict, int]:
    """Read up to _CHUNK_SIZE features as numpy arrays, dropping all-NULL fields.

    DuckDB's numpy registration errors on a large all-NULL object array.
    """
    meta, _fids, geometry, field_data = pyogrio.raw.read(
        str(gdb_path),
        layer=layer,
        skip_features=offset,
        max_features=_CHUNK_SIZE,
        encoding=encoding,
    )
    cols = {}
    for name, raw_arr in zip(meta["fields"], field_data, strict=True):
        if raw_arr.dtype.kind == "M":
            cols[name] = raw_arr.astype("datetime64[us]")
        elif raw_arr.dtype == object and all(v is None for v in raw_arr):
            continue
        else:
            cols[name] = raw_arr
    cols["_geom_wkb"] = geometry
    return cols, len(geometry)


def convert_layer(  # noqa: PLR0913
    con: duckdb.DuckDBPyConnection,
    gdb_path: Path,
    layer: str,
    dst: Path,
    *,
    encoding: str | None = None,
    crs: str | None = None,
) -> None:
    """Convert one layer to GeoParquet via chunked pyogrio reads + DuckDB writes."""
    if dst.exists():
        row = con.execute(f"SELECT COUNT(*) FROM '{dst}'").fetchone()
        count = row[0] if row else 0
        log.info("  skip %s (exists, %s features)", dst.name, f"{count:,}")
        return
    dst.parent.mkdir(parents=True, exist_ok=True)

    field_types = _field_sql_types(gdb_path, layer, encoding)
    geometry_type = "GEOMETRY"
    if crs is not None:
        escaped = crs.replace("'", "''")
        geometry_type = f"GEOMETRY('{escaped}')"
    table = '"_convert_' + layer.replace('"', '""') + '"'
    con.execute(f"DROP TABLE IF EXISTS {table}")
    cols_sql = ", ".join(
        f'"{name}" {sql_type}' for name, sql_type in field_types.items()
    )
    con.execute(f"CREATE TABLE {table} (geometry {geometry_type}, {cols_sql})")

    offset, total = 0, 0
    while True:
        cols, n = _read_chunk(gdb_path, layer, offset, encoding)
        if n == 0:
            break
        con.register("_chunk", cols)
        select_list = [f"ST_GeomFromWKB(_geom_wkb)::{geometry_type} AS geometry"] + [
            f'"{name}"' if name in cols else f'NULL::{sql_type} AS "{name}"'
            for name, sql_type in field_types.items()
        ]
        con.execute(f"INSERT INTO {table} SELECT {', '.join(select_list)} FROM _chunk")
        con.unregister("_chunk")
        total += n
        offset += _CHUNK_SIZE

    source = table
    if crs is not None:
        source = (
            f"(SELECT * REPLACE (ST_Transform(geometry, 'OGC:CRS84') AS geometry) "
            f"FROM {table})"
        )
    con.execute(f"COPY {source} TO '{dst}' ({_COPY_OPTIONS})")
    con.execute(f"DROP TABLE {table}")
    log.info("  %s: %s features", dst.name, f"{total:,}")


def to_parquet(
    src: Path,
    dst_dir: Path,
    encoding: str | None = None,
    layers: Iterable[str] | None = None,
) -> None:
    """Convert src's layers (all, or `layers`) to GeoParquet, checking counts."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    con = _connect()
    is_gdb = src.suffix.lower() == ".gdb"
    meta = {} if is_gdb else _source_layers(con, src)
    wanted = None if layers is None else set(layers)
    layers = [
        layer
        for layer in (get_layers(src) if is_gdb else list(meta))
        if wanted is None or layer in wanted
    ]
    mismatches = []
    for layer in layers:
        stem = layer if len(layers) > 1 or is_gdb else src.stem
        dst = dst_dir / f"{_ascii_name(stem)}.parquet"
        if is_gdb:
            info = pyogrio.read_info(str(src), layer=layer)
            if info["geometry_type"] is None:
                log.info("%s: skipped, no geometry column", layer)
                continue
            # ST_Read_Meta lists no layers in an Esri GDB; DuckDB rejects WKT1 here.
            crs = info["crs"]
            if crs and crs.lstrip().startswith(("PROJCS", "GEOGCS", "COMPD_CS")):
                log.warning("%s: CRS has no authority code, written without one", layer)
                crs = None
        else:
            geometry_fields = meta[layer]["geometry_fields"]
            if not geometry_fields:
                log.info("%s: skipped, no geometry column", layer)
                continue
            crs = (geometry_fields[0]["crs"] or {}).get("projjson")
        if dst.exists():
            sys.exit(f"Refusing to overwrite {dst}")
        # ST_Read returns 0 rows on Esri GDBs, and off Windows can't decode CP1252.
        convert_layer(con, src, layer, dst, encoding=encoding, crs=crs)
        expected = pyogrio.read_info(str(src), layer=layer)["features"]
        (written,) = con.execute(f"SELECT count(*) FROM {_sql_str(dst)}").fetchone()
        log.info("%s: source %s, written %s", dst.name, expected, written)
        if written != expected:
            mismatches.append(dst.name)
    if mismatches:
        sys.exit(f"Feature-count mismatch: {', '.join(mismatches)}")


def _parquet_crs(con: duckdb.DuckDBPyConnection, path: Path) -> str:
    """Return the geometry CRS from GeoParquet metadata, EPSG:4326 when absent."""
    row = con.execute(
        f"SELECT decode(value) FROM parquet_kv_metadata({_sql_str(path)}) "
        "WHERE decode(key) = 'geo'"
    ).fetchone()
    crs = json.loads(row[0])["columns"]["geometry"].get("crs") if row else None
    return json.dumps(crs) if crs else "EPSG:4326"


def _geometry_type(con: duckdb.DuckDBPyConnection, path: Path) -> str | None:
    """Return the single type every feature is promoted to, None with no geometry."""
    columns = [
        c for (c, *_) in con.execute(f"DESCRIBE FROM {_sql_str(path)}").fetchall()
    ]
    if "geometry" not in columns:
        return None
    types = {
        t.removeprefix("MULTI")
        for (t,) in con.execute(
            f"SELECT DISTINCT ST_GeometryType(geometry)::VARCHAR FROM {_sql_str(path)} "
            "WHERE geometry IS NOT NULL"
        ).fetchall()
    }
    if len(types) > 1:
        sys.exit(f"{path.name}: mixed geometry types {sorted(types)}")
    if not types:
        return None
    return {"POLYGON": "MultiPolygon", "LINESTRING": "MultiLineString"}.get(
        types.pop(), "Point"
    )


def to_gdb(out: Path, layers: list[str]) -> None:
    """Write each `[name=]path` GeoParquet file as one FileGDB layer, in row order."""
    if out.exists():
        sys.exit(f"Refusing to overwrite {out}")
    named = []
    for arg in layers:
        name, _, path_str = arg.rpartition("=")
        path = Path(path_str)
        name = name or path.stem
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name):
            sys.exit(f"Invalid FileGDB layer name {name!r}: start with a letter")
        named.append((name, path))
    seen: dict[str, Path] = {}
    for name, path in named:
        # FileGDB layer names are case-insensitive.
        if name.lower() in seen:
            sys.exit(f"Layer {name!r} given twice: {seen[name.lower()]} and {path}")
        seen[name.lower()] = path
    out.parent.mkdir(parents=True, exist_ok=True)
    con = _connect()
    for name, path in named:
        geometry_type = _geometry_type(con, path)
        columns = [
            c for (c, *_) in con.execute(f"DESCRIBE FROM {_sql_str(path)}").fetchall()
        ]
        exclude = (
            "geometry, file_row_number" if "geometry" in columns else "file_row_number"
        )
        geom_sql = ", ST_AsWKB(geometry) AS _geom_wkb" if geometry_type else ""
        (total,) = con.execute(f"SELECT count(*) FROM {_sql_str(path)}").fetchone()
        # An empty report still becomes a layer, so one write runs with no rows.
        for offset in range(0, max(total, 1), _CHUNK_SIZE):
            chunk = con.execute(
                f"SELECT * EXCLUDE ({exclude}){geom_sql} "
                f"FROM read_parquet({_sql_str(path)}, file_row_number = true) "
                f"WHERE file_row_number >= {offset} "
                f"AND file_row_number < {offset + _CHUNK_SIZE} "
                f"ORDER BY file_row_number"
            ).fetchnumpy()
            geometry = None
            if geometry_type:
                wkb = chunk.pop("_geom_wkb")
                geometry = np.array(
                    [
                        None if m else bytes(g)
                        for g, m in zip(
                            np.ma.getdata(wkb), np.ma.getmaskarray(wkb), strict=True
                        )
                    ],
                    object,
                )
            fields = list(chunk)
            pyogrio.raw.write(
                str(out),
                geometry,
                [np.ma.getdata(chunk[f]) for f in fields],
                fields,
                field_mask=[np.ma.getmaskarray(chunk[f]) for f in fields],
                layer=name,
                driver="OpenFileGDB",
                geometry_type=geometry_type,
                crs=_parquet_crs(con, path) if geometry_type else None,
                promote_to_multi=geometry_type not in (None, "Point"),
                append=offset > 0,
                layer_options=_GDB_LAYER_OPTIONS,
            )
        info = pyogrio.read_info(str(out), layer=name)
        log.info("%s: source %s, written %s", name, total, info["features"])
        if info["features"] != total:
            sys.exit(f"Feature-count mismatch: {name}")


def main() -> None:
    """Dispatch the to-parquet/to-gdb subcommands."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("to-parquet", help="SHP/GPKG/GeoJSON/GDB to GeoParquet")
    p.add_argument("src", type=Path)
    p.add_argument("dst_dir", type=Path)
    p.add_argument(
        "--encoding", help="source text encoding when it has no .cpg (e.g. cp1252)"
    )
    g = sub.add_parser("to-gdb", help="GeoParquet layers to one FileGDB")
    g.add_argument("out", type=Path)
    g.add_argument("layers", nargs="+", metavar="[NAME=]PARQUET")
    args = parser.parse_args()
    if args.command == "to-parquet":
        to_parquet(args.src, args.dst_dir, args.encoding)
    else:
        to_gdb(args.out, args.layers)


if __name__ == "__main__":
    main()
