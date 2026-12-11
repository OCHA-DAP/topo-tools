# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "duckdb",
# ]
# ///
"""Split a previous release and a new source into one folder per adm0 code.

Run from the workspace root:

    uv run <skill-dir>/scripts/locations.py split <iso3> <version> <new>... \
        [--replace ADM1,...] [--admin1-field COLUMN] [--write]
    uv run <skill-dir>/scripts/locations.py outline <loc> <version>
    uv run <skill-dir>/scripts/locations.py append <file> <loc> <version>

split reads 02_working/_split/{iso3}/ (00a_old/ from fetch_reference.py, 00b_new/
the converted source, metadata.json). The source replaces all of {iso3}. Another
adm0 code is updated only in the admin1 units listed in --replace, the rest kept;
without --write, split lists every other code the source subdivides. --write gives
each updated code 02_working/{code}/{code_version}/ with its 00a_old/ rows, its
source units in 00b_new/, kept.json and metadata.json. A source unit goes whole to
the code holding most of it, unless a line cuts off 10% of its --admin1-field
state: then it goes to every code holding at least 1% of it. outline writes
03_edge_matching/{loc}_admin0.parquet from the replaced units. append writes the
stage 3 output plus the kept units, at full depth, to {file stem}_snapshot.parquet.
"""

import argparse
import json
import logging
import re
import shutil
import sys
from pathlib import Path

import duckdb

logging.basicConfig(format="%(message)s", level=logging.INFO)
log = logging.getLogger(__name__)

_COPY_OPTIONS = (
    "FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL 15, GEOPARQUET_VERSION 'V2'"
)
_MIN_SHARE = 0.2
_SPLIT_STATE_SHARE = 0.1
_MIN_PIECE = 0.01
_MIN_SUBDIVISIONS = 2
_LEVEL_FILE = re.compile(r"_admin(\d+)\.parquet$")
_STAGE_DIR = re.compile(r"0[1-6]_")
_WORKING = Path("02_working")


def _connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute("INSTALL spatial; LOAD spatial; SET geometry_always_xy = true;")
    return con


def _sql_str(value: str | Path) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _sql_list(values: list[str]) -> str:
    return ", ".join(_sql_str(v) for v in values) or "NULL"


def _level_files(old_dir: Path, code: str) -> dict[int, Path]:
    files = {}
    for path in old_dir.glob(f"{code}_admin*.parquet"):
        if m := _LEVEL_FILE.search(path.name):
            files[int(m[1])] = path
    return files


def _columns(con: duckdb.DuckDBPyConnection, path: Path) -> list[str]:
    return [
        r[0]
        for r in con.execute(
            f"DESCRIBE SELECT * FROM read_parquet({_sql_str(path)})"
        ).fetchall()
    ]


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


def _load(
    con: duckdb.DuckDBPyConnection,
    admin1: Path,
    new: list[Path],
    admin1_field: str | None,
) -> None:
    """Tables a1 (admin1 units), n_k (each source file) and ov_k (overlap shares)."""
    con.execute(f"""
        CREATE TABLE a1 AS SELECT *, {_bbox("d")} FROM (
            SELECT adm0_pcode, adm1_pcode, adm1_name, {_wgs84()} AS geom,
                ST_Area_Spheroid({_wgs84()}) AS area
            FROM read_parquet({_sql_str(admin1)})) d
    """)
    for k, path in enumerate(new):
        # A file without the admin1 column counts each unit as its own state.
        grp = (
            f'CAST("{admin1_field}" AS VARCHAR)'
            if admin1_field in _columns(con, path)
            else "CAST(row_number() OVER () AS VARCHAR)"
        )
        con.execute(f"""
            CREATE TABLE n_{k} AS SELECT *, {_bbox("d")} FROM (
                SELECT row_number() OVER () AS rid, {grp} AS grp,
                    {_wgs84()} AS geom, ST_Area_Spheroid({_wgs84()}) AS area
                FROM read_parquet({_sql_str(path)})) d;
            CREATE TABLE ov_{k} AS
            SELECT n.rid, a.adm0_pcode, a.adm1_pcode,
                ST_Area_Spheroid(ST_Intersection(n.geom, a.geom)) / n.area AS share
            FROM n_{k} n JOIN a1 a ON {_overlaps("n", "a")}
            WHERE ST_Intersects(n.geom, a.geom);
        """)


def _subdivided(con: duckdb.DuckDBPyConnection, iso3: str, finest: int) -> set[str]:
    """Other adm0 codes holding most of the area of two or more source units."""
    rows = con.execute(f"""
        SELECT adm0_pcode, count(*) FILTER (WHERE share > 0.5) FROM (
            SELECT rid, adm0_pcode, sum(share) AS share FROM ov_{finest}
            GROUP BY rid, adm0_pcode)
        WHERE lower(adm0_pcode) <> {_sql_str(iso3)}
        GROUP BY adm0_pcode ORDER BY adm0_pcode
    """).fetchall()
    for code, units in rows:
        if units < _MIN_SUBDIVISIONS:
            log.info("%s: not subdivided by the source, dropped", code)
    return {code for code, units in rows if units >= _MIN_SUBDIVISIONS}


def _report(con: duckdb.DuckDBPyConnection, codes: set[str], finest: int) -> None:
    """Each subdivided code's admin1 units with the share the source covers."""
    for adm0, adm1, name, cover in con.execute(f"""
        SELECT a.adm0_pcode, a.adm1_pcode, a.adm1_name,
            coalesce(sum(o.share * n.area), 0) / a.area
        FROM a1 a LEFT JOIN ov_{finest} o USING (adm1_pcode)
            LEFT JOIN n_{finest} n USING (rid)
        WHERE a.adm0_pcode IN ({_sql_list(sorted(codes))})
        GROUP BY a.adm0_pcode, a.adm1_pcode, a.adm1_name, a.area ORDER BY 1, 2
    """).fetchall():
        log.info("  %s %s %s (%.0f%% covered)", adm0, adm1, name, cover * 100)


def _folders(
    con: duckdb.DuckDBPyConnection, iso3: str, replace: list[str]
) -> dict[str, list[str]]:
    """adm0 code to the admin1 codes the source replaces in it."""
    units = dict(con.execute("SELECT adm1_pcode, adm0_pcode FROM a1").fetchall())
    folders: dict[str, list[str]] = {}
    for adm1, adm0 in units.items():
        if adm0.lower() == iso3:
            folders.setdefault(adm0, []).append(adm1)
    for adm1 in dict.fromkeys(replace):
        if adm1 not in units:
            sys.exit(
                f"--replace {adm1}: not an admin1 code of the previous release "
                "(finer levels aren't supported yet)"
            )
        if units[adm1].lower() == iso3:
            sys.exit(f"--replace {adm1}: {iso3.upper()} is always replaced in full")
        folders.setdefault(units[adm1], []).append(adm1)
    return folders


def _assign(
    con: duckdb.DuckDBPyConnection, folders: dict[str, list[str]], new: list[Path]
) -> None:
    """Table to_k: each source unit in the run and the folders it goes to.

    A unit is in the run when _MIN_SHARE of it lies in replaced units.
    """
    pairs = [(code, adm1) for code, units in folders.items() for adm1 in units]
    con.execute("CREATE TABLE replaced (code VARCHAR, adm1_pcode VARCHAR)")
    con.executemany("INSERT INTO replaced VALUES (?, ?)", pairs)
    for k, path in enumerate(new):
        # A state with _SPLIT_STATE_SHARE beyond its largest side has its units
        # split at the line; every other unit goes whole to its largest side.
        con.execute(f"""
            CREATE TABLE to_{k} AS
            WITH sh AS (
                SELECT rid, code, sum(share) AS s FROM ov_{k}
                JOIN replaced USING (adm1_pcode) GROUP BY rid, code),
            run AS (
                SELECT *, arg_max(code, s) OVER (PARTITION BY rid) AS top
                FROM sh JOIN n_{k} USING (rid)
                WHERE rid IN (SELECT rid FROM sh GROUP BY rid
                              HAVING sum(s) >= {_MIN_SHARE})),
            states AS (
                SELECT grp FROM (
                    SELECT grp, code, sum(s * area) AS a FROM run GROUP BY grp, code)
                GROUP BY grp HAVING 1 - max(a) / sum(a) >= {_SPLIT_STATE_SHARE})
            SELECT rid, code FROM run
            WHERE code = top OR (s >= {_MIN_PIECE} AND grp IN (FROM states))
        """)
        for (grp,) in con.execute(f"""
            SELECT DISTINCT grp FROM n_{k} WHERE rid IN (
                SELECT rid FROM to_{k} GROUP BY rid HAVING count(*) > 1)
            ORDER BY 1
        """).fetchall():
            log.info("%s: %s units split at the line", path.name, grp)
        left = con.execute(f"""
            SELECT coalesce(o.adm1_pcode, 'nothing'), count(*) FROM n_{k} n
            LEFT JOIN (SELECT rid, arg_max(adm1_pcode, share) AS adm1_pcode
                       FROM ov_{k} GROUP BY rid) o USING (rid)
            WHERE rid NOT IN (SELECT rid FROM to_{k})
            GROUP BY 1 ORDER BY 1
        """).fetchall()
        for adm1, count in left:
            log.warning(
                "%s: %s source units in no folder, mostly over %s", path, count, adm1
            )


def _version(con: duckdb.DuckDBPyConnection, old1: Path, code: str) -> str:
    """Next version after the code's own `version` values in admin1."""
    (version,) = con.execute(f"""
        SELECT max(version) FROM read_parquet({_sql_str(old1)})
        WHERE adm0_pcode = {_sql_str(code)}
    """).fetchall()[0]
    if version is None:
        sys.exit(f"admin1 has no version for {code}")
    return f"v{int(version) + 1:02d}"


def _target(code: str, version: str) -> Path:
    root = _WORKING / code.lower() / version
    if root.exists() and any(_STAGE_DIR.match(p.name) for p in root.iterdir()):
        sys.exit(f"{root} already holds stage folders; remove them to split again")
    for sub in ("00a_old", "00b_new"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


def _adm0_names(con: duckdb.DuckDBPyConnection, old0: Path, code: str) -> dict:
    """Map the previous admin0's lang/adm0_name, lang1/adm0_name1... pairs."""
    columns = set(_columns(con, old0))
    pairs = [
        (f"lang{s}", f"adm0_name{s}")
        for s in ("", "1", "2", "3")
        if {f"lang{s}", f"adm0_name{s}"} <= columns
    ]
    if not pairs:
        return {}
    row = con.execute(f"""
        SELECT {", ".join(f'"{lang}", "{name}"' for lang, name in pairs)}
        FROM read_parquet({_sql_str(old0)}) WHERE adm0_pcode = {_sql_str(code)}
    """).fetchall()[0]
    return {row[i]: row[i + 1] for i in range(0, len(row), 2) if row[i] and row[i + 1]}


def _write_folder(  # noqa: PLR0913
    con: duckdb.DuckDBPyConnection,
    code: str,
    replaced: list[str],
    *,
    iso3: str,
    version: str,
    levels: dict[int, Path],
    new: list[Path],
) -> None:
    """Write one code's 00a_old/, 00b_new/, kept.json and metadata.json."""
    loc = code.lower()
    own = loc == iso3
    root = _target(code, version if own else _version(con, levels[1], code))
    for n, path in levels.items():
        dst = root / "00a_old" / f"{loc}_admin{n}.parquet"
        con.execute(f"""
            COPY (FROM read_parquet({_sql_str(path)})
                  WHERE adm0_pcode = {_sql_str(code)})
            TO {_sql_str(dst)} ({_COPY_OPTIONS})
        """)
    for k, path in enumerate(new):
        dst = root / "00b_new" / path.name
        con.execute(f"""
            COPY (SELECT * EXCLUDE (rid) FROM (
                    SELECT row_number() OVER () AS rid, *
                    FROM read_parquet({_sql_str(path)}))
                  WHERE rid IN (SELECT rid FROM to_{k} WHERE code = {_sql_str(code)})
                  ORDER BY rid)
            TO {_sql_str(dst)} ({_COPY_OPTIONS})
        """)
        (count,) = con.execute(f"SELECT count(*) FROM {_sql_str(dst)}").fetchall()[0]
        log.info("%s: %s source units", dst, count)
    (kept,) = con.execute(f"""
        SELECT list(adm1_pcode ORDER BY adm1_pcode) FROM a1
        WHERE adm0_pcode = {_sql_str(code)}
            AND adm1_pcode NOT IN ({_sql_list(replaced)})
    """).fetchall()[0]
    (root / "kept.json").write_text(json.dumps({"kept": kept or []}) + "\n")
    metadata = levels[1].parent.parent / "metadata.json"
    if own and metadata.exists():
        shutil.copyfile(metadata, root / "metadata.json")
    elif not own:
        names = _adm0_names(con, levels[0], code) if 0 in levels else {}
        (root / "metadata.json").write_text(
            json.dumps({"adm0_names": names}, ensure_ascii=False, indent=2) + "\n"
        )
    log.info("%s: %s, kept %s", root, code, kept or "none")


def _copy_whole(stage: Path, iso3: str, version: str, new: list[Path]) -> None:
    """Without an HDX-shaped previous release, the whole source is {iso3}."""
    root = _target(iso3, version)
    for sub in ("00a_old", "00b_new"):
        for path in (stage / sub).glob("*"):
            shutil.copy2(path, root / sub / path.name)
    if (stage / "metadata.json").exists():
        shutil.copyfile(stage / "metadata.json", root / "metadata.json")
    (root / "kept.json").write_text(json.dumps({"kept": []}) + "\n")
    log.info("%s: all %s source files, nothing kept", root, len(new))


def split(  # noqa: PLR0913
    iso3: str,
    version: str,
    new: list[Path],
    *,
    replace: list[str],
    admin1_field: str | None,
    write: bool,
) -> None:
    """List what the source updates, and with write=True create the folders."""
    stage = _WORKING / "_split" / iso3
    levels = _level_files(stage / "00a_old", iso3)
    con = _connect()
    if 1 not in levels or not {"adm0_pcode", "adm1_pcode"} <= set(
        _columns(con, levels[1])
    ):
        log.info("No HDX-shaped previous release in %s/00a_old/.", stage)
        if write:
            _copy_whole(stage, iso3, version, new)
        return
    _load(con, levels[1], new, admin1_field)
    counts = [
        con.execute(f"SELECT count(*) FROM n_{k}").fetchall()[0][0]
        for k in range(len(new))
    ]
    finest = counts.index(max(counts))
    subdivided = _subdivided(con, iso3, finest)
    if subdivided:
        log.info("Subdivided by the source; list units to update with --replace:")
        _report(con, subdivided, finest)
    folders = _folders(con, iso3, replace)
    _assign(con, folders, new)
    if write:
        for code, replaced in folders.items():
            _write_folder(
                con, code, replaced, iso3=iso3, version=version, levels=levels, new=new
            )


def _kept(root: Path) -> list[str]:
    path = root / "kept.json"
    return json.loads(path.read_text())["kept"] if path.exists() else []


def outline(loc: str, version: str) -> None:
    """Write the replaced units' outline as the stage 3 reference admin0."""
    root = _WORKING / loc / version
    old = _level_files(root / "00a_old", loc)
    kept = _kept(root)
    dst = root / "03_edge_matching" / f"{loc}_admin0.parquet"
    dst.parent.mkdir(parents=True, exist_ok=True)
    if kept:
        query = f"""
            SELECT ST_Union_Agg(geometry) AS geometry,
                any_value(adm0_pcode) AS adm0_pcode
            FROM read_parquet({_sql_str(old[1])})
            WHERE adm1_pcode NOT IN ({_sql_list(kept)})
        """
    else:
        query = f"SELECT * FROM read_parquet({_sql_str(old[0])})"
    _connect().execute(f"COPY ({query}) TO {_sql_str(dst)} ({_COPY_OPTIONS})")
    log.info("%s: %s", dst, "replaced units" if kept else "admin0")


def _kept_columns(
    columns: list[str], old_columns: set[str], deepest: int, code_field: str | None
) -> list[str]:
    """SELECT items naming the kept units' columns as the stage 3 file does."""
    level = max(int(m[1]) for c in columns if (m := re.match(r"adm(\d+)_", c)))
    suffixes = {m[1] for c in columns if (m := re.fullmatch(rf"adm{level}_(.+)", c))}
    wanted = [c for c in columns if c in old_columns and c != "geometry"]
    wanted += [
        f"adm{n}_{s}"
        for n in range(level + 1, deepest + 1)
        for s in sorted(suffixes)
        if f"adm{n}_{s}" in old_columns
    ]
    items = [f'"{c}"' for c in wanted]
    if code_field:
        for n in range(max(level, deepest) + 1):
            target = code_field.format(n=n)
            if target not in old_columns and f"adm{n}_pcode" in old_columns:
                items.append(f'"adm{n}_pcode" AS "{target}"')
    return items


def _merge_detached(con: duckdb.DuckDBPyConnection) -> None:
    """Merge kept parts detached from their admin1 into the longest-border kept unit."""
    con.execute("""
        CREATE TABLE parts AS
        SELECT _adm1, geom, row_number() OVER (
            PARTITION BY _adm1 ORDER BY ST_Area(geom) DESC) = 1 AS main
        FROM (SELECT _adm1, UNNEST(ST_Dump(ST_Union_Agg(geometry))).geom AS geom
              FROM kept GROUP BY _adm1);
        CREATE TABLE moves AS
        SELECT p.geom, arg_max(k._rid, ST_Length(ST_Intersection(
                ST_Boundary(p.geom), ST_Buffer(k.geometry, 1e-7)))) AS target
        FROM parts p JOIN kept k ON ST_Intersects(ST_Buffer(p.geom, 1e-7), k.geometry)
        WHERE NOT p.main AND k._adm1 <> p._adm1
        GROUP BY p.geom;
        UPDATE kept SET geometry = ST_Difference(geometry, (
            SELECT ST_Union_Agg(geom) FROM moves))
        WHERE ST_Intersects(geometry, (SELECT ST_Union_Agg(geom) FROM moves));
        DELETE FROM kept WHERE ST_IsEmpty(geometry);
        UPDATE kept SET geometry = ST_Union(geometry, m.geom)
        FROM (SELECT target, ST_Union_Agg(geom) AS geom FROM moves GROUP BY target) m
        WHERE kept._rid = m.target;
    """)
    (moved,) = con.execute("SELECT count(*) FROM moves").fetchall()[0]
    if moved:
        log.info("merged %s detached kept parts into a neighbouring kept unit", moved)


def append(stage3: Path, loc: str, version: str, code_field: str | None) -> None:
    """Write the stage 3 file plus any kept units, with the previous depth's columns.

    code_field (e.g. adm{n}_code) gets each kept unit's adm{n}_pcode.
    """
    root = _WORKING / loc / version
    kept = _kept(root)
    con = _connect()
    old = _level_files(root / "00a_old", loc)
    src = old[max(old)]
    (crs,) = con.execute(
        f"SELECT ST_CRS(geometry) FROM read_parquet({_sql_str(stage3)}) LIMIT 1"
    ).fetchall()[0]
    items = _kept_columns(
        _columns(con, stage3), set(_columns(con, src)), max(old), code_field
    )
    dst = stage3.with_name(f"{stage3.stem}_snapshot.parquet")
    con.execute(f"""
        CREATE TABLE kept AS
        SELECT row_number() OVER () AS _rid, adm1_pcode AS _adm1,
            ST_Transform(geometry, {_sql_str(crs)}) AS geometry, {", ".join(items)}
        FROM read_parquet({_sql_str(src)}) WHERE adm1_pcode IN ({_sql_list(kept)});
    """)
    _merge_detached(con)
    con.execute(f"""
        COPY (SELECT * FROM read_parquet({_sql_str(stage3)})
              UNION ALL BY NAME SELECT * EXCLUDE (_rid, _adm1) FROM kept)
        TO {_sql_str(dst)} ({_COPY_OPTIONS});
    """)
    (added,) = con.execute("SELECT count(*) FROM kept").fetchall()[0]
    log.info("%s: %s plus %s kept units from %s", dst, stage3.name, added, src.name)


def main() -> None:
    """Dispatch the split/outline/append subcommands."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("split", help="list what the source updates, --write folders")
    s.add_argument("iso3")
    s.add_argument("version")
    s.add_argument("new", nargs="+", type=Path)
    s.add_argument("--replace", default="", help="admin1 codes of other adm0 codes")
    s.add_argument("--admin1-field", help="source column naming each unit's admin1")
    s.add_argument("--write", action="store_true")
    o = sub.add_parser("outline", help="stage 3 reference from the replaced units")
    o.add_argument("loc")
    o.add_argument("version")
    a = sub.add_parser("append", help="stage 3 output plus the kept units")
    a.add_argument("stage3", type=Path)
    a.add_argument("loc")
    a.add_argument("version")
    a.add_argument("--code-field", help="stage 3 code column template, adm{n}_code")
    args = parser.parse_args()
    if args.command == "split":
        replace = [c.strip() for c in args.replace.split(",") if c.strip()]
        split(
            args.iso3.lower(),
            args.version,
            args.new,
            replace=replace,
            admin1_field=args.admin1_field,
            write=args.write,
        )
    elif args.command == "outline":
        outline(args.loc.lower(), args.version)
    else:
        append(args.stage3, args.loc.lower(), args.version, args.code_field)


if __name__ == "__main__":
    main()
