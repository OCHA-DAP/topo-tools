"""Replaces generated label points with supplied ones carrying their unit's code."""

import re
from logging import getLogger
from pathlib import Path

from duckdb import DuckDBPyConnection

from topo_tools.core.io import read_and_reproject

logger = getLogger(__name__)

# Degrees within which a supplied point sits on its unit's centroid.
CENTROID_TOLERANCE = 1e-6
# Share of the inscribed circle's radius within which a point sits on its centre.
CENTRE_SHARE = 0.01
# Share of in-range rows whose level the level column must agree with.
LEVEL_AGREEMENT = 0.5
ERROR_KINDS = ("unknown-code", "ambiguous-code", "outside-unit", "duplicate")
_INTEGER_TYPES = {
    "TINYINT",
    "SMALLINT",
    "INTEGER",
    "BIGINT",
    "UTINYINT",
    "USMALLINT",
    "UINTEGER",
    "UBIGINT",
}


def _columns(conn: DuckDBPyConnection, table: str) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in conn.execute(f'DESCRIBE "{table}"').fetchall()]


def _quoted(columns: list[str]) -> str:
    return ", ".join(f'"{c}"::VARCHAR AS "{c}"' for c in columns)


def _code_columns(conn: DuckDBPyConnection, gen: str) -> list[str]:
    comment = conn.execute(
        "SELECT comment FROM duckdb_tables() WHERE table_name = ?", [gen]
    ).fetchall()
    if not comment:
        msg = f"no {gen} table: run the points step first"
        raise ValueError(msg)
    code = comment[0][0]
    if not code:
        msg = "reference points need a code column on the input to match units"
        raise ValueError(msg)
    pattern = re.compile(rf"{re.escape(code)}\d*")
    return [c for c, _ in _columns(conn, gen) if pattern.fullmatch(c)]


def _code_column_per_level(conn: DuckDBPyConnection, name: str) -> dict[int, str]:
    """Pick, per level, the supplied column matching the most rows to units."""
    counts = conn.execute(f"""--sql
        SELECT level, col, count(DISTINCT rid) AS n
        FROM "{name}_03_tmp4" GROUP BY ALL ORDER BY level, n DESC
    """).fetchall()
    best: dict[int, tuple[str, int]] = {}
    for level, col, n in counts:
        if level not in best:
            best[level] = (col, n)
        elif best[level][1] == n:
            msg = (
                f"reference points: columns {best[level][0]!r} and {col!r} match "
                f"the same number of level-{level} units"
            )
            raise ValueError(msg)
    return {level: col for level, (col, _) in best.items()}


def _level_column(
    conn: DuckDBPyConnection, name: str, candidates: list[str], levels: list[int]
) -> str:
    """Pick the integer column whose value is the level its row's code matches."""
    ref, levels_sql = f"{name}_03_tmp1", ", ".join(map(str, levels))
    agreeing = []
    for col in candidates:
        hit, total = conn.execute(f"""--sql
            SELECT count(DISTINCT h.rid), count(DISTINCT r.fid)
            FROM "{ref}" r
            LEFT JOIN (
                SELECT m.rid, m.level FROM "{name}_03_tmp4" m
                JOIN "{name}_03_tmp5" USING (level, col)
            ) h ON h.rid = r.fid AND h.level = r."{col}"
            WHERE r."{col}" IN ({levels_sql})
        """).fetchall()[0]
        if total and hit >= LEVEL_AGREEMENT * total:
            agreeing.append(col)
    if len(agreeing) != 1:
        found = agreeing or "none"
        msg = f"reference points need one level column matching their codes: {found}"
        raise ValueError(msg)
    return agreeing[0]


def main(
    conn: DuckDBPyConnection, name: str, reference: Path | str, depth_column: str
) -> int:
    """Build `{name}_03` and `{name}_03_issues`, returning the error row count."""
    gen, units = f"{name}_02", f"{name}_02_units"
    code_cols = _code_columns(conn, gen)
    gen_cols = [c for c, _ in _columns(conn, gen)]
    if "placement" in gen_cols:
        msg = "the points already have a 'placement' column"
        raise ValueError(msg)
    code = code_cols[0]
    levels = [
        r[0]
        for r in conn.execute(
            f'SELECT DISTINCT "{depth_column}" FROM "{gen}" ORDER BY 1'
        ).fetchall()
    ]

    ref, lk, vals, m, cc, chk = (f"{name}_03_tmp{n}" for n in range(1, 7))
    read_and_reproject(conn, ref, reference)
    conn.execute(f'ALTER TABLE "{ref}_01" RENAME TO "{ref}"')
    ref_cols = _columns(conn, ref)
    text = [c for c, t in ref_cols if t == "VARCHAR"]
    ints = [c for c, t in ref_cols if t in _INTEGER_TYPES and c != "fid"]
    if not text:
        msg = "reference points have no text column to match codes on"
        raise ValueError(msg)

    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{lk}" AS
        SELECT DISTINCT "{depth_column}" AS level, fid AS gfid, val FROM (
            UNPIVOT (SELECT "{depth_column}", fid, {_quoted(code_cols)} FROM "{gen}")
            ON {", ".join(f'"{c}"' for c in code_cols)} INTO NAME col VALUE val
        )
    """)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{vals}" AS
        SELECT fid AS rid, col, val FROM (
            UNPIVOT (SELECT fid, {_quoted(text)} FROM "{ref}")
            ON {", ".join(f'"{c}"' for c in text)} INTO NAME col VALUE val
        )
    """)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{m}" AS
        SELECT v.rid, v.col, l.level, l.gfid FROM "{vals}" v JOIN "{lk}" l USING (val)
    """)
    per_level = _code_column_per_level(conn, name)
    if not per_level:
        msg = f"reference points share no code with the input's {code_cols}"
        raise ValueError(msg)
    conn.execute(f'CREATE OR REPLACE TABLE "{cc}" (level INTEGER, col VARCHAR)')
    conn.executemany(f'INSERT INTO "{cc}" VALUES (?, ?)', list(per_level.items()))
    level_col = _level_column(conn, name, ints, levels)

    levels_sql = ", ".join(map(str, levels))
    skipped = conn.execute(f"""--sql
        SELECT count(*) FROM "{ref}"
        WHERE "{level_col}" IS NULL OR "{level_col}" NOT IN ({levels_sql})
    """).fetchall()[0][0]
    if skipped:
        logger.info("%d reference point(s) at levels this run doesn't package", skipped)

    tol, share = CENTROID_TOLERANCE, CENTRE_SHARE
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{chk}" AS
        WITH hits AS (
            SELECT m.rid, m.level, list_distinct(list(m.gfid)) AS gfids
            FROM "{m}" m JOIN "{cc}" USING (level, col) GROUP BY ALL
        ), assigned AS (
            SELECT r.fid AS rid, r."{level_col}"::INTEGER AS level,
                   v.val AS source_code, h.gfids,
                   CASE WHEN len(h.gfids) = 1 THEN h.gfids[1] END AS gfid, r.geom
            FROM "{ref}" r
            LEFT JOIN "{cc}" c ON c.level = r."{level_col}"
            LEFT JOIN "{vals}" v ON v.rid = r.fid AND v.col = c.col
            LEFT JOIN hits h ON h.rid = r.fid AND h.level = r."{level_col}"
            WHERE r."{level_col}" IN ({levels_sql})
        )
        SELECT a.rid, a.level, a.source_code, a.gfid, a.geom,
               CASE
                   WHEN a.gfids IS NULL THEN 'unknown-code'
                   WHEN len(a.gfids) > 1 THEN 'ambiguous-code'
                   WHEN NOT ST_Covers(u.geom, a.geom) THEN 'outside-unit'
                   WHEN ST_Distance(a.geom, ST_Centroid(u.geom)) < {tol}
                     OR ST_Distance(a.geom, g.geom) < {share} * u.radius
                   THEN 'auto-placed'
               END AS kind
        FROM assigned a
        LEFT JOIN "{units}" u ON u.level = a.level AND u.fid = a.gfid
        LEFT JOIN "{gen}" g ON g."{depth_column}" = a.level AND g.fid = a.gfid
    """)
    conn.execute(f"""--sql
        UPDATE "{chk}" SET kind = 'duplicate'
        WHERE (kind IS NULL OR kind = 'auto-placed') AND (level, gfid) IN (
            SELECT (level, gfid) FROM "{chk}" WHERE gfid IS NOT NULL
            GROUP BY ALL HAVING count(*) > 1
        )
    """)

    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_03" AS
        SELECT g.* EXCLUDE (geom),
               CASE WHEN s.rid IS NULL THEN 'generated' ELSE 'supplied' END
                   AS placement,
               coalesce(s.geom, g.geom) AS geom
        FROM "{gen}" g
        LEFT JOIN (SELECT * FROM "{chk}" WHERE kind IS NULL) s
            ON s.level = g."{depth_column}" AND s.gfid = g.fid
    """)
    errors_sql = ", ".join(f"'{k}'" for k in ERROR_KINDS)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_03_issues" AS
        SELECT c.geom, c.kind,
               CASE WHEN c.kind IN ({errors_sql}) THEN 'error' ELSE 'warn' END
                   AS severity,
               c.level, c.source_code, g."{code}"
        FROM "{chk}" c
        LEFT JOIN "{gen}" g ON g."{depth_column}" = c.level AND g.fid = c.gfid
        WHERE c.kind IS NOT NULL
        ORDER BY severity, c.level, c.kind, c.source_code
    """)
    for n in range(1, 7):
        conn.execute(f'DROP TABLE IF EXISTS "{name}_03_tmp{n}"')
    conn.execute(f'DROP TABLE IF EXISTS "{units}"')
    counts = conn.execute(f"""--sql
        SELECT placement, count(*) FROM "{name}_03" GROUP BY 1 ORDER BY 1
    """).fetchall()
    logger.info("placement: %s", dict(counts))
    return conn.execute(f"""--sql
        SELECT count(*) FROM "{name}_03_issues" WHERE severity = 'error'
    """).fetchall()[0][0]
