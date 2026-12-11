"""Validates topology and exports each detected level's dissolved output."""

from dataclasses import dataclass
from logging import getLogger
from pathlib import Path

from duckdb import DuckDBPyConnection

from topo_tools.core.admin_columns import output_renames
from topo_tools.core.coverage import (
    empty_issues_sql,
    finalize_geometry,
    gap_issues_sql,
)
from topo_tools.core.io import export_geometry_table, export_issues_table

logger = getLogger(__name__)


@dataclass(frozen=True)
class LevelOutput:
    """One level's resolved source table and output destinations.

    A None `dest` means this level is skipped entirely (the finest level,
    when its computed path resolves to the same file as the input).
    """

    level: int
    table: str
    dest: Path | None
    issues_dest: Path | None
    key_columns: tuple[str, ...] = ()


def _stamp_depth(
    conn: DuckDBPyConnection, item: LevelOutput, depth_column: str
) -> None:
    """Set depth_column to each unit's own depth capped at the level, n if absent."""
    columns = [r[0] for r in conn.execute(f'DESCRIBE "{item.table}"').fetchall()]
    n = item.level
    if depth_column in columns:
        depth = f'TRY_CAST("{depth_column}" AS INTEGER)'
        select = f'* REPLACE (least(coalesce({depth}, {n}), {n}) AS "{depth_column}")'
    else:
        select = f'*, {n} AS "{depth_column}"'
    conn.execute(
        f'CREATE OR REPLACE TABLE "{item.table}" AS SELECT {select} FROM "{item.table}"'
    )


def _export_one(  # noqa: PLR0913
    conn: DuckDBPyConnection,
    name: str,
    item: LevelOutput,
    renames: dict[str, str] | None,
    *,
    depth_column: str,
    check_topology: bool,
) -> None:
    _stamp_depth(conn, item, depth_column)
    issues_table = f"{name}_03_{item.level}"
    invalid_table = f"{issues_table}_invalid"
    if check_topology:
        finalize_geometry(
            conn,
            item.table,
            validate="coverage",
            label_columns=item.key_columns,
            gaps_table=f"{issues_table}_tmp1",
        )
        parts = [gap_issues_sql(conn, item.table, gaps_table=f"{issues_table}_tmp1")]
    else:
        # Gaps need a union, which fails on unmatched edges, like edge-mosaic's.
        finalize_geometry(
            conn,
            item.table,
            validate="issues",
            issues_table=invalid_table,
            label_columns=item.key_columns,
        )
        parts = [f'SELECT * FROM "{invalid_table}"']
    if item.table == f"{name}_01":
        parts.append(f'SELECT * FROM "{name}_01_micro"')
    if empty := empty_issues_sql(conn, item.table):
        parts.append(empty)
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{issues_table}" AS
        {" UNION ALL BY NAME ".join(parts)}
    """)
    remaining = conn.execute(f"""--sql
        SELECT COUNT(*) FROM "{issues_table}" WHERE kind = 'gap'
    """).fetchall()[0][0]
    if remaining:
        logger.warning(
            "package-polygons: %d gap(s) wider than the noise floor remain in "
            "level %d's output (may be a legitimate unfilled gap, not a "
            "defect), see the issues file",
            remaining,
            item.level,
        )

    columns = [r[0] for r in conn.execute(f'DESCRIBE "{item.table}"').fetchall()]
    export_geometry_table(
        conn,
        item.table,
        item.dest,
        renames=output_renames(columns, renames) if renames else None,
    )
    export_issues_table(conn, issues_table, item.issues_dest)
    conn.execute(f'DROP TABLE IF EXISTS "{issues_table}"')
    conn.execute(f'DROP TABLE IF EXISTS "{issues_table}_tmp1"')
    conn.execute(f'DROP TABLE IF EXISTS "{invalid_table}"')


def main(  # noqa: PLR0913
    conn: DuckDBPyConnection,
    name: str,
    items: list[LevelOutput],
    *,
    renames: dict[str, str] | None = None,
    depth_column: str = "level",
    check_topology: bool = True,
    debug: bool = False,
) -> None:
    """Export every level with a non-None dest; drop intermediates unless debug."""
    for item in items:
        if item.dest is not None:
            _export_one(
                conn,
                name,
                item,
                renames,
                depth_column=depth_column,
                check_topology=check_topology,
            )

    if not debug:
        for item in items:
            if item.table != f"{name}_01":
                conn.execute(f'DROP TABLE IF EXISTS "{item.table}"')
        conn.execute(f'DROP TABLE IF EXISTS "{name}_01"')
        conn.execute(f'DROP TABLE IF EXISTS "{name}_01_micro"')
        for item in items:
            conn.execute(f'DROP TABLE IF EXISTS "{item.table}_empty"')
