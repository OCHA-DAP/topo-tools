"""Validates topology, or reports invalid edges, and exports the mosaicked output."""

from logging import getLogger
from pathlib import Path

from duckdb import DuckDBPyConnection

from topo_tools.core.coverage import (
    assign_issue_rows_sql,
    empty_issues_sql,
    finalize_geometry,
    merge_micro_polygons,
    micro_issues_sql,
    not_restored_sql,
    restored_issues_sql,
    short_source_file_sql,
    uncovered_overlay_issues_sql,
)
from topo_tools.core.edge_mosaic._02_clean import coverage_rows_sql
from topo_tools.core.io import export_geometry_table, export_issues_table

logger = getLogger(__name__)

_ISSUE_COLUMNS = """
    NULL::DOUBLE AS area_m2, NULL::DOUBLE AS max_width_m,
    NULL::DOUBLE AS thinness_ratio, NULL::DOUBLE AS near_length_m,
    NULL::BIGINT AS unit_b,
    NULL::DOUBLE AS unit_a_area_change_m2, NULL::DOUBLE AS unit_b_area_change_m2,
    NULL::DOUBLE AS filled_area_m2, FALSE AS fixed
"""


def _build_issues(  # noqa: PLR0913
    conn: DuckDBPyConnection,
    name: str,
    *,
    code_join: bool = False,
    passthrough: bool = False,
    fill_gaps: bool = False,
    clean: bool = True,
) -> None:
    """Build `{name}_04`: unassigned inputs, gap-fill rows, gaps or invalid edges."""
    table = f"{name}_03"
    short_source_file = short_source_file_sql("source_file")
    parts = [
        f"""
        SELECT 'clip-empty-' || fid AS key, 'clip-empty' AS kind,
               fid AS unit_a, overlay_fid,
               'clip intersection with its overlay polygon was empty' AS reason,
               {_ISSUE_COLUMNS}, {short_source_file} AS source_file, geom
        FROM "{name}_03_dropped"
        """,
        f"""SELECT * REPLACE ({short_source_file} AS source_file)
        FROM "{name}_03_detached"
        """,
    ]
    if not clean:
        parts.append(f'SELECT * FROM "{name}_03_invalid"')
    if passthrough:
        parts.append(f"""
        SELECT 'passthrough-' || fid AS key, 'passthrough' AS kind,
               fid AS unit_a, NULL::BIGINT AS overlay_fid,
               NULL::VARCHAR AS reason, {_ISSUE_COLUMNS},
               {short_source_file} AS source_file, geom
        FROM "{name}_input_01"
        WHERE fid IN (SELECT input_fid FROM "{name}_02_unassigned")
        """)
    else:
        parts.append(f"""
        SELECT 'unassigned-' || input_fid AS key, 'unassigned' AS kind,
               input_fid AS unit_a, NULL::BIGINT AS overlay_fid,
               NULL::VARCHAR AS reason, {_ISSUE_COLUMNS},
               {short_source_file} AS source_file, geom
        FROM "{name}_02_unassigned"
        WHERE {not_restored_sql(conn, table, "input_fid")}
        """)
    if fill_gaps:
        parts.append(f"""
        SELECT 'gap-fill-' || overlay_fid AS key, 'gap-fill' AS kind,
               NULL::BIGINT AS unit_a, overlay_fid,
               'overlay polygon had no matched input polygons; '
               || 'kept unclipped in the output' AS reason,
               {_ISSUE_COLUMNS}, NULL::VARCHAR AS source_file, geom
        FROM "{table}"
        WHERE overlay_fid IS NOT NULL
        """)
    parts.append(
        uncovered_overlay_issues_sql(
            conn, table, f"{name}_overlay_01", f"{name}_03_cover"
        )
    )
    if micro := micro_issues_sql(conn, table, source_file_expr=short_source_file):
        parts.append(micro)
    if empty := empty_issues_sql(conn, table, source_file_expr=short_source_file):
        parts.append(empty)
    if restored := restored_issues_sql(conn, table, source_file_expr=short_source_file):
        parts.append(restored)
    if code_join:
        parts.append(
            assign_issue_rows_sql(
                name, source_file_expr=short_source_file_sql("c.source_file")
            )
        )
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{name}_04" AS
        {" UNION ALL BY NAME ".join(parts)}
    """)


def main(  # noqa: PLR0913
    conn: DuckDBPyConnection,
    name: str,
    dest: Path,
    issues_dest: Path,
    *,
    code_join: bool = False,
    passthrough: bool = False,
    fill_gaps: bool = False,
    passthrough_fids: str | None = None,
    clean: bool = True,
    debug: bool = False,
) -> None:
    """Output the mosaicked layer + issues report to dest/issues_dest.

    `passthrough_fids` selects passthrough rows' fids, default the unassigned inputs.
    """
    table = f"{name}_03"
    where = coverage_rows_sql(
        name, passthrough=passthrough, passthrough_fids=passthrough_fids
    )
    if clean:
        finalize_geometry(conn, table, validate="coverage", where=where)
    else:
        logger.warning("mosaic: output is not coverage-cleaned, seams may remain")
        merge_micro_polygons(conn, table, table, issues_table=f"{table}_micro")
        finalize_geometry(
            conn,
            table,
            validate="issues",
            where=where,
            issues_table=f"{name}_03_invalid",
        )

    _build_issues(
        conn,
        name,
        code_join=code_join,
        passthrough=passthrough,
        fill_gaps=fill_gaps,
        clean=clean,
    )

    conn.execute(f"""--sql
        CREATE OR REPLACE TEMP VIEW "{name}_03_export" AS
        SELECT COLUMNS(lambda c: c NOT IN ('source_file', 'overlay_fid'))
        FROM "{name}_03"
    """)
    export_geometry_table(conn, f"{name}_03_export", dest)
    export_issues_table(conn, f"{name}_04", issues_dest)

    if not debug:
        conn.execute(f'DROP VIEW IF EXISTS "{name}_03_export"')
        conn.execute(f'DROP VIEW IF EXISTS "{table}_coverage"')
        conn.execute(f'DROP TABLE IF EXISTS "{name}_input_01"')
        conn.execute(f'DROP TABLE IF EXISTS "{name}_overlay_01"')
        conn.execute(f'DROP TABLE IF EXISTS "{name}_02_pairs"')
        conn.execute(f'DROP TABLE IF EXISTS "{name}_02_assign"')
        conn.execute(f'DROP TABLE IF EXISTS "{name}_02_unassigned"')
        conn.execute(f'DROP TABLE IF EXISTS "{name}_03_dropped"')
        conn.execute(f'DROP TABLE IF EXISTS "{name}_03_restored"')
        conn.execute(f'DROP TABLE IF EXISTS "{name}_03_detached"')
        conn.execute(f'DROP TABLE IF EXISTS "{name}_03_cover"')
        conn.execute(f'DROP TABLE IF EXISTS "{name}_03"')
        conn.execute(f'DROP TABLE IF EXISTS "{name}_03_micro"')
        conn.execute(f'DROP TABLE IF EXISTS "{name}_03_empty"')
        conn.execute(f'DROP TABLE IF EXISTS "{name}_03_invalid"')
        conn.execute(f'DROP TABLE IF EXISTS "{name}_04"')
