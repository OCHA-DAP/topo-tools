"""Resolves each level's code and name columns, then lists every unit's names."""

from duckdb import DuckDBPyConnection

from topo_tools.core.name_detect._constants import ATTRIBUTE_MAX_VALUES
from topo_tools.core.schema_map._anchors import level_attribute_columns
from topo_tools.core.schema_map._resolve_levels import Level, resolve_levels


def _ident(column: str) -> str:
    return '"' + column.replace('"', '""') + '"'


def _literal(column: str) -> str:
    return "'" + column.replace("'", "''") + "'"


def _attributes(
    conn: DuckDBPyConnection, table: str, levels: dict[int, Level]
) -> dict[int, list[str]]:
    """Each level's categorical attribute columns (a unit type), in table order."""
    columns = [
        c
        for c, t, *_ in conn.execute(f'DESCRIBE "{table}"').fetchall()
        if not t.startswith("GEOMETRY")
    ]
    own = {c for level in levels.values() for c in (level.code, *level.names)}
    level_columns = {n: [level.code, *level.names] for n, level in levels.items()}
    codes = {n: level.code for n, level in levels.items()}
    candidates = [c for c in columns if c not in own]
    found = level_attribute_columns(conn, table, level_columns, codes, candidates)
    result: dict[int, list[str]] = {}
    for column, (n, _kind) in found.items():
        count, units = conn.execute(
            f"SELECT COUNT(DISTINCT {_ident(column)}), "
            f'COUNT(DISTINCT {_ident(levels[n].code)}) FROM "{table}"'
        ).fetchall()[0]
        # A type repeats across units; an identifier never does.
        if count <= ATTRIBUTE_MAX_VALUES and count < units:
            result.setdefault(n, []).append(column)
    return result


def main(
    conn: DuckDBPyConnection,
    name: str,
    *,
    name_field: str | None = None,
    code_field: str | None = None,
) -> None:
    """Write `{name}_02`: one row per level, name column, unit code, name, type."""
    table = f"{name}_01"
    levels = resolve_levels(conn, table, name_field, code_field)
    attributes = _attributes(conn, table, levels)
    selects = []
    for n, level in sorted(levels.items()):
        parent = levels.get(n - 1)
        parent_sql = f"{_ident(parent.code)}::VARCHAR" if parent else "NULL::VARCHAR"
        # Aggregated, so a value NULL on some of a unit's rows never splits it.
        values = [f"max({_ident(c)})::VARCHAR" for c in attributes.get(n, [])]
        attributes_sql = (
            f"nullif(concat_ws(', ', {', '.join(values)}), '')"
            if values
            else "NULL::VARCHAR"
        )
        for index, column in enumerate(level.names):  # empty for a nameless level
            selects.append(f"""--sql
                SELECT {n} AS level, {_literal(column)} AS name_column,
                       {index} AS name_index, {_literal(level.code)} AS code_column,
                       {_ident(level.code)}::VARCHAR AS code,
                       {parent_sql} AS parent_code,
                       {_ident(column)}::VARCHAR AS name,
                       {attributes_sql} AS attributes, COUNT(*) AS row_count
                FROM "{table}"
                GROUP BY ALL
            """)
    conn.execute(
        f'CREATE OR REPLACE TABLE "{name}_02" AS {" UNION ALL ".join(selects)}'
    )
