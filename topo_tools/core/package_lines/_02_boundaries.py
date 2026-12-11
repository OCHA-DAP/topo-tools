"""Builds a deduplicated shared+exterior boundary line network, tagged by depth."""

from duckdb import DuckDBPyConnection

from topo_tools.core.admin_columns import generic_families
from topo_tools.core.constants import SNAP_TOLERANCE, SUBDIVIDE_MAX_VERTICES
from topo_tools.core.dissolve import _02_dissolve as dissolve_stage
from topo_tools.core.duckdb_utils import bbox_columns_sql
from topo_tools.core.package_lines._constants import (
    SIDE_SAMPLES,
    TANGENT_STEP_DEG,
    TILE_DEG,
    TILE_MARGIN_DEG,
)
from topo_tools.core.schema_map._identity_names import generic_names_by_family
from topo_tools.core.schema_map._level_columns import (
    detect_levels_with_root,
    fallback_families,
    group_families_by_level,
    level_code_columns,
    verify_functional_cluster,
)
from topo_tools.core.schema_map._target_schema import TargetSchema


def _classification_sql(levels: list[int], code_columns: list[str]) -> str:
    if len(levels) == 1:
        return str(levels[0])
    cases = "".join(
        f'WHEN l."{col}" IS DISTINCT FROM r."{col}" THEN {level} '
        for level, col in zip(levels[:-1], code_columns[:-1], strict=True)
        if col is not None
    )
    return f"CASE {cases}ELSE {levels[-1]} END"


def _check_every_fid_present(
    conn: DuckDBPyConnection, dissolved: str, lines: str
) -> None:
    missing = conn.execute(f"""--sql
        SELECT fid FROM "{dissolved}"
        WHERE fid NOT IN (
            SELECT left_fid FROM "{lines}"
            UNION
            SELECT right_fid FROM "{lines}" WHERE right_fid IS NOT NULL
        )
    """).fetchall()
    if missing:
        fids = [m[0] for m in missing]
        msg = f"{lines}: fid(s) missing from every boundary row: {fids}"
        raise ValueError(msg)


def _canonical_sides(
    conn: DuckDBPyConnection,
    rows: str,
    dissolved: str,
    levels: list[int],
    code_columns: list,
) -> None:
    """Swap (and reverse) a shared row so the left code at its depth sorts first."""
    cases = "".join(
        f'WHEN {level} THEN [l."{col}", r."{col}"] '
        for level, col in zip(levels, code_columns, strict=True)
        if col is not None
    )
    if not cases:
        return
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{rows}" AS
        SELECT CASE WHEN swap THEN right_fid ELSE left_fid END AS left_fid,
               CASE WHEN swap THEN left_fid ELSE right_fid END AS right_fid,
               depth, CASE WHEN swap THEN ST_Reverse(geom) ELSE geom END AS geom
        FROM (
            SELECT s.*, coalesce(
                       codes[1] IS NULL AND codes[2] IS NOT NULL
                       OR codes[1] > codes[2], false) AS swap
            FROM (
                SELECT s.*, CASE s.depth {cases}END AS codes
                FROM "{rows}" s
                JOIN "{dissolved}" l ON l.fid = s.left_fid
                LEFT JOIN "{dissolved}" r ON r.fid = s.right_fid
            ) s
        )
    """)


def _orient_left(conn: DuckDBPyConnection, lines: str, runs: str) -> None:
    """Reverse each line running mostly along its left unit's boundary runs."""
    k, margin = SIDE_SAMPLES, TILE_MARGIN_DEG
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{lines}" AS
        SELECT row_number() OVER () AS rid, * FROM "{lines}"
    """)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{lines}_tmp1" AS
        SELECT rid, fid, i, m, ST_X(m) AS mx, ST_Y(m) AS my,
               floor(ST_X(m) / {TILE_DEG})::BIGINT AS tx,
               floor(ST_Y(m) / {TILE_DEG})::BIGINT AS ty,
               ST_X(q) - ST_X(p) AS dx, ST_Y(q) - ST_Y(p) AS dy
        FROM (
            SELECT rid, fid, i, ST_LineInterpolatePoint(geom, f) AS m,
                   ST_LineInterpolatePoint(geom, greatest(f - d, 0)) AS p,
                   ST_LineInterpolatePoint(geom, least(f + d, 1)) AS q
            FROM (
                SELECT rid, left_fid AS fid, geom, UNNEST(range({k})) AS i,
                       (UNNEST(range({k})) + 0.5) / {k} AS f,
                       least(0.5 / {k}, {TANGENT_STEP_DEG} / ST_Length(geom)) AS d
                FROM "{lines}"
            )
        )
    """)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{lines}_tmp2" AS
        SELECT row_number() OVER () AS bid, fid, tx, ty, geom,
               {bbox_columns_sql("geom")}
        FROM (SELECT fid, tx, ty, UNNEST(ST_Dump(geom)).geom AS geom FROM "{runs}")
    """)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{lines}_tmp3" AS
        SELECT s.rid, s.i, arg_min(r.bid, ST_Distance(r.geom, s.m)) AS bid
        FROM "{lines}_tmp1" s
        JOIN "{lines}_tmp2" r ON r.fid = s.fid AND r.tx = s.tx AND r.ty = s.ty
          AND s.mx BETWEEN r.xmin - {margin} AND r.xmax + {margin}
          AND s.my BETWEEN r.ymin - {margin} AND r.ymax + {margin}
        GROUP BY s.rid, s.i
    """)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{lines}" AS
        WITH tangents AS (
            SELECT s.rid, s.dx, s.dy,
                   ST_LineInterpolatePoint(r.geom, greatest(t - e, 0)) AS p,
                   ST_LineInterpolatePoint(r.geom, least(t + e, 1)) AS q
            FROM "{lines}_tmp1" s
            JOIN "{lines}_tmp3" n USING (rid, i)
            JOIN (
                SELECT bid, geom,
                       least({TANGENT_STEP_DEG} / ST_Length(geom), 0.25) AS e
                FROM "{lines}_tmp2"
            ) r USING (bid),
            LATERAL (SELECT ST_LineLocatePoint(r.geom, s.m) AS t)
        ),
        votes AS (
            SELECT rid, sum(sign(dx * (ST_X(q) - ST_X(p))
                                 + dy * (ST_Y(q) - ST_Y(p)))) AS along
            FROM tangents GROUP BY rid
        )
        SELECT l.left_fid, l.right_fid,
               CASE WHEN v.along > 0 THEN ST_Reverse(l.geom) ELSE l.geom END AS geom
        FROM "{lines}" l LEFT JOIN votes v USING (rid)
    """)
    for table in ["tmp1", "tmp2", "tmp3"]:
        conn.execute(f'DROP TABLE "{lines}_{table}"')


def _outer_depth(
    conn: DuckDBPyConnection,
    table: str,
    levels: list[int],
    code_columns: list,
) -> int:
    """Return the coarsest level if it has one unit (its outline), else one less."""
    code = code_columns[0]
    if code is None:
        return min(levels)
    units = conn.execute(f'SELECT COUNT(DISTINCT "{code}") FROM "{table}"').fetchall()
    return min(levels) if units[0][0] <= 1 else min(levels) - 1


def _labels(
    families: dict[str, dict[int, str]],
    levels: list[int],
    code_columns: list,
    dissolved_columns: set[str],
    outer_depth: int,
) -> dict[str, dict[int, str]]:
    """Each label's source column per row depth; outer edges use the coarsest."""
    label_levels = {lvl: lvl for lvl in levels} | {outer_depth: min(levels)}
    if not families:
        families = {"code": dict(zip(levels, code_columns, strict=True))}
    labels = {
        generic: {
            depth: per_level[lvl]
            for depth, lvl in label_levels.items()
            if per_level.get(lvl) in dissolved_columns
        }
        for generic, per_level in families.items()
    }
    labels = {generic: by_depth for generic, by_depth in labels.items() if by_depth}
    return labels or {"code": {}}


def _auto_detect(
    conn: DuckDBPyConnection, table_in: str, dissolved: str, levels: list[int]
) -> tuple[list, dict[str, dict[int, str]], int | None]:
    """Dissolve at the detected finest level; return codes, families, root level."""
    level_columns = detect_levels_with_root(conn, table_in)
    for n in levels:
        cols = level_columns[n]
        if not cols.group_by and len(level_columns) > 1 and not cols.is_root:
            msg = f"no reliable group-by column detected for level {n}"
            raise ValueError(msg)
    families = group_families_by_level(
        conn, table_in, level_columns
    ) or fallback_families(level_columns, levels)
    code_columns = level_code_columns(level_columns, families, levels)
    finest_group_by = level_columns[max(levels)].group_by
    if finest_group_by:
        verify_functional_cluster(conn, table_in, code_columns[-1], finest_group_by)
    dissolve_stage.main(conn, table_in, dissolved, group_by=finest_group_by)
    families = generic_names_by_family(families, levels, code_columns)
    root = next((n for n, c in level_columns.items() if c.is_root), None)
    return code_columns, families, root


def main(  # noqa: PLR0913
    conn: DuckDBPyConnection,
    name: str,
    levels: list[int],
    schema: TargetSchema | None,
    depth_column: str,
    *,
    min_level: int | None = None,
) -> None:
    """Dissolve at the finest level, then extract and classify its boundary network.

    A None `schema` triggers structural auto-detection of each level's columns.
    """
    reserved = {"left_fid", "right_fid", "geom"}
    if depth_column in reserved:
        msg = f"depth_column {depth_column!r} collides with a fixed output column"
        raise ValueError(msg)

    if min_level is not None and min_level > max(levels):
        msg = f"no admin level at or above min_level {min_level}"
        raise ValueError(msg)

    table_in = f"{name}_01"
    root_level = None
    dissolved = f"{name}_02_dissolved"
    if schema is not None:
        code_columns = [schema.code_field.format(n=n) for n in levels]
        columns = [r[0] for r in conn.execute(f'DESCRIBE "{table_in}"').fetchall()]
        families = generic_families(
            columns, levels, schema.name_field, schema.code_field
        )
        dissolve_stage.main(
            conn,
            table_in,
            dissolved,
            group_by=[code_columns[-1]],
            target_schema=schema,
        )
    else:
        code_columns, families, root_level = _auto_detect(
            conn, table_in, dissolved, levels
        )

    dissolved_columns = {
        r[0] for r in conn.execute(f'DESCRIBE "{dissolved}"').fetchall()
    }
    outer_depth = _outer_depth(conn, table_in, levels, code_columns)
    labels = _labels(families, levels, code_columns, dissolved_columns, outer_depth)

    _noded_lines(conn, name, dissolved)

    # A whole-table-constant root never separates two units; a NULL would.
    classification = _classification_sql(
        levels,
        [
            None if n == root_level else c
            for n, c in zip(levels, code_columns, strict=True)
        ],
    )
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_02_rows" AS
        SELECT s.left_fid, s.right_fid,
               CASE WHEN s.right_fid IS NULL THEN {outer_depth}
               ELSE {classification} END AS depth, s.geom
        FROM "{name}_02_lines" s
        JOIN "{dissolved}" l ON l.fid = s.left_fid
        LEFT JOIN "{dissolved}" r ON r.fid = s.right_fid
    """)
    _canonical_sides(conn, f"{name}_02_rows", dissolved, levels, code_columns)

    def _label(side: str, by_depth: dict[int, str]) -> str:
        cases = "".join(
            f'WHEN {depth} THEN {side}."{col}" ' for depth, col in by_depth.items()
        )
        return f"CASE s.depth {cases}END" if cases else "NULL"

    label_sql = ", ".join(
        f'{_label(side, by_depth)} AS "{side}_{generic}"'
        for side in ("a", "b")
        for generic, by_depth in labels.items()
    )
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_02" AS
        SELECT s.left_fid, s.right_fid, {label_sql},
               s.depth AS "{depth_column}", s.geom
        FROM "{name}_02_rows" s
        JOIN "{dissolved}" a ON a.fid = s.left_fid
        LEFT JOIN "{dissolved}" b ON b.fid = s.right_fid
    """)

    _check_every_fid_present(conn, dissolved, f"{name}_02")

    # fid is a fresh row_number() per run, useless once code columns resolve
    # each side's real identity; rows sharing every label merge per contiguous run.
    keys = ", ".join(
        f'"{r[0]}"'
        for r in conn.execute(f'DESCRIBE "{name}_02"').fetchall()
        if r[0] not in reserved
    )
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_02" AS
        SELECT * EXCLUDE (first_fid, last_fid) FROM (
            SELECT {keys}, min(left_fid) AS first_fid,
                   min(right_fid) AS last_fid,
                   UNNEST(ST_Dump(ST_LineMerge(
                       ST_Collect(list(geom ORDER BY ST_AsWKB(geom))), true
                   ))).geom AS geom
            FROM "{name}_02"
            {f'WHERE "{depth_column}" >= {min_level}' if min_level is not None else ""}
            GROUP BY {keys}
        )
        ORDER BY first_fid, last_fid NULLS LAST, ST_AsWKB(geom)
    """)

    for table in ["lines", "rows"]:
        conn.execute(f'DROP TABLE IF EXISTS "{name}_02_{table}"')
    code = next(
        (
            generic
            for generic, by_depth in labels.items()
            if code_columns[0] is not None
            and by_depth.get(outer_depth) == code_columns[0]
        ),
        "",
    )
    # The outer edges' code column, for a later step run on its own.
    quoted = code.replace("'", "''")
    conn.execute(f"COMMENT ON TABLE \"{name}_02\" IS '{quoted}'")


def _snap_ends(conn: DuckDBPyConnection, table: str, key: str, tol: float) -> None:
    """Move each endpoint onto the least endpoint within tol; drop zero-length lines."""
    cell = TILE_MARGIN_DEG
    near = f"(a.x - b.x) ** 2 + (a.y - b.y) ** 2 < {tol} ** 2"
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{table}" AS
        WITH ends AS (
            SELECT {key}, side, ST_X(pt) AS x, ST_Y(pt) AS y, pt,
                   floor(ST_X(pt) / {cell})::BIGINT AS gx,
                   floor(ST_Y(pt) / {cell})::BIGINT AS gy
            FROM (
                SELECT {key}, UNNEST([0, 1]) AS side,
                       UNNEST([ST_StartPoint(geom), ST_EndPoint(geom)]) AS pt
                FROM "{table}"
            )
        ),
        probes AS (
            SELECT {key}, side, x, y, gx + dx AS gx, gy + dy AS gy
            FROM ends, (SELECT UNNEST([-1, 0, 1]) AS dx),
                 (SELECT UNNEST([-1, 0, 1]) AS dy)
            WHERE (dx = 0 OR (dx = -1 AND x - gx * {cell} < {tol})
                   OR (dx = 1 AND (gx + 1) * {cell} - x < {tol}))
              AND (dy = 0 OR (dy = -1 AND y - gy * {cell} < {tol})
                   OR (dy = 1 AND (gy + 1) * {cell} - y < {tol}))
        ),
        targets AS (
            SELECT a.{key}, a.side, arg_min(b.pt, [b.x, b.y]) AS pt
            FROM probes a JOIN ends b ON a.gx = b.gx AND a.gy = b.gy
              AND a.{key} <> b.{key} AND {near}
              AND (b.x < a.x OR (b.x = a.x AND b.y < a.y))
            GROUP BY a.{key}, a.side
        ),
        moves AS (
            SELECT {key}, any_value(pt) FILTER (side = 0) AS first,
                   any_value(pt) FILTER (side = 1) AS last
            FROM targets GROUP BY {key}
        )
        SELECT * FROM (
            SELECT t.* REPLACE (CASE WHEN m.{key} IS NULL THEN t.geom
                ELSE ST_MakeLine(list_concat(
                    [coalesce(m.first, ST_StartPoint(t.geom))],
                    list_slice([p.geom FOR p IN ST_Dump(ST_Points(t.geom))], 2, -2),
                    [coalesce(m.last, ST_EndPoint(t.geom))]
                )) END AS geom)
            FROM "{table}" t LEFT JOIN moves m USING ({key})
        )
        WHERE ST_Length(geom) > 0
    """)


def _tile_range(low: str, high: str) -> str:
    first, last = (f"floor({v} / {TILE_DEG})::BIGINT" for v in (low, high))
    return f"range({first}, {last} + 1)"


def _envelope(margin: float) -> str:
    return (
        f"ST_MakeEnvelope(tx * {TILE_DEG} - {margin}, ty * {TILE_DEG} - {margin}, "
        f"(tx + 1) * {TILE_DEG} + {margin}, (ty + 1) * {TILE_DEG} + {margin})"
    )


def _clip_to_tile(margin: float) -> str:
    """Clip geom to its tile, skipping the clip for a geom already inside it."""
    inside = " AND ".join(
        [
            f"xmin >= tx * {TILE_DEG} - {margin}",
            f"xmax <= (tx + 1) * {TILE_DEG} + {margin}",
            f"ymin >= ty * {TILE_DEG} - {margin}",
            f"ymax <= (ty + 1) * {TILE_DEG} + {margin}",
        ]
    )
    clip = f"ST_CollectionExtract(ST_Intersection(geom, {_envelope(margin)}), 2)"
    return f"CASE WHEN {inside} THEN geom ELSE {clip} END"


def _noded_lines(conn: DuckDBPyConnection, name: str, dissolved: str) -> None:
    """Node every unit boundary per grid tile, label each edge by its one or two units.

    Writes `{name}_02_lines` (left_fid, right_fid, geom), left_fid's unit on its left.
    """
    tol = SNAP_TOLERANCE * 10
    margin = TILE_MARGIN_DEG
    step = SUBDIVIDE_MAX_VERTICES - 1
    # A whole boundary repeated per tile runs out of memory on a large unit, so
    # long parts are cut at their own vertices into runs sharing an end vertex.
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_02_tmp1" AS
        WITH parts AS (
            SELECT fid, row_number() OVER () AS part, geom
            FROM (
                -- Normalized rings keep each unit's interior on their right.
                SELECT fid,
                       UNNEST(ST_Dump(ST_Boundary(ST_Normalize(geom)))).geom AS geom
                FROM "{dissolved}"
            )
        ),
        verts AS (
            SELECT fid, part, generate_subscripts(pts, 1) AS i, UNNEST(pts) AS pt
            FROM (
                SELECT fid, part, [p.geom FOR p IN ST_Dump(ST_Points(geom))] AS pts
                FROM parts WHERE ST_NPoints(geom) > {SUBDIVIDE_MAX_VERTICES}
            )
        ),
        runs AS (
            SELECT fid, part, i, pt, (i - 1) // {step} AS k FROM verts
            UNION ALL
            SELECT fid, part, i, pt, (i - 1) // {step} - 1 AS k FROM verts
            WHERE i > 1 AND (i - 1) % {step} = 0
        )
        SELECT fid, geom, {bbox_columns_sql("geom")}
        FROM (
            SELECT fid, geom FROM parts
            WHERE ST_NPoints(geom) <= {SUBDIVIDE_MAX_VERTICES}
            UNION ALL
            SELECT fid, ST_MakeLine(list(pt ORDER BY i)) AS geom
            FROM runs GROUP BY fid, part, k HAVING count(*) > 1
        )
    """)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_02_tmp2" AS
        SELECT row_number() OVER () AS bid, fid, tx, ty, geom,
               {bbox_columns_sql("geom")}
        FROM (
            SELECT fid, tx, ty, {_clip_to_tile(margin)} AS geom
            FROM "{name}_02_tmp1",
                 LATERAL (SELECT UNNEST({
        _tile_range(f"(xmin - {margin})", f"(xmax + {margin})")
    }) AS tx),
                 LATERAL (SELECT UNNEST({
        _tile_range(f"(ymin - {margin})", f"(ymax + {margin})")
    }) AS ty)
        )
        WHERE NOT ST_IsEmpty(geom)
    """)
    conn.execute(f'DROP TABLE "{name}_02_tmp1"')
    # Computing the edge columns in the noding query itself makes it about 3x slower.
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_02_tmp3" AS
        SELECT row_number() OVER () AS eid, tx, ty, geom
        FROM (
            SELECT tx, ty,
                   UNNEST(ST_Dump(ST_LineMerge(ST_Union_Agg(geom)))).geom AS geom
            FROM "{name}_02_tmp2" GROUP BY tx, ty
        )
    """)
    _snap_ends(conn, f"{name}_02_tmp3", "eid", tol)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_02_tmp3" AS
        SELECT row_number() OVER (
                   ORDER BY tx, ty, ST_XMin(geom), ST_YMin(geom), ST_AsWKB(geom)
               ) AS eid, tx, ty, geom,
               ST_LineInterpolatePoint(geom, 0.5) AS mid,
               {bbox_columns_sql("geom")}
        FROM (SELECT tx, ty, ST_Normalize(geom) AS geom FROM "{name}_02_tmp3")
    """)
    # Pairing on bbox columns alone first keeps geometry out of the join's hash table.
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_02_tmp4" AS
        SELECT e.eid, b.bid
        FROM (SELECT eid, tx, ty, ST_X(mid) AS mx, ST_Y(mid) AS my
              FROM "{name}_02_tmp3") e
        JOIN (SELECT bid, tx, ty, xmin, xmax, ymin, ymax FROM "{name}_02_tmp2") b
          ON b.tx = e.tx AND b.ty = e.ty
          AND e.mx BETWEEN b.xmin - {tol} AND b.xmax + {tol}
          AND e.my BETWEEN b.ymin - {tol} AND b.ymax + {tol}
    """)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_02_tmp4" AS
        WITH near AS (
            SELECT c.eid, b.fid, min(ST_Distance(b.geom, e.mid)) AS dist
            FROM "{name}_02_tmp4" c
            JOIN (SELECT eid, mid FROM "{name}_02_tmp3") e USING (eid)
            JOIN (SELECT bid, fid, geom FROM "{name}_02_tmp2") b USING (bid)
            WHERE ST_DWithin(b.geom, e.mid, {tol})
            GROUP BY c.eid, b.fid
        ),
        ranked AS (
            SELECT eid, fid, row_number() OVER (
                PARTITION BY eid ORDER BY dist, fid
            ) AS rank
            FROM near
        )
        SELECT eid, min(fid) AS left_fid,
               CASE WHEN count(*) = 2 THEN max(fid) END AS right_fid
        FROM ranked WHERE rank <= 2 GROUP BY eid
    """)
    # Each side's vertices go into the other's copy of a shared border.
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_02_tmp5" AS
        WITH labelled AS (
            SELECT l.eid, l.left_fid, l.right_fid,
                   e.tx, e.ty, e.geom, e.xmin, e.xmax, e.ymin, e.ymax
            FROM "{name}_02_tmp4" l JOIN "{name}_02_tmp3" e USING (eid)
            WHERE l.right_fid IS NOT NULL
        )
        SELECT a.eid,
               ST_Snap(any_value(a.geom),
                       ST_Collect(list_append(
                           list(b.geom ORDER BY b.eid), any_value(a.geom)
                       )),
                       {tol}) AS geom
        FROM labelled a JOIN labelled b ON a.tx = b.tx AND a.ty = b.ty
          AND a.left_fid = b.left_fid AND a.right_fid = b.right_fid
          AND a.eid <> b.eid
          AND a.xmin <= b.xmax + {tol} AND a.xmax >= b.xmin - {tol}
          AND a.ymin <= b.ymax + {tol} AND a.ymax >= b.ymin - {tol}
        GROUP BY a.eid
    """)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_02_tmp6" AS
        SELECT row_number() OVER (
                   ORDER BY left_fid, right_fid, ST_AsWKB(geom)
               ) AS pid, left_fid, right_fid, geom
        FROM (
            SELECT l.left_fid, l.right_fid, {_clip_to_tile(0)} AS geom
            FROM (
                SELECT e.eid, e.tx, e.ty, e.xmin, e.xmax, e.ymin, e.ymax,
                       coalesce(s.geom, e.geom) AS geom
                FROM "{name}_02_tmp3" e LEFT JOIN "{name}_02_tmp5" s USING (eid)
            ) e
            JOIN "{name}_02_tmp4" l USING (eid)
        )
        WHERE NOT ST_IsEmpty(geom)
    """)
    for table in ["tmp3", "tmp4", "tmp5"]:
        conn.execute(f'DROP TABLE "{name}_02_{table}"')
    _snap_ends(conn, f"{name}_02_tmp6", "pid", tol)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_02_lines" AS
        SELECT left_fid, right_fid, geom
        FROM (
            SELECT left_fid, right_fid,
                   UNNEST(ST_Dump(ST_LineMerge(
                       ST_Union_Agg(geom ORDER BY pid)
                   ))).geom AS geom
            FROM "{name}_02_tmp6" GROUP BY left_fid, right_fid
        )
        WHERE NOT ST_IsEmpty(geom)
    """)
    conn.execute(f'DROP TABLE "{name}_02_tmp6"')
    _orient_left(conn, f"{name}_02_lines", f"{name}_02_tmp2")
    conn.execute(f'DROP TABLE "{name}_02_tmp2"')
