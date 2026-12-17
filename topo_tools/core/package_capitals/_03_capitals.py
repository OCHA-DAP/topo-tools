"""Re-keys supplied capitals to the new codes of the units they represent."""

import re
from logging import getLogger
from pathlib import Path

from duckdb import DuckDBPyConnection

from topo_tools.core.package_points._03_reference import (
    CENTROID_TOLERANCE,
    Link,
    drop,
    link,
)

logger = getLogger(__name__)

CODE_COLUMN = "loc_pcode"
# A city's own name rarely equals its unit's for this share of capitals.
NAME_AGREEMENT = 0.9
ERROR_KINDS = (
    "unknown-code",
    "ambiguous-code",
    "outside-unit",
    "duplicate",
    "level-not-packaged",
)


def _columns(conn: DuckDBPyConnection, table: str) -> list[str]:
    return [r[0] for r in conn.execute(f'DESCRIBE "{table}"').fetchall()]


def _rewrite_codes(  # noqa: PLR0913, PLR0917
    conn: DuckDBPyConnection,
    out: str,
    gen: str,
    units: str,
    ln: Link,
    depth_column: str,
) -> None:
    """Replace each matched old code in the per-level code columns with its new one."""
    for level, col in conn.execute(f'SELECT * FROM "{ln.per_level}"').fetchall():
        # A code on several units goes to the one covering the capital.
        conn.execute(f"""--sql
            UPDATE "{out}" SET "{col}" = m.new
            FROM (
                WITH c AS (
                    SELECT r.fid, l.gfid, ST_Covers(u.geom, r.geom) AS covers,
                           count(*) OVER (PARTITION BY r.fid) AS n
                    FROM "{out}" r
                    JOIN (
                        SELECT DISTINCT val, gfid FROM "{ln.lookup}"
                        WHERE level = {level}
                    ) l ON l.val = r."{col}"::VARCHAR
                    JOIN "{units}" u ON u.level = {level} AND u.fid = l.gfid
                )
                SELECT c.fid, min(g."{ln.code}") AS new
                FROM c
                JOIN "{gen}" g ON g."{depth_column}" = {level} AND g.fid = c.gfid
                WHERE c.n = 1 OR c.covers
                GROUP BY c.fid HAVING count(DISTINCT c.gfid) = 1
            ) m
            WHERE "{out}".fid = m.fid
        """)
        kept = conn.execute(f"""--sql
            SELECT count(*) FROM "{out}"
            WHERE "{col}" IS NOT NULL AND "{col}" NOT IN (
                SELECT "{ln.code}" FROM "{gen}"
                WHERE "{depth_column}" = {level} AND "{ln.code}" IS NOT NULL
            )
        """).fetchall()[0][0]
        if kept:
            logger.warning(
                "%d %s value(s) match no single unit, kept as supplied", kept, col
            )


def _parent_columns(conn: DuckDBPyConnection, ln: Link) -> dict[int, str]:
    """Find an unmatched coarsest level's column: its value starts each child code."""
    per = dict(conn.execute(f'SELECT * FROM "{ln.per_level}"').fetchall())
    level = min(ln.levels)
    child = per.get(level + 1)
    if level in per or child is None:
        return {}
    text = [
        c
        for c, t, *_ in conn.execute(f'DESCRIBE "{ln.ref}"').fetchall()
        if t == "VARCHAR" and c not in per.values()
    ]
    nested = [
        c
        for c in text
        if conn.execute(f"""--sql
            SELECT count(*) > 0 AND bool_and(coalesce(
                nullif(trim("{c}"), '') IS NOT NULL
                AND length("{c}") < length("{child}")
                AND starts_with("{child}", "{c}"), false))
            FROM "{ln.ref}" WHERE nullif(trim("{child}"), '') IS NOT NULL
        """).fetchall()[0][0]
    ]
    if len(nested) == 1:
        return {level: nested[0]}
    logger.warning(
        "no single level-%d code column nests the level-%d codes (%s), "
        "kept as supplied",
        level,
        level + 1,
        nested,
    )
    return {}


def _rewrite_parent_codes(  # noqa: PLR0913, PLR0917
    conn: DuckDBPyConnection,
    out: str,
    gen: str,
    units: str,
    ln: Link,
    depth_column: str,
    parents: dict[int, str],
) -> None:
    """Replace each nested parent code with the unit containing its children."""
    per = dict(conn.execute(f'SELECT * FROM "{ln.per_level}"').fetchall())
    for level, col in parents.items():
        child = per[level + 1]
        conn.execute(f"""--sql
            UPDATE "{out}" SET "{col}" = m.new
            FROM (
                SELECT r."{col}" AS val, min(p."{ln.code}") AS new
                FROM "{ln.ref}" r
                JOIN "{ln.lookup}" l ON l.level = {level + 1} AND l.val = r."{child}"
                JOIN "{gen}" g ON g."{depth_column}" = l.level AND g.fid = l.gfid
                JOIN "{units}" u ON u.level = {level} AND ST_Covers(u.geom, g.geom)
                JOIN "{gen}" p ON p."{depth_column}" = u.level AND p.fid = u.fid
                GROUP BY 1 HAVING count(DISTINCT u.fid) = 1
            ) m
            WHERE "{out}"."{col}" = m.val
        """)
        kept = conn.execute(f"""--sql
            SELECT count(*) FROM "{out}"
            WHERE "{col}" IS NOT NULL AND "{col}" NOT IN (
                SELECT "{ln.code}" FROM "{gen}"
                WHERE "{depth_column}" = {level} AND "{ln.code}" IS NOT NULL
            )
        """).fetchall()[0][0]
        if kept:
            logger.warning(
                "%d %s value(s) match no single unit, kept as supplied", kept, col
            )


def _set_location_code(
    conn: DuckDBPyConnection, out: str, gen: str, ln: Link, depth_column: str
) -> bool:
    """Write each represented unit's new code to `loc_pcode`, keeping a supplied one."""
    columns = _columns(conn, out)
    renamed = False
    if CODE_COLUMN in columns:
        supplied = conn.execute(f"""--sql
            SELECT count(*) FROM "{out}"
            WHERE coalesce(trim("{CODE_COLUMN}"::VARCHAR), '') != ''
        """).fetchall()[0][0]
        if supplied:
            sibling = f"{CODE_COLUMN}1"
            if sibling in columns:
                msg = f"capitals already have both {CODE_COLUMN} and {sibling}"
                raise ValueError(msg)
            conn.execute(f'ALTER TABLE "{out}" RENAME "{CODE_COLUMN}" TO "{sibling}"')
            conn.execute(f'ALTER TABLE "{out}" ADD COLUMN "{CODE_COLUMN}" VARCHAR')
            renamed = True
        else:
            conn.execute(f'ALTER TABLE "{out}" ALTER "{CODE_COLUMN}" TYPE VARCHAR')
    else:
        conn.execute(f'ALTER TABLE "{out}" ADD COLUMN "{CODE_COLUMN}" VARCHAR')
    conn.execute(f"""--sql
        UPDATE "{out}" SET "{CODE_COLUMN}" = g."{ln.code}"
        FROM "{ln.assigned}" a
        JOIN "{gen}" g ON g."{depth_column}" = a.level AND g.fid = a.gfid
        WHERE "{out}".fid = a.rid
    """)
    return renamed


def _name_mismatches(  # noqa: PLR0913, PLR0917
    conn: DuckDBPyConnection,
    out: str,
    gen: str,
    ln: Link,
    depth_column: str,
    parents: dict[int, str],
    table: str,
) -> None:
    """Write each capital whose admin name differs from its unit's to `table`."""
    codes = dict(conn.execute(f'SELECT * FROM "{ln.per_level}"').fetchall())
    codes.update(parents)
    family = re.compile(rf"{re.escape(ln.code)}\d*")
    own = [
        c
        for c, t, *_ in conn.execute(f'DESCRIBE "{out}"').fetchall()
        if t == "VARCHAR"
        and c not in codes.values()
        and c not in {CODE_COLUMN, f"{CODE_COLUMN}1"}
    ]
    unit = [
        c
        for c, t, *_ in conn.execute(f'DESCRIBE "{gen}"').fetchall()
        if t == "VARCHAR" and not family.fullmatch(c) and c != depth_column
    ]
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{table}" (
            rid BIGINT, level INTEGER, code VARCHAR,
            supplied_name VARCHAR, unit_name VARCHAR
        )
    """)
    taken: set[str] = set()
    for level, col in sorted(codes.items()):
        joined = f"""--sql
            FROM "{out}" o
            JOIN "{gen}" g ON g."{depth_column}" = {level}
             AND g."{ln.code}" = o."{col}"::VARCHAR
        """
        pairs = [(a, b) for a in own if a not in taken for b in unit]
        if not pairs:
            continue
        counts = conn.execute(
            "SELECT count(*), "
            + ", ".join(
                f'count(*) FILTER (WHERE trim(o."{a}") = trim(g."{b}") '
                f"AND trim(o.\"{a}\") != '')"
                for a, b in pairs
            )
            + joined
        ).fetchall()[0]
        total, used = counts[0], set()
        for n, (a, b) in sorted(zip(counts[1:], pairs, strict=True), reverse=True):
            if not n or n < NAME_AGREEMENT * total or a in taken or b in used:
                continue
            taken.add(a)
            used.add(b)
            conn.execute(f"""--sql
                INSERT INTO "{table}"
                SELECT o.fid, {level}, g."{ln.code}", o."{a}", g."{b}"
                {joined}
                WHERE trim(o."{a}") != '' AND trim(g."{b}") != ''
                  AND trim(o."{a}") != trim(g."{b}")
            """)


def main(
    conn: DuckDBPyConnection, name: str, capitals: Path | str, depth_column: str
) -> int:
    """Build `{name}_03` and `{name}_03_issues`, returning the error row count."""
    gen, units = f"{name}_02", f"{name}_02_units"
    chk, out = f"{name}_03_tmp7", f"{name}_03_tmp8"
    ln = link(conn, name, capitals, depth_column)

    supplied = [c for c in _columns(conn, ln.ref) if c not in {"fid", "geom"}]
    keys = ", ".join([*(f'"{c}"' for c in supplied), "ST_AsWKB(geom)"])
    tol = CENTROID_TOLERANCE
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{chk}" AS
        WITH copies AS (
            SELECT fid, row_number() OVER (PARTITION BY {keys} ORDER BY fid) AS copy
            FROM "{ln.ref}"
        )
        SELECT r.fid AS rid, coalesce(a.level, r."{ln.level_column}") AS level,
               a.source_code, a.gfid, r.geom, c.copy > 1 AS repeated,
               CASE
                   WHEN c.copy > 1 THEN 'duplicate-row'
                   WHEN a.rid IS NULL THEN 'level-not-packaged'
                   WHEN a.gfids IS NULL THEN 'unknown-code'
                   WHEN len(a.gfids) > 1 THEN 'ambiguous-code'
                   WHEN NOT ST_Covers(u.geom, r.geom) THEN 'outside-unit'
                   WHEN ST_Distance(r.geom, ST_Centroid(u.geom)) < {tol}
                   THEN 'auto-placed'
               END AS kind
        FROM "{ln.ref}" r
        JOIN copies c USING (fid)
        LEFT JOIN "{ln.assigned}" a ON a.rid = r.fid
        LEFT JOIN "{units}" u ON u.level = a.level AND u.fid = a.gfid
    """)
    conn.execute(f"""--sql
        UPDATE "{chk}" SET kind = 'duplicate'
        WHERE NOT repeated AND (kind IS NULL OR kind = 'auto-placed')
          AND (level, gfid) IN (
              SELECT (level, gfid) FROM "{chk}"
              WHERE gfid IS NOT NULL AND NOT repeated
              GROUP BY ALL HAVING count(*) > 1
          )
    """)

    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{out}" AS
        SELECT * FROM "{ln.ref}"
        WHERE fid NOT IN (SELECT rid FROM "{chk}" WHERE repeated)
    """)
    parents = _parent_columns(conn, ln)
    _rewrite_codes(conn, out, gen, units, ln, depth_column)
    _rewrite_parent_codes(conn, out, gen, units, ln, depth_column, parents)
    renamed = _set_location_code(conn, out, gen, ln, depth_column)
    names = f"{name}_03_names"
    _name_mismatches(conn, out, gen, ln, depth_column, parents, names)
    order = [c for c in _columns(conn, out) if c != "geom"]
    if renamed:
        # A supplied loc_pcode keeps its place as loc_pcode1, the new code before it.
        order.remove(CODE_COLUMN)
        order.insert(order.index(f"{CODE_COLUMN}1"), CODE_COLUMN)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_03" AS
        SELECT {", ".join(f'"{c}"' for c in order)}, geom FROM "{out}" ORDER BY fid
    """)

    errors_sql = ", ".join(f"'{k}'" for k in ERROR_KINDS)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_03_issues" AS
        SELECT c.geom, c.kind,
               CASE WHEN c.kind IN ({errors_sql}) THEN 'error' ELSE 'warn' END
                   AS severity,
               c.level, c.source_code, g."{ln.code}",
               NULL::VARCHAR AS supplied_name, NULL::VARCHAR AS unit_name
        FROM "{chk}" c
        LEFT JOIN "{gen}" g ON g."{depth_column}" = c.level AND g.fid = c.gfid
        WHERE c.kind IS NOT NULL
        UNION ALL
        SELECT c.geom, 'name-mismatch', 'warn', n.level, c.source_code, n.code,
               n.supplied_name, n.unit_name
        FROM "{names}" n JOIN "{chk}" c ON c.rid = n.rid
        ORDER BY severity, level, kind, source_code
    """)
    conn.execute(f'DROP TABLE "{names}"')
    drop(conn, name)
    kinds = conn.execute(f"""--sql
        SELECT kind, count(*) FROM "{name}_03_issues" GROUP BY 1 ORDER BY 1
    """).fetchall()
    logger.info("capitals issues: %s", dict(kinds))
    return conn.execute(f"""--sql
        SELECT count(*) FROM "{name}_03_issues" WHERE severity = 'error'
    """).fetchall()[0][0]
