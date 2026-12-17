"""Clips the whole reassembled table, one subprocess per distinct overlay fid."""

from pathlib import Path

from duckdb import DuckDBPyConnection

from topo_tools.core.clip import build_tiles, restore_dropped
from topo_tools.core.clip import main as clip_main
from topo_tools.core.edge_match._constants import PASSTHROUGH_OVERLAY_FID


def main(  # noqa: PLR0913
    conn: DuckDBPyConnection,
    name: str,
    tmp_dir: Path,
    *,
    threads: int | None = None,
    debug: bool = False,
    passthrough: bool = False,
    restore: str | None = None,
) -> None:
    """Clip every real group's rows to its own overlay_fid's geometry.

    With passthrough=True, the orphan group's rows (PASSTHROUGH_OVERLAY_FID)
    are split out first and unioned back in afterward, unclipped. With `restore`
    naming the full overlay table, dropped rows touching none of it are restored.
    """
    clip_in = f"{name}_03a"
    if passthrough:
        clip_in = f"{name}_03a_real"
        conn.execute(f"""--sql
            CREATE OR REPLACE TABLE "{clip_in}" AS
            SELECT * FROM "{name}_03a" WHERE overlay_fid != {PASSTHROUGH_OVERLAY_FID}
        """)

    tiles = f"{name}_03_tiles"
    conn.execute(f'DROP TABLE IF EXISTS "{tiles}"')
    build_tiles(
        conn, f'"{name}_overlay_01"', f'SELECT overlay_fid FROM "{clip_in}"', tiles
    )
    clip_main(
        conn,
        clip_in,
        f'"{name}_overlay_01"',
        f"{name}_04",
        tmp_dir,
        threads=threads,
        debug=debug,
        original_table=f"{name}_input_01",
        tiles=tiles,
    )

    if restore:
        restore_dropped(
            conn,
            f"{name}_04",
            f"{name}_input_01",
            f'"{restore}"',
            unassigned=None if passthrough else f"{name}_02_unassigned",
        )
        if not conn.execute(f'SELECT count(*) FROM "{name}_04"').fetchall()[0][0]:
            msg = f"match: no group produced any output for {name}"
            raise RuntimeError(msg)

    if passthrough:
        conn.execute(f"""--sql
            CREATE OR REPLACE TABLE "{name}_04" AS
            SELECT * FROM "{name}_04"
            UNION ALL BY NAME
            SELECT * EXCLUDE (overlay_fid) FROM "{name}_03a"
            WHERE overlay_fid = {PASSTHROUGH_OVERLAY_FID}
        """)
        if not debug:
            conn.execute(f'DROP TABLE IF EXISTS "{clip_in}"')

    if not debug:
        conn.execute(f'DROP TABLE IF EXISTS "{name}_03a"')
        conn.execute(f'DROP TABLE IF EXISTS "{tiles}"')
