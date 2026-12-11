"""Cuts the outline where a reference layer's lines break and adds their attributes."""

from logging import getLogger
from pathlib import Path

from duckdb import DuckDBPyConnection

from topo_tools.core.constants import SNAP_TOLERANCE, SUBDIVIDE_MAX_VERTICES
from topo_tools.core.duckdb_utils import bbox_columns_sql
from topo_tools.core.io import read_and_reproject

logger = getLogger(__name__)


def _columns(conn: DuckDBPyConnection, table: str) -> list[str]:
    return [r[0] for r in conn.execute(f'DESCRIBE "{table}"').fetchall()]


def _drop(conn: DuckDBPyConnection, name: str) -> None:
    for n in range(1, 10):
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
    comment = conn.execute(
        "SELECT comment FROM duckdb_tables() WHERE table_name = ?", [table_in]
    ).fetchall()
    if not comment:
        msg = f"no {table_in} table: run the boundaries step first"
        raise ValueError(msg)
    code = comment[0][0]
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
    # Reference-only columns travel packed, so their names never meet this stage's.
    packed = ", ".join(f'"{c}"' for c in extras)
    extra_cols = f", struct_pack({packed}) AS _ref" if extras else ""
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{parts}" AS
        SELECT *, {bbox_columns_sql("g")} FROM (
            SELECT row_number() OVER () AS pno, * FROM (
                SELECT fid AS rid, {ref_side_cols}{extra_cols},
                       UNNEST(ST_Dump(geom)).geom AS g
                FROM "{ref}"
            )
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

    # Long rows are cut at their own vertices into runs sharing an end vertex.
    chunks, step = f"{name}_03_tmp8", SUBDIVIDE_MAX_VERTICES - 1
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{chunks}" AS
        SELECT row_number() OVER () AS cid, tid, g, {bbox_columns_sql("g")} FROM (
            SELECT tid, ST_MakeLine(list(pt ORDER BY i)) AS g FROM (
                SELECT tid, i, pt, UNNEST(CASE
                    WHEN i = 1 OR (i - 1) % {step} <> 0 THEN [(i - 1) // {step}]
                    WHEN i = n THEN [(i - 1) // {step} - 1]
                    ELSE [(i - 1) // {step} - 1, (i - 1) // {step}] END) AS run
                FROM (
                    SELECT tid, len(pts) AS n,
                           generate_subscripts(pts, 1) AS i, UNNEST(pts) AS pt
                    FROM (
                        SELECT tid, [v.geom FOR v IN ST_Dump(ST_Points(geom))] AS pts
                        FROM "{rows}"
                        WHERE (exterior OR shared)
                          AND ST_NPoints(geom) > {SUBDIVIDE_MAX_VERTICES}
                    )
                )
            )
            GROUP BY tid, run
            UNION ALL
            SELECT tid, geom FROM "{rows}"
            WHERE (exterior OR shared) AND ST_NPoints(geom) <= {SUBDIVIDE_MAX_VERTICES}
        )
    """)
    # A part matches when it lies along its row, judged against the chunks near it.
    near = f"""
          ON ch.xmin <= p.xmax + {tol} AND ch.xmax >= p.xmin - {tol}
         AND ch.ymin <= p.ymax + {tol} AND ch.ymax >= p.ymin - {tol}"""
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{matches}" AS
        WITH cand AS (
            SELECT t.tid, t.exterior, p.pno
            FROM "{rows}" t
            JOIN "{parts}" p
              ON p.xmin <= t.xmax + {tol} AND p.xmax >= t.xmin - {tol}
             AND p.ymin <= t.ymax + {tol} AND p.ymax >= t.ymin - {tol}
            WHERE (t.exterior OR t.shared) AND (
                (t.exterior AND (p.{ac} = t.{ac} OR p.{bc} = t.{ac}))
                OR (p.{ac} = t.{ac} AND p.{bc} = t.{bc})
                OR (p.{ac} = t.{bc} AND p.{bc} = t.{ac})
            )
        ), local AS (
            SELECT c.tid, c.exterior, c.pno, ST_Union_Agg(ch.g) AS u
            FROM cand c
            JOIN "{parts}" p ON p.pno = c.pno
            JOIN "{chunks}" ch{near} AND ch.tid = c.tid
            GROUP BY c.tid, c.exterior, c.pno
        )
        SELECT row_number() OVER (ORDER BY l.tid, p.rid, ST_AsWKB(p.g)) AS mid,
               l.tid, l.exterior, p.*
        FROM local l JOIN "{parts}" p ON p.pno = l.pno
        WHERE ST_Length(ST_Difference(p.g, ST_Buffer(l.u, {tol}))) <= {tol}
    """)
    # A reference that draws one line twice keeps its first copy.
    conn.execute(f"""--sql
        DELETE FROM "{matches}" q WHERE EXISTS (
            SELECT 1 FROM "{matches}" p
            WHERE p.tid = q.tid AND p.mid < q.mid
              AND p.xmin <= q.xmax + {tol} AND p.xmax >= q.xmin - {tol}
              AND p.ymin <= q.ymax + {tol} AND p.ymax >= q.ymin - {tol}
              AND ST_Length(ST_Difference(q.g, ST_Buffer(p.g, {tol}))) <= {tol}
        )
    """)

    uncovered = conn.execute(f"""--sql
        SELECT count(DISTINCT tid), sum(ST_Length_Spheroid(gap)) FROM (
            SELECT ch.tid, CASE WHEN m.u IS NULL THEN ch.g
                        ELSE ST_Difference(ch.g, ST_Buffer(m.u, {tol})) END AS gap
            FROM "{chunks}" ch
            JOIN "{rows}" t ON t.tid = ch.tid
            LEFT JOIN (
                SELECT ch.cid, ST_Union_Agg(p.g) AS u
                FROM "{chunks}" ch JOIN "{matches}" p{near} AND p.tid = ch.tid
                GROUP BY ch.cid
            ) m ON m.cid = ch.cid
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
    p_extras = ", p._ref" if extras else ""
    x_extras = ", arg_max(_ref, ST_Length(g)) AS _ref" if extras else ""
    pieces, verts, cuts = (f"{name}_03_tmp{n}" for n in (5, 6, 7))
    # Each piece starts at the end the row reaches first on its way to the midpoint.
    fa = "ST_LineLocatePoint(t.geom, ST_StartPoint(p.g))"
    fb = "ST_LineLocatePoint(t.geom, ST_EndPoint(p.g))"
    fm = "ST_LineLocatePoint(t.geom, ST_LineInterpolatePoint(p.g, 0.5))"
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{pieces}" AS
        SELECT *, CASE WHEN start_is_a THEN fa ELSE fb END AS sf,
               CASE WHEN start_is_a THEN pa ELSE pb END AS c
        FROM (
            SELECT *, CASE WHEN fa <= fb THEN fa <= fm AND fm <= fb
                           ELSE NOT (fb < fm AND fm < fa) END AS start_is_a
            FROM (
                SELECT row_number() OVER () AS pid, t.tid,
                       ST_IsClosed(t.geom) AS closed, ST_Length(p.g) AS plen,
                       {keep}, {b_sql}{p_extras},
                       {fa} AS fa, {fb} AS fb,
                       {fm} AS fm,
                       ST_StartPoint(p.g) AS pa, ST_EndPoint(p.g) AS pb
                FROM "{rows}" t JOIN "{matches}" p ON p.tid = t.tid
                WHERE t.exterior
            )
        )
    """)
    # A closed row's last vertex repeats its first, so it isn't listed twice.
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{verts}" AS
        SELECT tid, key, p,
               coalesce(sum(step) OVER w / nullif(len, 0), 0.0) AS f,
               max(key) OVER (PARTITION BY tid) AS m
        FROM (
            SELECT tid, key, p, len,
                   coalesce(ST_Distance(p, lag(p) OVER (PARTITION BY tid ORDER BY key)),
                            0.0) AS step
            FROM (
                SELECT tid, ST_Length(geom) AS len, i AS key,
                       ST_PointN(geom, i::INTEGER) AS p
                FROM (
                    SELECT tid, geom, UNNEST(generate_series(1, ST_NPoints(geom)
                        - CASE WHEN ST_IsClosed(geom) THEN 1 ELSE 0 END)) AS i
                    FROM "{rows}" WHERE exterior
                )
            )
        )
        WINDOW w AS (PARTITION BY tid ORDER BY key)
    """)
    # Each break goes to the nearer of the row's two vertices around it.
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{cuts}" AS
        SELECT c.pid, c.tid, c.closed, c.plen, c.fm,
               CASE WHEN n.key IS NULL OR ST_Distance(a.p, c.c) <= ST_Distance(n.p, c.c)
                    THEN a.key ELSE n.key END AS key,
               a.m,
               least(ST_Distance(a.p, c.c),
                     coalesce(ST_Distance(n.p, c.c), 'inf'::DOUBLE)) AS moved,
               CASE WHEN n.key IS NULL OR ST_Distance(a.p, c.c) <= ST_Distance(n.p, c.c)
                    THEN ST_Distance_Sphere(a.p, c.c)
                    ELSE ST_Distance_Sphere(n.p, c.c) END AS moved_m
        FROM "{pieces}" c
        ASOF JOIN "{verts}" a ON a.tid = c.tid AND a.f <= c.sf
        ASOF LEFT JOIN (
            SELECT tid, key, p, f FROM "{verts}"
            UNION ALL
            SELECT tid, 1, first(p ORDER BY key), 1.0 FROM "{verts}" v
            WHERE tid IN (SELECT tid FROM "{rows}" WHERE ST_IsClosed(geom))
            GROUP BY tid
        ) n ON n.tid = c.tid AND n.f >= c.sf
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
    # Of breaks on one vertex, only the last along the row starts a piece.
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{cuts}" AS
        WITH ordered AS (
            SELECT *,
                   lead(key) OVER w AS next_key,
                   first_value(key) OVER w AS first_key,
                   count(DISTINCT key) OVER (PARTITION BY tid) AS keys,
                   count(*) OVER (PARTITION BY tid) AS pieces,
                   arg_max(pid, plen) OVER (PARTITION BY tid) AS longest
            FROM "{cuts}"
            WINDOW w AS (PARTITION BY tid ORDER BY fm, pid)
        ), kept AS (
            SELECT * EXCLUDE (next_key, first_key, keys, pieces, longest) FROM ordered
            WHERE CASE
                WHEN closed AND keys = 1 THEN pid = longest
                WHEN closed THEN key <> coalesce(next_key, first_key)
                ELSE key <> coalesce(next_key, m) OR pieces = 1
            END
        )
        SELECT * EXCLUDE (key),
               CASE WHEN NOT closed AND row_number() OVER w = 1 THEN 1 ELSE key END
                   AS lo,
               coalesce(lead(key) OVER w,
                        CASE WHEN closed THEN first_value(key) OVER w ELSE m END) AS hi
        FROM kept
        WINDOW w AS (PARTITION BY tid ORDER BY fm, pid)
    """)
    # Every vertex goes to the piece starting at or before it; a ring wraps.
    geoms = f"{name}_03_tmp9"
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{geoms}" AS
        WITH assigned AS (
            SELECT coalesce(k.pid, w.pid) AS pid, v.key, v.p
            FROM "{verts}" v
            ASOF LEFT JOIN "{cuts}" k ON k.tid = v.tid AND v.key >= k.lo
            LEFT JOIN (
                SELECT tid, arg_max(pid, lo) AS pid FROM "{cuts}" GROUP BY tid
            ) w ON w.tid = v.tid
        ), ends AS (
            SELECT k.pid, CASE WHEN k.hi > k.lo THEN k.hi ELSE k.hi + k.m END AS ord,
                   v.p
            FROM "{cuts}" k JOIN "{verts}" v ON v.tid = k.tid AND v.key = k.hi
            WHERE k.closed OR k.hi < k.m
        )
        SELECT pid, count(*) AS points,
               CASE WHEN count(*) >= 2 THEN ST_MakeLine(list(p ORDER BY ord)) END
                   AS geom
        FROM (
            SELECT a.pid, CASE WHEN a.key < k.lo THEN a.key + k.m ELSE a.key END
                       AS ord, a.p
            FROM assigned a JOIN "{cuts}" k USING (pid)
            UNION ALL
            SELECT pid, ord, p FROM ends
        )
        GROUP BY pid
    """)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_03" AS
        SELECT * EXCLUDE (tid, pos{", _ref" if extras else ""})
               {", UNNEST(_ref)" if extras else ""}
        FROM (
            SELECT t.tid, 0.0 AS pos, t.* EXCLUDE (
                tid, exterior, shared, xmin, xmax, ymin, ymax
            ){", x._ref" if extras else ""}
            FROM "{rows}" t
            LEFT JOIN (
                SELECT tid{x_extras} FROM "{matches}" WHERE NOT exterior GROUP BY tid
            ) x USING (tid)
            WHERE NOT t.exterior
            UNION ALL BY NAME
            SELECT p.* EXCLUDE (
                       pid, closed, plen, fa, fb, fm, pa, pb, start_is_a, sf, c
                   ), p.fm AS pos, g.geom
            FROM "{pieces}" p JOIN "{geoms}" g USING (pid)
            WHERE g.points >= 2
        )
        ORDER BY tid, pos
    """)
    _drop(conn, name)
