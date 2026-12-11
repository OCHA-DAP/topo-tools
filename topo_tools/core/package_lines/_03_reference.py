"""Cuts the outline where a reference layer's lines break and adds their attributes."""

from logging import getLogger
from pathlib import Path

from duckdb import DuckDBPyConnection

from topo_tools.core.constants import SNAP_TOLERANCE
from topo_tools.core.duckdb_utils import bbox_columns_sql
from topo_tools.core.io import read_and_reproject

logger = getLogger(__name__)


def _columns(conn: DuckDBPyConnection, table: str) -> list[str]:
    return [r[0] for r in conn.execute(f'DESCRIBE "{table}"').fetchall()]


def _drop(conn: DuckDBPyConnection, name: str) -> None:
    for n in range(1, 9):
        conn.execute(f'DROP TABLE IF EXISTS "{name}_03_tmp{n}"')


def main(  # noqa: PLR0915
    conn: DuckDBPyConnection,
    name: str,
    reference: Path | str,
    depth_column: str,
) -> None:
    """Build `{name}_03`: each outer row is cut where its reference lines break.

    Those pieces and the matched coarsest shared rows gain the reference's columns.
    """
    table_in = f"{name}_02"
    code = conn.execute(
        "SELECT comment FROM duckdb_tables() WHERE table_name = ?", [table_in]
    ).fetchall()[0][0]
    if not code:
        msg = "reference lines need a code column on the input to match sides"
        raise ValueError(msg)
    out_cols = [c for c in _columns(conn, table_in) if c != "geom"]
    sides = [c[2:] for c in out_cols if c.startswith("b_")]

    ref = f"{name}_03_tmp1"
    read_and_reproject(conn, ref, reference)
    conn.execute(f'ALTER TABLE "{ref}_01" RENAME TO "{ref}"')
    ref_cols = _columns(conn, ref)
    missing = [
        f"{s}_{c}" for c in sides for s in ("a", "b") if f"{s}_{c}" not in ref_cols
    ]
    if missing:
        _drop(conn, name)
        msg = f"reference lines lack column(s) {missing}"
        raise ValueError(msg)
    extras = [
        c
        for c in ref_cols
        if c not in out_cols
        and c not in {"fid", "geom", depth_column}
        and not c.startswith(("a_", "b_"))
    ]

    # Reference and input are snapped apart, so their vertices may sit two snaps apart.
    tol = 2 * SNAP_TOLERANCE

    ac, bc = f'"a_{code}"', f'"b_{code}"'
    no_b = " AND ".join(f'"b_{c}" IS NULL' for c in sides)
    parts, rows, matches = (f"{name}_03_tmp{n}" for n in (2, 3, 4))
    ref_side_cols = ", ".join(f'"{s}_{c}"' for c in sides for s in ("a", "b"))
    extra_cols = "".join(f', "{c}"' for c in extras)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{parts}" AS
        SELECT *, {bbox_columns_sql("g")} FROM (
            SELECT fid AS rid, {ref_side_cols}{extra_cols},
                   UNNEST(ST_Dump(geom)).geom AS g
            FROM "{ref}"
        )
    """)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{rows}" AS
        SELECT *, {bbox_columns_sql("geom")} FROM (
            SELECT *, {no_b} AS exterior,
                   "{depth_column}" IS NOT DISTINCT FROM (
                       SELECT min("{depth_column}") FROM "{table_in}" WHERE NOT ({no_b})
                   ) AS shared
            FROM (SELECT row_number() OVER () AS tid, * FROM "{table_in}")
        )
    """)
    buffers = f"{name}_03_tmp8"
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{buffers}" AS
        SELECT tid, ST_Buffer(geom, {tol}) AS buf FROM "{rows}" WHERE exterior OR shared
    """)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{matches}" AS
        SELECT row_number() OVER (ORDER BY t.tid, p.rid, ST_AsWKB(p.g)) AS mid,
               t.tid, t.exterior, p.*
        FROM "{rows}" t
        JOIN "{buffers}" u USING (tid)
        JOIN "{parts}" p
          ON p.xmin <= t.xmax AND p.xmax >= t.xmin
         AND p.ymin <= t.ymax AND p.ymax >= t.ymin
        WHERE ST_Length(ST_Difference(p.g, u.buf)) <= {tol} AND (
            (t.exterior AND (p.{ac} = t.{ac} OR p.{bc} = t.{ac}))
            OR (p.{ac} = t.{ac} AND p.{bc} = t.{bc})
            OR (p.{ac} = t.{bc} AND p.{bc} = t.{ac})
        )
    """)
    # A reference that draws one line twice keeps its first copy.
    conn.execute(f"""--sql
        DELETE FROM "{matches}" q WHERE EXISTS (
            SELECT 1 FROM "{matches}" p
            WHERE p.tid = q.tid AND p.mid < q.mid
              AND p.xmin <= q.xmax AND p.xmax >= q.xmin
              AND p.ymin <= q.ymax AND p.ymax >= q.ymin
              AND ST_Length(ST_Difference(q.g, ST_Buffer(p.g, {tol}))) <= {tol}
        )
    """)

    uncovered = conn.execute(f"""--sql
        SELECT count(*), sum(ST_Length_Spheroid(gap)) FROM (
            SELECT CASE WHEN u IS NULL THEN t.geom
                        ELSE ST_Difference(t.geom, ST_Buffer(u, {tol})) END AS gap
            FROM "{rows}" t
            LEFT JOIN (
                SELECT tid, ST_Union_Agg(g) AS u FROM "{matches}" GROUP BY tid
            ) m USING (tid)
            WHERE t.exterior
        ) WHERE ST_Length(gap) > {tol}
    """).fetchall()[0]
    if uncovered[0]:
        _drop(conn, name)
        msg = (
            f"reference lines leave {uncovered[0]} outer line(s) uncovered, "
            f"{uncovered[1]:.0f} m in total"
        )
        raise ValueError(msg)

    keep = ", ".join(f't."{c}"' for c in out_cols if not c.startswith("b_"))
    b_sql = ", ".join(
        f'CASE WHEN p.{ac} = t.{ac} THEN p."b_{c}" ELSE p."a_{c}" END AS "b_{c}"'
        for c in sides
    )
    p_extras = "".join(f', p."{c}"' for c in extras)
    x_extras = "".join(f', arg_max("{c}", ST_Length(g)) AS "{c}"' for c in extras)
    # Where each piece starts along its outer row, read in the row's direction.
    a, b = "ST_StartPoint(p.g)", "ST_EndPoint(p.g)"
    mid = "ST_LineLocatePoint(t.geom, ST_LineInterpolatePoint(p.g, 0.5))"
    d = f"(ST_LineLocatePoint(t.geom, ST_LineInterpolatePoint(p.g, 0.5001)) - {mid})"
    forward = f"(CASE WHEN abs({d}) > 0.5 THEN -{d} ELSE {d} END) >= 0"
    pieces, verts, cuts = (f"{name}_03_tmp{n}" for n in (5, 6, 7))
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{pieces}" AS
        SELECT row_number() OVER () AS pid, t.tid, t.geom AS row_geom,
               ST_IsClosed(t.geom) AS closed, ST_NPoints(t.geom) AS n,
               {keep}, {b_sql}{p_extras},
               CASE WHEN {forward} THEN {a} ELSE {b} END AS c,
               ST_LineLocatePoint(
                   t.geom, CASE WHEN {forward} THEN {a} ELSE {b} END
               ) AS st
        FROM "{rows}" t JOIN "{matches}" p ON p.tid = t.tid
        WHERE t.exterior
    """)
    # A closed row's last vertex repeats its first, so it isn't listed twice.
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{verts}" AS
        SELECT tid, i::DOUBLE AS key, ST_PointN(geom, i::INTEGER) AS p
        FROM (
            SELECT tid, geom, UNNEST(generate_series(
                1, ST_NPoints(geom) - CASE WHEN ST_IsClosed(geom) THEN 1 ELSE 0 END
            )) AS i
            FROM "{rows}" WHERE exterior
        )
    """)
    # Each cut goes to the row's nearest vertex, so no vertex is ever added.
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{cuts}" AS
        SELECT c.pid, arg_min(v.key, ST_Distance(v.p, c.c)) AS key,
               min(ST_Distance_Sphere(v.p, c.c)) AS moved_m,
               min(ST_Distance(v.p, c.c)) AS moved
        FROM "{pieces}" c JOIN "{verts}" v ON v.tid = c.tid
        GROUP BY c.pid
    """)
    moved = conn.execute(f"""--sql
        SELECT count(*), max(moved_m) FROM "{cuts}" WHERE moved > {tol}
    """).fetchall()[0]
    if moved[0]:
        logger.warning(
            "moved %d reference line break(s) to the nearest outline vertex, "
            "up to %.3f m",
            moved[0],
            moved[1],
        )
    # Pieces run between consecutive cuts over the row's own vertices.
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{cuts}" AS
        SELECT c.* EXCLUDE (c), k.key AS lo,
               lead(k.key) OVER w AS hi,
               first_value(k.key) OVER w AS first_key,
               count(*) OVER (PARTITION BY c.tid) AS k,
               row_number() OVER w AS i
        FROM "{pieces}" c JOIN "{cuts}" k USING (pid)
        WINDOW w AS (PARTITION BY c.tid ORDER BY k.key, c.st, c.pid)
    """)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{pieces}" AS
        SELECT c.pid, CASE WHEN c.closed AND c.k = 1 THEN any_value(c.row_geom)
               WHEN count(*) >= 2 THEN ST_MakeLine(list(v.p ORDER BY CASE
                   WHEN c.closed AND v.key < c.lo THEN v.key + c.n ELSE v.key END
               )) END AS geom,
               count(*) AS points
        FROM "{cuts}" c JOIN "{verts}" v ON v.tid = c.tid AND (
            (NOT c.closed AND v.key BETWEEN CASE WHEN c.i = 1 THEN 1 ELSE c.lo END
                                        AND coalesce(c.hi, c.n))
            OR (c.closed AND c.hi IS NOT NULL AND v.key BETWEEN c.lo AND c.hi)
            OR (c.closed AND c.hi IS NULL AND (v.key >= c.lo OR v.key <= c.first_key))
        )
        GROUP BY c.pid, c.closed, c.k
    """)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_03" AS
        SELECT * EXCLUDE (tid, pos) FROM (
            SELECT t.tid, 0.0 AS pos, t.* EXCLUDE (
                tid, exterior, shared, xmin, xmax, ymin, ymax
            ){"".join(f', x."{c}"' for c in extras)}
            FROM "{rows}" t
            LEFT JOIN (
                SELECT tid{x_extras} FROM "{matches}" WHERE NOT exterior GROUP BY tid
            ) x USING (tid)
            WHERE NOT t.exterior
            UNION ALL BY NAME
            SELECT c.* EXCLUDE (pid, row_geom, closed, n, st, lo, hi, first_key, k, i),
                   c.lo AS pos, g.geom
            FROM "{cuts}" c JOIN "{pieces}" g USING (pid)
            WHERE g.points >= 2
        )
        ORDER BY tid, pos
    """)
    _drop(conn, name)
