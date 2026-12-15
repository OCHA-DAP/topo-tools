# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "duckdb",
# ]
# ///
"""Nest a supplemental (partial) level inside its base level.

Run from the workspace root:

    uv run <skill-dir>/scripts/supplemental.py clip <supplemental> <base> <out> \
        --code-field adm{n}_pcode
    uv run <skill-dir>/scripts/supplemental.py check <supplemental> <base> \
        --code-field adm{n}_pcode
"""

import argparse
import logging
import re
import sys
from pathlib import Path

import duckdb

logging.basicConfig(format="%(message)s", level=logging.INFO)
log = logging.getLogger(__name__)

_COPY_OPTIONS = (
    "FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL 15, GEOPARQUET_VERSION 'V2'"
)
_LISTED = 20


def _connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute("INSTALL spatial; LOAD spatial; SET geometry_always_xy = true;")
    return con


def _levels(con: duckdb.DuckDBPyConnection, path: Path, code_field: str) -> list[int]:
    """Levels whose code column, per code_field, the file has."""
    columns = {r[0] for r in con.execute(f"DESCRIBE FROM '{path}'").fetchall()}
    pattern = re.compile("^" + re.escape(code_field).replace(r"\{n\}", r"(\d+)") + "$")
    return sorted(int(m[1]) for c in columns if (m := pattern.match(c)))


def _deepest(
    con: duckdb.DuckDBPyConnection, supplemental: Path, base: Path, code_field: str
) -> tuple[int, int]:
    level = max(_levels(con, supplemental, code_field))
    parent = max(_levels(con, base, code_field))
    if parent != level - 1:
        sys.exit(f"{base} is level {parent}, not the level above {level}")
    return level, parent


def clip(supplemental: Path, base: Path, out: Path, code_field: str) -> None:
    """Write each supplemental unit cut to its parent base unit."""
    con = _connect()
    level, parent = _deepest(con, supplemental, base, code_field)
    code, parent_code = code_field.format(n=level), code_field.format(n=parent)
    con.execute(f"""
        CREATE TABLE clipped AS
        SELECT s.* EXCLUDE (geometry),
               ST_Intersection(s.geometry, b.geometry) AS geometry,
               b."{parent_code}" IS NULL AS orphan
        FROM '{supplemental}' s
        LEFT JOIN (
            SELECT "{parent_code}", ST_Union_Agg(geometry) AS geometry
            FROM '{base}' GROUP BY ALL
        ) b USING ("{parent_code}")
    """)
    dropped = con.execute(f"""
        SELECT "{code}", orphan FROM clipped
        WHERE orphan OR geometry IS NULL OR ST_IsEmpty(geometry)
           OR ST_Area(geometry) = 0
        ORDER BY 1
    """).fetchall()
    for unit, orphan in dropped[:_LISTED]:
        reason = "no base unit with its parent code" if orphan else "outside its parent"
        log.info("dropped %s: %s", unit, reason)
    if len(dropped) > _LISTED:
        log.info("... and %d more", len(dropped) - _LISTED)
    con.execute(f"""
        COPY (
            SELECT * EXCLUDE (orphan, geometry),
                   ST_CollectionExtract(geometry, 3) AS geometry
            FROM clipped
            WHERE NOT orphan AND NOT ST_IsEmpty(geometry) AND ST_Area(geometry) > 0
        ) TO '{out}' ({_COPY_OPTIONS})
    """)
    kept = con.execute(f"SELECT count(*) FROM '{out}'").fetchall()[0][0]
    log.info("kept %d units, dropped %d", kept, len(dropped))


def check(supplemental: Path, base: Path, code_field: str) -> None:
    """Exit non-zero when a unit's coarser codes differ from its base unit's."""
    con = _connect()
    _, parent = _deepest(con, supplemental, base, code_field)
    coarser = [code_field.format(n=n) for n in range(parent + 1)]
    pairs = " OR ".join(f's."{c}" IS DISTINCT FROM b."{c}"' for c in coarser)
    cols = ", ".join(f's."{c}"' for c in coarser)
    rows = con.execute(f"""
        WITH s AS (
            SELECT *, (ST_MaximumInscribedCircle(geometry)).center AS pt
            FROM '{supplemental}'
        )
        SELECT {cols}, b."{coarser[-1]}" AS base_code
        FROM s LEFT JOIN '{base}' b ON ST_Within(s.pt, b.geometry)
        WHERE b."{coarser[-1]}" IS NULL OR {pairs}
    """).fetchall()
    for row in rows[:_LISTED]:
        log.info("mismatch: %s, base unit %s", row[:-1], row[-1])
    if rows:
        sys.exit(f"{len(rows)} supplemental unit(s) carry codes unlike their base unit")
    log.info("every supplemental unit carries its base unit's codes")


def main() -> None:
    """Parse the subcommand and run it."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("clip", "check"):
        cmd = sub.add_parser(name)
        cmd.add_argument("supplemental", type=Path)
        cmd.add_argument("base", type=Path)
        if name == "clip":
            cmd.add_argument("out", type=Path)
        cmd.add_argument("--code-field", default="adm{n}_pcode")
    args = parser.parse_args()
    if args.command == "clip":
        clip(args.supplemental, args.base, args.out, args.code_field)
    else:
        check(args.supplemental, args.base, args.code_field)


if __name__ == "__main__":
    main()
