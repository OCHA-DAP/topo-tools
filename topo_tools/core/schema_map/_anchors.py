"""Naming anchors shared by every level's columns, and per-level attribute columns."""

from duckdb import DuckDBPyConnection

from topo_tools.core.duckdb_utils import quote_identifier

_MIN_LEVELS_TO_DIFF = 2


def _common_prefix(strings: list[str]) -> str:
    """Return the characters every string shares at the start."""
    if not strings:
        return ""
    lo, hi = min(strings), max(strings)
    for i, ch in enumerate(lo):
        if ch != hi[i]:
            return lo[:i]
    return lo


def _common_prefix_suffix(names: list[str]) -> tuple[str, str]:
    """Return the run every name shares at the start, then at the end."""
    prefix = _common_prefix(names)
    remainders = [n[len(prefix) :] for n in names]
    suffix = _common_prefix([r[::-1] for r in remainders])[::-1]
    return prefix, suffix


def _level_anchors(code_columns: dict[int, str]) -> dict[int, tuple[str, str, str]]:
    """Each level's own (prefix, anchor, suffix) split, diffed against every other."""
    if len(code_columns) < _MIN_LEVELS_TO_DIFF:
        return {}
    prefix, suffix = _common_prefix_suffix(list(code_columns.values()))
    anchors: dict[int, tuple[str, str, str]] = {}
    for level, name in code_columns.items():
        anchor = name[len(prefix) : len(name) - len(suffix)]
        if anchor:
            anchors[level] = (prefix, anchor, suffix)
    return anchors


def is_level_identity_column(name: str, prefix: str, anchor: str, suffix: str) -> bool:
    """Check name carries this level's own naming anchor, as a prefix or a suffix."""
    return name.startswith(prefix + anchor) or name.endswith(anchor + suffix)


def _strip_anchor(column: str, prefix: str, anchor: str, suffix: str) -> str:
    """Remove a level's own anchor from column, leaving its shared naming kind."""
    if column.startswith(prefix + anchor):
        return column[len(prefix) + len(anchor) :]
    return column[: len(column) - len(anchor) - len(suffix)]


def _shared_length(names: list[str]) -> int:
    prefix, suffix = _common_prefix_suffix(names)
    return len(prefix) + len(suffix)


def _anchor_columns(
    group_by_by_level: dict[int, list[str]], codes: dict[int, str]
) -> dict[int, str]:
    """Each level's column to diff naming anchors on, sharing the most text."""
    if len(codes) < _MIN_LEVELS_TO_DIFF:
        return codes
    best, best_length = codes, _shared_length(list(codes.values()))
    reference_level = min(group_by_by_level, key=lambda k: len(group_by_by_level[k]))
    for reference in group_by_by_level[reference_level]:
        picked = {
            level: max(cols, key=lambda c, r=reference: _shared_length([r, c]))
            for level, cols in group_by_by_level.items()
        }
        picked[reference_level] = reference
        if (length := _shared_length(list(picked.values()))) > best_length:
            best, best_length = picked, length
    return best


def _is_functionally_dependent(
    conn: DuckDBPyConnection, table: str, canonical_column: str, column: str
) -> bool:
    """Check column takes at most one non-null value per canonical_column group."""
    canonical_id = quote_identifier(canonical_column)
    other_id = quote_identifier(column)
    variants = conn.execute(f"""--sql
        SELECT MAX(variant_count) FROM (
            SELECT COUNT(DISTINCT {other_id}) FILTER (WHERE {other_id} IS NOT NULL)
                AS variant_count
            FROM {quote_identifier(table)}
            WHERE {canonical_id} IS NOT NULL
            GROUP BY {canonical_id}
        )
    """).fetchone()[0]
    return variants is None or variants <= 1


def _attribute_kind(column: str, prefix: str, anchor: str, suffix: str) -> str:
    """Column without its level anchor, keeping a suffix the levels share."""
    if column.startswith(prefix + anchor):
        return column[len(prefix) + len(anchor) :]
    return column[: len(column) - len(anchor) - len(suffix)] + suffix


def level_attribute_columns(
    conn: DuckDBPyConnection,
    table: str,
    level_columns: dict[int, list[str]],
    codes: dict[int, str],
    candidates: list[str],
) -> dict[str, tuple[int, str]]:
    """Map each candidate with a level's anchor, one value per unit, to level, kind."""
    anchors = _level_anchors(_anchor_columns(level_columns, codes))
    # Longest anchor first, so `adm1` never claims an `adm10` column.
    ordered = sorted(anchors.items(), key=lambda item: -len(item[1][1]))
    found: dict[str, tuple[int, str]] = {}
    for column in candidates:
        for level, (prefix, anchor, suffix) in ordered:
            if is_level_identity_column(
                column, prefix, anchor, suffix
            ) and _is_functionally_dependent(conn, table, codes[level], column):
                found[column] = (level, _attribute_kind(column, prefix, anchor, suffix))
                break
    return found
