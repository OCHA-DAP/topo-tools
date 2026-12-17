"""Restores dropped input polygons that no overlay polygon touches, as they were."""

from logging import getLogger

from duckdb import DuckDBPyConnection

from topo_tools.core.duckdb_utils import subdivide_sql

logger = getLogger(__name__)


def restore_dropped(
    conn: DuckDBPyConnection,
    table_out: str,
    original_table: str,
    overlay_source: str,
    unassigned: str | None = None,
) -> None:
    """Move each dropped or unassigned fid touching no overlay polygon into table_out.

    Candidates are `{table_out}_dropped`'s fids plus `unassigned`'s input_fids; the
    restored rows, with their original geometry, are kept in `{table_out}_restored`.
    """
    restored = f"{table_out}_restored"
    candidates = f'SELECT fid FROM "{table_out}_dropped"'
    if unassigned:
        candidates += f' UNION SELECT input_fid FROM "{unassigned}"'
    conn.execute(f"""--sql
        CREATE OR REPLACE TABLE "{restored}" AS
        WITH candidates AS (
            SELECT * FROM "{original_table}" WHERE fid IN ({candidates})
        ),
        pieces AS (
            SELECT UNNEST({subdivide_sql("geom")}) AS geom FROM {overlay_source}
        ),
        touched AS (
            SELECT DISTINCT c.fid
            FROM candidates c JOIN pieces p ON ST_Intersects(c.geom, p.geom)
        )
        SELECT * FROM candidates WHERE fid NOT IN (SELECT fid FROM touched)
    """)
    count = conn.execute(f'SELECT count(*) FROM "{restored}"').fetchall()[0][0]
    if not count:
        return
    out_columns = {r[0] for r in conn.execute(f'DESCRIBE "{table_out}"').fetchall()}
    columns = [
        r[0]
        for r in conn.execute(f'DESCRIBE "{restored}"').fetchall()
        if r[0] in out_columns
    ]
    conn.execute(f"""--sql
        INSERT INTO "{table_out}" BY NAME
        SELECT {", ".join(f'"{c}"' for c in columns)} FROM "{restored}"
    """)
    conn.execute(f"""--sql
        DELETE FROM "{table_out}_dropped" WHERE fid IN (SELECT fid FROM "{restored}")
    """)
    if unassigned:
        conn.execute(f"""--sql
            DELETE FROM "{unassigned}"
            WHERE input_fid IN (SELECT fid FROM "{restored}")
        """)
    logger.warning(
        "%d input polygon(s) touching no overlay polygon kept as they were", count
    )
