"""Exports the combined per-level label point output."""

from pathlib import Path

from duckdb import DuckDBPyConnection

from topo_tools.core.coverage import finalize_geometry
from topo_tools.core.io import export_geometry_table


def main(
    conn: DuckDBPyConnection, name: str, table: str, dest: Path, *, debug: bool = False
) -> None:
    """Export table (every level combined) to dest."""
    finalize_geometry(conn, table, validate="none")
    export_geometry_table(conn, table, dest)
    if not debug:
        for t in (f"{name}_03", f"{name}_03_issues", f"{name}_02", f"{name}_01"):
            conn.execute(f'DROP TABLE IF EXISTS "{t}"')
