# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "duckdb",
# ]
# ///
"""Split a previous release and a new source into one folder per adm0 code.

Run from the workspace root:

    uv run <skill-dir>/scripts/locations.py split <iso3> <version> <new>... [--write]
    uv run <skill-dir>/scripts/locations.py outline <loc> <version>
    uv run <skill-dir>/scripts/locations.py append <file> <loc> <version>

split reads 02_working/{iso3}/{version}/00a_old/ (fetch_reference.py's output) and
the new source. An adm0 code is a location when the source covers at least half of
one of its admin1 units; within it, an admin1 unit is replaced when the source covers
at least half of it, else carried. Without --write it prints the proposal; with it,
each location gets 02_working/{loc}/{loc_version}/ with that code's 00a_old/ rows,
the source units whose largest overlap is one of its replaced units in 00b_new/, and
carried.json. outline writes 03_edge_matching/{loc}_admin0.parquet from the replaced
units. append adds the carried units to a stage 3 output, in place.
"""

import argparse
import json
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
_MIN_COVER = 0.5
_LEVEL_FILE = re.compile(r"_admin(\d+)\.parquet$")


def _connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute("INSTALL spatial; LOAD spatial; SET geometry_always_xy = true;")
    return con


def _sql_str(value: str | Path) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _level_files(old_dir: Path, code: str) -> dict[int, Path]:
    files = {}
    for path in old_dir.glob(f"{code}_admin*.parquet"):
        if m := _LEVEL_FILE.search(path.name):
            files[int(m[1])] = path
    return files


def _wgs84(column: str = "geometry") -> str:
    return f"ST_Transform({column}, 'OGC:CRS84')"


def _bbox(alias: str) -> str:
    return (
        f"ST_XMin({alias}.geom) AS xmin, ST_XMax({alias}.geom) AS xmax, "
        f"ST_YMin({alias}.geom) AS ymin, ST_YMax({alias}.geom) AS ymax"
    )


def _overlaps(a: str, b: str) -> str:
    return (
        f"{a}.xmin <= {b}.xmax AND {a}.xmax >= {b}.xmin "
        f"AND {a}.ymin <= {b}.ymax AND {a}.ymax >= {b}.ymin"
    )


def _load_overlaps(
    con: duckdb.DuckDBPyConnection, admin1: Path, new: list[Path]
) -> None:
    """Tables a1 (admin1 units), n_k (each source file) and ov_k (overlap areas)."""
    con.execute(f"""
        CREATE TABLE a1 AS SELECT *, {_bbox("d")} FROM (
            SELECT adm0_pcode, adm1_pcode, adm1_name, {_wgs84()} AS geom,
                ST_Area_Spheroid({_wgs84()}) AS area
            FROM read_parquet({_sql_str(admin1)})) d
    """)
    for k, path in enumerate(new):
        con.execute(f"""
            CREATE TABLE n_{k} AS SELECT *, {_bbox("d")} FROM (
                SELECT row_number() OVER () AS rid, {_wgs84()} AS geom
                FROM read_parquet({_sql_str(path)})) d;
            CREATE TABLE ov_{k} AS
            SELECT n.rid, a.adm1_pcode,
                ST_Area_Spheroid(ST_Intersection(n.geom, a.geom)) AS area
            FROM n_{k} n JOIN a1 a ON {_overlaps("n", "a")}
            WHERE ST_Intersects(n.geom, a.geom);
            CREATE TABLE best_{k} AS
            SELECT rid, arg_max(adm1_pcode, area) AS adm1_pcode
            FROM ov_{k} GROUP BY rid;
        """)


def _proposal(con: duckdb.DuckDBPyConnection, finest: int) -> dict[str, dict]:
    """Location code to its replaced and carried admin1 codes."""
    rows = con.execute(f"""
        SELECT a.adm0_pcode, a.adm1_pcode, a.adm1_name,
            coalesce(sum(o.area), 0) / a.area AS cover
        FROM a1 a LEFT JOIN ov_{finest} o USING (adm1_pcode)
        GROUP BY a.adm0_pcode, a.adm1_pcode, a.adm1_name, a.area
        ORDER BY a.adm0_pcode, a.adm1_pcode
    """).fetchall()
    proposal: dict[str, dict] = {}
    for adm0, adm1, name, cover in rows:
        entry = proposal.setdefault(adm0, {"replaced": [], "carried": []})
        kind = "replaced" if cover >= _MIN_COVER else "carried"
        entry[kind].append((adm1, name, cover))
    return {code: p for code, p in proposal.items() if p["replaced"]}


def _version(con: duckdb.DuckDBPyConnection, code: str) -> str:
    """Next version after the code's own `version` values in admin1."""
    (version,) = con.execute(
        f"SELECT max(version) FROM old_1 WHERE adm0_pcode = {_sql_str(code)}"
    ).fetchall()[0]
    if version is None:
        sys.exit(f"admin1 has no version for {code}")
    return f"v{int(version) + 1:02d}"


def _load_tables(
    con: duckdb.DuckDBPyConnection, levels: dict[int, Path], new: list[Path]
) -> None:
    """Copy every input into memory, since a location's folder can be the input's."""
    for n, path in levels.items():
        con.execute(f"CREATE TABLE old_{n} AS FROM read_parquet({_sql_str(path)})")
    for k, path in enumerate(new):
        con.execute(f"""
            CREATE TABLE src_{k} AS
            SELECT row_number() OVER () AS rid, * FROM read_parquet({_sql_str(path)});
        """)


def _write_location(  # noqa: PLR0913
    con: duckdb.DuckDBPyConnection,
    code: str,
    entry: dict,
    *,
    levels: dict[int, Path],
    new: list[Path],
    counts: list[int],
    input_version: tuple[str, str],
) -> None:
    """Write one location's 00a_old/, 00b_new/ and carried.json."""
    loc = code.lower()
    iso3, version = input_version
    loc_version = version if loc == iso3 else _version(con, code)
    root = Path("02_working") / loc / loc_version
    (root / "00a_old").mkdir(parents=True, exist_ok=True)
    (root / "00b_new").mkdir(parents=True, exist_ok=True)
    for n in levels:
        dst = root / "00a_old" / f"{loc}_admin{n}.parquet"
        con.execute(f"""
            COPY (FROM old_{n} WHERE adm0_pcode = {_sql_str(code)})
            TO {_sql_str(dst)} ({_COPY_OPTIONS})
        """)
    replaced = ", ".join(_sql_str(adm1) for adm1, _, _ in entry["replaced"])
    for k, path in enumerate(new):
        dst = root / "00b_new" / path.name
        con.execute(f"""
            COPY (SELECT s.* EXCLUDE (rid)
                  FROM src_{k} s JOIN best_{k} b USING (rid)
                  WHERE b.adm1_pcode IN ({replaced}) ORDER BY s.rid)
            TO {_sql_str(dst)} ({_COPY_OPTIONS})
        """)
        (kept,) = con.execute(f"SELECT count(*) FROM {_sql_str(dst)}").fetchall()[0]
        log.info("%s: %s of %s source units", dst, kept, counts[k])
    carried = [adm1 for adm1, _, _ in entry["carried"]]
    (root / "carried.json").write_text(json.dumps({"carried": carried}) + "\n")
    log.info("%s: version %s, carried %s", loc, loc_version, carried or "none")


def split(iso3: str, version: str, new: list[Path], *, write: bool) -> None:
    """Propose locations, and with write=True create their folders."""
    old_dir = Path("02_working") / iso3 / version / "00a_old"
    levels = _level_files(old_dir, iso3)
    if 1 not in levels:
        sys.exit(f"{old_dir}/{iso3}_admin1.parquet is missing")
    con = _connect()
    _load_overlaps(con, levels[1], new)
    counts = [
        con.execute(f"SELECT count(*) FROM n_{k}").fetchall()[0][0]
        for k in range(len(new))
    ]
    proposal = _proposal(con, counts.index(max(counts)))
    if not proposal:
        sys.exit("The new source covers no admin1 unit of the previous release by half")
    for code, entry in proposal.items():
        log.info("%s:", code)
        for kind in ("replaced", "carried"):
            for adm1, name, cover in entry[kind]:
                log.info("  %s %s %s (%.0f%% covered)", kind, adm1, name, cover * 100)
    replaced = ", ".join(
        _sql_str(adm1) for e in proposal.values() for adm1, _, _ in e["replaced"]
    )
    for k, path in enumerate(new):
        (left,) = con.execute(f"""
            SELECT count(*) FROM n_{k} n LEFT JOIN best_{k} b USING (rid)
            WHERE b.adm1_pcode IS NULL OR b.adm1_pcode NOT IN ({replaced})
        """).fetchall()[0]
        if left:
            log.warning("%s: %s source units match no replaced unit", path, left)
    if write:
        _load_tables(con, levels, new)
        for code, entry in proposal.items():
            _write_location(
                con,
                code,
                entry,
                levels=levels,
                new=new,
                counts=counts,
                input_version=(iso3, version),
            )


def _columns(con: duckdb.DuckDBPyConnection, path: Path) -> list[str]:
    return [
        r[0]
        for r in con.execute(
            f"DESCRIBE SELECT * FROM read_parquet({_sql_str(path)})"
        ).fetchall()
    ]


def _carried(root: Path) -> list[str]:
    path = root / "carried.json"
    return json.loads(path.read_text())["carried"] if path.exists() else []


def outline(loc: str, version: str) -> None:
    """Write the replaced units' outline as the stage 3 reference admin0."""
    root = Path("02_working") / loc / version
    old = _level_files(root / "00a_old", loc)
    carried = _carried(root)
    dst = root / "03_edge_matching" / f"{loc}_admin0.parquet"
    dst.parent.mkdir(parents=True, exist_ok=True)
    if carried:
        excluded = ", ".join(_sql_str(c) for c in carried)
        query = f"""
            SELECT ST_Union_Agg(geometry) AS geometry,
                any_value(adm0_pcode) AS adm0_pcode
            FROM read_parquet({_sql_str(old[1])})
            WHERE adm1_pcode NOT IN ({excluded})
        """
    else:
        query = f"SELECT * FROM read_parquet({_sql_str(old[0])})"
    _connect().execute(f"COPY ({query}) TO {_sql_str(dst)} ({_COPY_OPTIONS})")
    log.info("%s: %s", dst, "replaced units" if carried else "admin0")


def append(stage3: Path, loc: str, version: str, code_field: str | None) -> None:
    """Add the carried units, at the stage 3 file's level, to it in place.

    code_field (e.g. adm{n}_code) gets each carried unit's adm{n}_pcode.
    """
    root = Path("02_working") / loc / version
    carried = _carried(root)
    if not carried:
        log.info("No carried units for %s.", loc)
        return
    con = _connect()
    columns = _columns(con, stage3)
    level = max(int(m[1]) for c in columns if (m := re.match(r"adm(\d+)_", c)))
    old = _level_files(root / "00a_old", loc)
    src = old[min(level, max(old))]
    old_columns = set(_columns(con, src))
    (crs,) = con.execute(
        f"SELECT ST_CRS(geometry) FROM read_parquet({_sql_str(stage3)}) LIMIT 1"
    ).fetchall()[0]
    shared = ", ".join(
        f"ST_Transform(geometry, {_sql_str(crs)}) AS geometry"
        if c == "geometry"
        else f'"{c}"'
        for c in columns
        if c in old_columns
    )
    if code_field:
        for n in range(level + 1):
            target = code_field.format(n=n)
            if target in columns and target not in old_columns:
                shared += f', "adm{n}_pcode" AS "{target}"'
    included = ", ".join(_sql_str(c) for c in carried)
    con.execute(f"""
        CREATE TABLE kept AS
        SELECT {shared} FROM read_parquet({_sql_str(src)})
        WHERE adm1_pcode IN ({included});
    """)
    (present,) = con.execute(f"""
        SELECT count(*) FROM kept k
        WHERE EXISTS (SELECT 1 FROM read_parquet({_sql_str(stage3)}) s
                      WHERE ST_Equals(s.geometry, k.geometry))
    """).fetchall()[0]
    if present:
        log.info("%s already holds %s carried units, skipped.", stage3, present)
        return
    con.execute(f"""
        CREATE TABLE out AS
        SELECT * FROM read_parquet({_sql_str(stage3)}) UNION ALL BY NAME FROM kept;
        COPY out TO {_sql_str(stage3)} ({_COPY_OPTIONS});
    """)
    (added,) = con.execute("SELECT count(*) FROM kept").fetchall()[0]
    log.info("%s: added %s carried units from %s", stage3, added, src.name)


def main() -> None:
    """Dispatch the split/outline/append subcommands."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("split", help="propose locations, --write creates their folders")
    s.add_argument("iso3")
    s.add_argument("version")
    s.add_argument("new", nargs="+", type=Path)
    s.add_argument("--write", action="store_true")
    o = sub.add_parser("outline", help="stage 3 reference from the replaced units")
    o.add_argument("loc")
    o.add_argument("version")
    a = sub.add_parser("append", help="add carried units to a stage 3 output")
    a.add_argument("stage3", type=Path)
    a.add_argument("loc")
    a.add_argument("version")
    a.add_argument("--code-field", help="stage 3 code column template, adm{n}_code")
    args = parser.parse_args()
    if args.command == "split":
        split(args.iso3.lower(), args.version, args.new, write=args.write)
    elif args.command == "outline":
        outline(args.loc.lower(), args.version)
    else:
        append(args.stage3, args.loc.lower(), args.version, args.code_field)


if __name__ == "__main__":
    main()
