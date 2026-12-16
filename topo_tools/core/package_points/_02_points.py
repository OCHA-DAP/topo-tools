"""Dissolves each detected level and reduces it to a pole-of-inaccessibility point."""

from logging import getLogger

from duckdb import DuckDBPyConnection

from topo_tools.core.admin_columns import check_generic_names, generic_families
from topo_tools.core.dissolve import _02_dissolve as dissolve_stage
from topo_tools.core.schema_map._level_columns import (
    LevelColumns,
    detect_levels_with_root,
    fallback_families,
    group_families_by_level,
    level_code_columns,
    level_family_names,
    verify_functional_cluster,
)
from topo_tools.core.schema_map._target_schema import TargetSchema

logger = getLogger(__name__)


def _check_row_count(
    conn: DuckDBPyConnection, dissolved: str, source: str, group_by: list[str]
) -> None:
    dissolved_count = conn.execute(f'SELECT COUNT(*) FROM "{dissolved}"').fetchone()[0]
    if not group_by:
        distinct_count = 1
    else:
        group_by_sql = ", ".join(f'"{c}"' for c in group_by)
        distinct_count = conn.execute(
            f'SELECT COUNT(DISTINCT ({group_by_sql})) FROM "{source}"'
        ).fetchone()[0]
    if dissolved_count != distinct_count:
        msg = (
            f"{dissolved}: {dissolved_count} dissolved row(s) but "
            f"{distinct_count} distinct {group_by!r} value(s) in {source}"
        )
        raise ValueError(msg)


def _check_covers(conn: DuckDBPyConnection, dissolved: str, points: str) -> None:
    uncovered = conn.execute(f"""--sql
        SELECT COUNT(*) FROM "{dissolved}" d
        JOIN "{points}" p USING (fid)
        WHERE NOT ST_Covers(d.geom, p.geom)
    """).fetchone()[0]
    if uncovered:
        msg = f"{points}: {uncovered} label point(s) not covered by their own polygon"
        raise ValueError(msg)


def _level_group_by(
    schema: TargetSchema | None,
    level_columns: dict[int, LevelColumns] | None,
    n: int,
    families: dict[str, dict[int, str]],
) -> tuple[list[str], list[str]]:
    """One level's dissolve group_by and own identity columns."""
    own = [per_level[n] for per_level in families.values() if n in per_level]
    if schema is not None:
        return [schema.code_field.format(n=n)], own

    cluster = level_columns[n]
    if not cluster.group_by and len(level_columns) > 1 and not cluster.is_root:
        msg = f"no reliable group-by column detected for level {n}"
        raise ValueError(msg)
    return cluster.group_by, own or list(
        dict.fromkeys(cluster.group_by + cluster.identity_columns)
    )


def _identity_families(  # noqa: PLR0913
    conn: DuckDBPyConnection,
    table: str,
    schema: TargetSchema | None,
    level_columns: dict[int, LevelColumns] | None,
    levels: list[int],
    *,
    depth_column: str,
) -> dict[str, dict[int, str]]:
    """Every level's own identity columns, keyed by the file's own naming for it.

    An explicit schema keys its fields as code/name and their siblings by suffix.
    """
    if schema is not None:
        columns = [r[0] for r in conn.execute(f'DESCRIBE "{table}"').fetchall()]
        return generic_families(
            columns,
            levels,
            schema.name_field,
            schema.code_field,
            reserved={"fid", "geom", "geometry", depth_column},
        )
    if level_columns is None or not any(
        cols.group_by for cols in level_columns.values()
    ):
        return {}
    return group_families_by_level(conn, table, level_columns) or fallback_families(
        level_columns, levels
    )


def main(  # noqa: C901, PLR0912, PLR0913, PLR0915
    conn: DuckDBPyConnection,
    name: str,
    levels: list[int],
    schema: TargetSchema | None,
    depth_column: str,
    *,
    min_level: int | None = None,
    keep_units: bool = False,
) -> None:
    """Dissolve `{name}_01` per level and union its label points into `{name}_02`.

    A None `schema` triggers structural auto-detection of each level's columns.
    A row whose input depth_column is below n gets no level-n point.
    """
    table_in = f"{name}_01"
    depths = f"{name}_02_depth"
    columns = [row[0] for row in conn.execute(f'DESCRIBE "{table_in}"').fetchall()]
    has_depth = depth_column in columns
    if has_depth:
        logger.warning(
            "replacing input column %r with each unit's own depth", depth_column
        )
        conn.execute(f"""--sql
            CREATE OR REPLACE TABLE "{depths}" AS
            SELECT fid, TRY_CAST("{depth_column}" AS INTEGER) AS depth
            FROM "{table_in}"
        """)
        conn.execute(f'ALTER TABLE "{table_in}" DROP "{depth_column}"')
    else:
        logger.info(
            "no input column %r: units filled down from a coarser level get points too",
            depth_column,
        )

    level_columns: dict[int, LevelColumns] | None = None
    if schema is None:
        level_columns = detect_levels_with_root(conn, table_in)
    families = _identity_families(
        conn, table_in, schema, level_columns, levels, depth_column=depth_column
    )

    codes = (
        dict(
            zip(
                levels,
                level_code_columns(level_columns, families, levels),
                strict=True,
            )
        )
        if level_columns is not None
        else {}
    )

    columns = [r[0] for r in conn.execute(f'DESCRIBE "{table_in}"').fetchall()]
    selected = [lvl for lvl in levels if min_level is None or lvl >= min_level]
    if not selected:
        msg = f"no admin level at or above min_level {min_level}"
        raise ValueError(msg)
    point_tables = []
    units = f"{name}_02_units"
    if keep_units:
        conn.execute(f"""--sql
            CREATE OR REPLACE TABLE "{units}" (
                level INTEGER, fid BIGINT, geom GEOMETRY, radius DOUBLE
            )
        """)
    code_names = set()
    for n in selected:
        group_by, own = _level_group_by(schema, level_columns, n, families)
        if schema is None and group_by:
            verify_functional_cluster(conn, table_in, group_by[0], group_by)

        source = table_in
        if has_depth:
            # A unit filled down from a coarser level is labelled there only.
            source = f"{name}_02_src{n}"
            conn.execute(f"""--sql
                CREATE OR REPLACE VIEW "{source}" AS
                SELECT * FROM "{table_in}" WHERE fid IN (
                    SELECT fid FROM "{depths}" WHERE depth IS NULL OR depth >= {n}
                )
            """)
            if not conn.execute(f'SELECT 1 FROM "{source}" LIMIT 1').fetchall():
                logger.info("level %d has no units of its own, writing no points", n)
                conn.execute(f'DROP VIEW IF EXISTS "{source}"')
                continue

        # Points carry only their own level's identity; metadata stays on polygons.
        keep = {*group_by, *own, "fid", "geom"}
        dissolved = f"{name}_02_tmp{n}"
        dissolve_stage.main(
            conn,
            source,
            dissolved,
            group_by=group_by,
            exclude=[c for c in columns if c not in keep],
            target_schema=schema,
        )
        _check_row_count(conn, dissolved, source, group_by)
        if source != table_in:
            conn.execute(f'DROP VIEW IF EXISTS "{source}"')

        dissolved_columns = {
            r[0] for r in conn.execute(f'DESCRIBE "{dissolved}"').fetchall()
        }
        code = group_by[0] if group_by else codes.get(n)
        renames = level_family_names(families, n, code)
        check_generic_names(
            [(col, renames.get(col, col)) for col in own if col in dissolved_columns],
            reserved={"fid", "geom", "geometry", depth_column},
        )
        identity_sql = "".join(
            f', "{col}" AS "{renames.get(col, col)}"'
            for col in own
            if col in dissolved_columns
        )

        if code in renames or code in dissolved_columns:
            code_names.add(renames.get(code, code))
        points = f"{name}_02_pts{n}"
        conn.execute(f"""--sql
            CREATE OR REPLACE TABLE "{points}" AS
            SELECT fid{identity_sql}, {n} AS "{depth_column}",
                   (ST_MaximumInscribedCircle(geom)).center AS geom
            FROM "{dissolved}"
        """)
        _check_covers(conn, dissolved, points)
        if keep_units:
            conn.execute(f"""--sql
                INSERT INTO "{units}"
                SELECT {n}, fid, geom, (ST_MaximumInscribedCircle(geom)).radius
                FROM "{dissolved}"
            """)
        conn.execute(f'DROP TABLE IF EXISTS "{dissolved}"')
        point_tables.append(points)

    if not point_tables:
        msg = "no units at or above any selected level"
        raise ValueError(msg)
    union_sql = " UNION ALL BY NAME ".join(f'SELECT * FROM "{t}"' for t in point_tables)
    conn.execute(f'CREATE OR REPLACE TABLE "{name}_02" AS {union_sql}')
    # The reference step reads the points' code column name from here.
    comment = code_names.pop() if len(code_names) == 1 else ""
    quoted = comment.replace("'", "''")
    conn.execute(f"COMMENT ON TABLE \"{name}_02\" IS '{quoted}'")
    for t in point_tables:
        conn.execute(f'DROP TABLE IF EXISTS "{t}"')
    conn.execute(f'DROP TABLE IF EXISTS "{depths}"')
