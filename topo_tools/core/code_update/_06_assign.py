"""Applies the changelog-driven retention policy, one level at a time, ascending."""

from dataclasses import dataclass

from duckdb import DuckDBPyConnection

from topo_tools.core.change._03_classify import round_down
from topo_tools.core.code import (
    CodeFormat,
    assign_new_codes,
    cascade_sort_keys,
    name_columns,
    rewrite_child_code,
)
from topo_tools.core.code_update._02_levels import SideLevels

_RETAIN_CLASSES = {"unchanged", "renamed"}
_SINGLE_PREDECESSOR_CLASSES = {"modified", "relocated"}
_RETIRE_ONLY_CLASSES = {"merge", "complex"}

_REASONS = {
    ("unchanged", "retained"): "geometry and identity unchanged, code retained",
    ("renamed", "retained"): "name changed, geometry unchanged, code retained",
    (
        "modified",
        "retained",
    ): "geometry modified, code retained (lenient: codes without a delimiter)",
    ("removed", "retired"): "no NEW counterpart, code retired",
    ("merge", "retired"): "merged into another unit, code retired",
    ("complex", "retired"): "involved in a complex N:M change, code retired",
    ("created", "new"): "new unit, no OLD counterpart",
    ("modified", "new"): "geometry modified past threshold, new code assigned",
    (
        "relocated",
        "new",
    ): "unit relocated, new code assigned under its re-derived parent",
    ("split", "new"): "split from predecessor, new code assigned",
    ("merge", "new"): "formed by merging OLD units, new code assigned",
    ("complex", "new"): "formed by a complex N:M change, new code assigned",
}
_ROOT_CODED_REASON = "level 1 code repeated the root code, numbered code assigned"
_COLLIDED_REASON = (
    "moved under a new parent where its code is already taken, new code assigned"
)


@dataclass
class ChangeRow:
    """One changelog row: an old/new code pair, or a one-sided created/removed row."""

    level: int
    old_code: str | None
    old_name: str | None
    new_code: str | None
    new_name: str | None
    relationship_class: str
    cluster_id: int
    match_method: str | None
    similarity: float | None
    code_outcome: str
    reason: str
    predecessor_code: str | None
    b_fid: int | None


def _fetch_dict(
    conn: DuckDBPyConnection, table: str, key_col: str, val_col: str
) -> dict:
    rows = conn.execute(f'SELECT "{key_col}", "{val_col}" FROM "{table}"').fetchall()
    return dict(rows)


def _parent_codes(
    conn: DuckDBPyConnection, table: str, side: SideLevels, prev_level: int | None
) -> dict:
    """Each unit's parent code, or {} when dissolve dropped the parent column."""
    return {
        fid: code
        for fid, (code, _) in _identities(conn, table, side, prev_level).items()
    }


def _identities(
    conn: DuckDBPyConnection, table: str, side: SideLevels, level: int | None
) -> dict[int, tuple]:
    """Each unit's (code, name) at level, or {} when dissolve dropped a column."""
    # Dissolve drops a coarser level's columns when one code sits under several parents.
    columns = {r[0] for r in conn.execute(f'DESCRIBE "{table}"').fetchall()}
    if level is None or side.columns[level] not in columns:
        return {}
    name = side.names[level] if side.names[level] in columns else None
    rows = conn.execute(f"""--sql
        SELECT fid, "{side.columns[level]}", {f'"{name}"' if name else "NULL"}
        FROM "{table}"
    """).fetchall()
    return {fid: (code, unit_name) for fid, code, unit_name in rows}


def _subdivided_codes(
    conn: DuckDBPyConnection, table: str, side: SideLevels, level: int
) -> set:
    """Level codes with a next-level unit that isn't a filled-down copy of them."""
    if level + 1 not in side.columns:
        return set()
    code, child = side.columns[level], side.columns[level + 1]
    differs = f'"{child}" IS DISTINCT FROM "{code}"'
    name, child_name = side.names.get(level), side.names.get(level + 1)
    if name and child_name:
        differs += f' OR "{child_name}" IS DISTINCT FROM "{name}"'
    rows = conn.execute(f"""--sql
        SELECT DISTINCT "{code}" FROM "{table}"
        WHERE "{child}" IS NOT NULL AND ({differs})
    """).fetchall()
    return {r[0] for r in rows}


def _reduce_match_methods(
    pairs: list[tuple[int, int]], lookup: dict[tuple[int, int], str]
) -> str | None:
    """Collapse every linked pair's own match_method to one value, joined if mixed."""
    methods = {lookup[p] for p in pairs if p in lookup}
    return "+".join(sorted(methods)) if methods else None


def _best_similarity(
    pairs: list[tuple[int, int]], lookup: dict[tuple[int, int], float]
) -> float | None:
    """Return the highest IoU among the linked pairs, rounded down, or None."""
    found = [lookup[p] for p in pairs if lookup.get(p) is not None]
    return round_down(max(found)) if found else None


def _collisions(
    rewritten: dict[int, str], original: dict[int, str], old_codes: set[str]
) -> set[int]:
    """Return clusters whose rewritten code repeats an OLD code or another rewrite."""
    taken = {code for code in rewritten.values() if code in old_codes}
    collided: set[int] = set()
    for key in sorted(rewritten, key=lambda k: rewritten[k]):
        if rewritten[key] == original[key]:
            continue
        if rewritten[key] in taken:
            collided.add(key)
        else:
            taken.add(rewritten[key])
    return collided


def _add_sort_keys(
    conn: DuckDBPyConnection, staging: str, dissolved: str, n: int, side: SideLevels
) -> list[str]:
    """Add code_val and the sort cascade from each new unit's NEW row; return keys."""
    columns = [r[0] for r in conn.execute(f'DESCRIBE "{dissolved}"').fetchall()]
    names = name_columns(columns, side.names[n])
    keys = cascade_sort_keys(f'd."{side.columns[n]}"', [f'd."{c}"' for c in names])
    key_items = "".join(f", {sql} AS {alias}" for alias, sql in keys.items())
    conn.execute(f"""--sql
        CREATE OR REPLACE TEMP TABLE "{staging}" AS
        SELECT s.*, s.fid_key AS code_val{key_items}
        FROM "{staging}" s LEFT JOIN "{dissolved}" d ON d.fid = s.b_fid
    """)
    return [*keys, "fid_key"]


def main(  # noqa: C901, PLR0913, PLR0915
    conn: DuckDBPyConnection,
    name: str,
    n: int,
    prev_level: int | None,
    *,
    side_a: SideLevels,
    side_b: SideLevels,
    fmt: CodeFormat,
    new_code_by_fid: dict[int, dict[int, str]],
    changelog: list[ChangeRow],
) -> None:
    """Apply the retention policy for level n; mutates new_code_by_fid/changelog."""
    code_col_a = side_a.columns[n]
    old_code_by_fid = _fetch_dict(conn, f"{name}_dsl_{n}_a", "fid", code_col_a)
    old_name_by_fid = (
        _fetch_dict(conn, f"{name}_dsl_{n}_a", "fid", side_a.names[n])
        if side_a.names[n]
        else {}
    )
    new_name_by_fid = (
        _fetch_dict(conn, f"{name}_dsl_{n}_b", "fid", side_b.names[n])
        if side_b.names[n]
        else {}
    )
    child_to_parent_fid = (
        _fetch_dict(conn, f"{name}_reparent_{n}_02_assign", "input_fid", "overlay_fid")
        if prev_level is not None
        else {}
    )

    def new_parent_code(
        b_fid: int,
        n: int = n,
        prev_level: int | None = prev_level,
        child_to_parent_fid: dict = child_to_parent_fid,
    ) -> str:
        if prev_level is None:
            return fmt.root_code
        parent_fid = child_to_parent_fid.get(b_fid)
        if parent_fid is None:
            msg = f"level {n}: no re-derived parent for new fid {b_fid}"
            raise ValueError(msg)
        return new_code_by_fid[prev_level][parent_fid]

    pair_rows = conn.execute(f"""--sql
        SELECT a_fid, b_fid, match_method, iou FROM "{name}_chg_{n}_03a"
    """).fetchall()
    pair_method = {(a, b): method for a, b, method, _ in pair_rows}
    pair_iou = {(a, b): iou for a, b, _, iou in pair_rows}

    b_rows = conn.execute(f"""--sql
        SELECT side, fid, cluster_id, relationship_class
        FROM "{name}_chg_{n}_03b"
    """).fetchall()
    clusters: dict[int, dict] = {}
    for side, fid, cluster_id, relationship_class in b_rows:
        c = clusters.setdefault(
            cluster_id, {"a": [], "b": [], "class": relationship_class}
        )
        c["a" if side == "a" else "b"].append(fid)

    # Codes without a delimiter (ISO2-style) are lenient: a 1:1 match keeps its code.
    retain_classes = _RETAIN_CLASSES | ({"modified"} if fmt.delimiter == "" else set())
    retained_codes: list[str] = []
    new_batch: list[tuple[str, str]] = []
    new_batch_meta: dict[str, dict] = {}
    level_new_codes: dict[int, str] = {}

    old_codes = {c for c in old_code_by_fid.values() if c is not None}
    old_parent_by_fid = _parent_codes(conn, f"{name}_dsl_{n}_a", side_a, prev_level)
    new_parent_by_fid = _identities(conn, f"{name}_dsl_{n}_b", side_b, prev_level)
    new_own_by_fid = _identities(conn, f"{name}_dsl_{n}_b", side_b, n)

    def retained_code(a_fid: int, b_fid: int) -> str:
        old_code, parent = old_code_by_fid[a_fid], new_parent_code(b_fid)
        # An undivided unit repeats its parent's code (the root's at level 1).
        if old_code == old_parent_by_fid.get(a_fid) or (
            prev_level is None and old_code == fmt.root_code
        ):
            return parent
        return rewrite_child_code(old_code, parent, fmt)

    # A level 1 code repeating the root (XAP for admin0 XAP) gets a numbered one
    # once its NEW unit is subdivided.
    subdivided = _subdivided_codes(conn, f"{name}_b_01", side_b, n)
    root_coded = {
        cluster_id
        for cluster_id, c in clusters.items()
        if prev_level is None
        and c["a"]
        and c["b"]
        and old_code_by_fid[c["a"][0]] == fmt.root_code
        and new_own_by_fid.get(c["b"][0], (None,))[0] in subdivided
    }
    # A code kept as-is wins; a rewritten one that repeats any OLD code or an
    # earlier rewrite (a unit moved under a new parent) gets a new code.
    rewritten = {
        cluster_id: retained_code(c["a"][0], c["b"][0])
        for cluster_id, c in clusters.items()
        if c["class"] in retain_classes and cluster_id not in root_coded
    }
    collided = _collisions(
        rewritten,
        {k: old_code_by_fid[clusters[k]["a"][0]] for k in rewritten},
        old_codes,
    ) | {k for k in root_coded if clusters[k]["class"] in retain_classes}

    for cluster_id, c in clusters.items():
        rel, a_fids, b_fids = c["class"], c["a"], c["b"]

        if rel in retain_classes and cluster_id not in collided:
            a_fid, b_fid = a_fids[0], b_fids[0]
            old_code = old_code_by_fid[a_fid]
            new_code = rewritten[cluster_id]
            level_new_codes[b_fid] = new_code
            retained_codes.append(new_code)
            changelog.append(
                ChangeRow(
                    level=n,
                    old_code=old_code,
                    old_name=old_name_by_fid.get(a_fid),
                    new_code=new_code,
                    new_name=new_name_by_fid.get(b_fid),
                    relationship_class=rel,
                    cluster_id=cluster_id,
                    match_method=pair_method.get((a_fid, b_fid)),
                    similarity=_best_similarity([(a_fid, b_fid)], pair_iou),
                    code_outcome="retained",
                    reason=_REASONS[(rel, "retained")],
                    predecessor_code=None,
                    b_fid=b_fid,
                )
            )
            continue

        if rel == "removed":
            changelog.extend(
                ChangeRow(
                    level=n,
                    old_code=old_code_by_fid[a_fid],
                    old_name=old_name_by_fid.get(a_fid),
                    new_code=None,
                    new_name=None,
                    relationship_class=rel,
                    cluster_id=cluster_id,
                    match_method=None,
                    similarity=None,
                    code_outcome="retired",
                    reason=_REASONS[(rel, "retired")],
                    predecessor_code=None,
                    b_fid=None,
                )
                for a_fid in a_fids
            )
            continue

        if rel in _RETIRE_ONLY_CLASSES:
            changelog.extend(
                ChangeRow(
                    level=n,
                    old_code=old_code_by_fid[a_fid],
                    old_name=old_name_by_fid.get(a_fid),
                    new_code=None,
                    new_name=None,
                    relationship_class=rel,
                    cluster_id=cluster_id,
                    match_method=_reduce_match_methods(
                        [(a_fid, b) for b in b_fids], pair_method
                    ),
                    similarity=_best_similarity([(a_fid, b) for b in b_fids], pair_iou),
                    code_outcome="retired",
                    reason=_REASONS[(rel, "retired")],
                    predecessor_code=None,
                    b_fid=None,
                )
                for a_fid in a_fids
            )
            for b_fid in b_fids:
                fid_key = f"n{n}_{b_fid}"
                new_batch.append((fid_key, new_parent_code(b_fid)))
                new_batch_meta[fid_key] = {
                    "b_fid": b_fid,
                    "old_code": None,
                    "old_name": None,
                    "predecessor": None,
                    "cluster_id": cluster_id,
                    "class": rel,
                    "match_method": _reduce_match_methods(
                        [(a, b_fid) for a in a_fids], pair_method
                    ),
                    "similarity": _best_similarity(
                        [(a, b_fid) for a in a_fids], pair_iou
                    ),
                }
            continue

        if rel == "created":
            b_fid = b_fids[0]
            fid_key = f"n{n}_{b_fid}"
            new_batch.append((fid_key, new_parent_code(b_fid)))
            new_batch_meta[fid_key] = {
                "b_fid": b_fid,
                "old_code": None,
                "old_name": None,
                "predecessor": None,
                "cluster_id": cluster_id,
                "class": rel,
                "match_method": None,
            }
            continue

        if rel in _SINGLE_PREDECESSOR_CLASSES or cluster_id in collided:
            a_fid, b_fid = a_fids[0], b_fids[0]
            old_code = old_code_by_fid[a_fid]
            fid_key = f"n{n}_{b_fid}"
            new_batch.append((fid_key, new_parent_code(b_fid)))
            new_batch_meta[fid_key] = {
                "b_fid": b_fid,
                "old_code": old_code,
                "old_name": old_name_by_fid.get(a_fid),
                "predecessor": old_code,
                "cluster_id": cluster_id,
                "class": rel,
                "match_method": pair_method.get((a_fid, b_fid)),
                "similarity": _best_similarity([(a_fid, b_fid)], pair_iou),
                "reason": (
                    _ROOT_CODED_REASON
                    if cluster_id in root_coded
                    else _COLLIDED_REASON
                    if cluster_id in collided
                    else None
                ),
            }
            continue

        if rel == "split":
            a_fid = a_fids[0]
            old_code = old_code_by_fid[a_fid]
            for b_fid in b_fids:
                fid_key = f"n{n}_{b_fid}"
                new_batch.append((fid_key, new_parent_code(b_fid)))
                new_batch_meta[fid_key] = {
                    "b_fid": b_fid,
                    "old_code": None,
                    "old_name": None,
                    "predecessor": old_code,
                    "cluster_id": cluster_id,
                    "class": rel,
                    "match_method": pair_method.get((a_fid, b_fid)),
                    "similarity": _best_similarity([(a_fid, b_fid)], pair_iou),
                }
            continue

        msg = f"unexpected relationship_class {rel!r}"
        raise ValueError(msg)

    # A filled-down NEW unit repeats its parent's code and name, so takes its code.
    repeated = {
        k: p
        for k, p in new_batch
        if (b := new_batch_meta[k]["b_fid"]) in new_parent_by_fid
        and new_own_by_fid.get(b) == new_parent_by_fid[b]
    }
    new_batch = [(k, p) for k, p in new_batch if k not in repeated]

    assigned: dict[str, str] = dict(repeated)
    if new_batch:
        staging = f"{name}_assign_{n}_new"
        conn.execute(f"""--sql
            CREATE OR REPLACE TEMP TABLE "{staging}" (
                fid_key VARCHAR, b_fid BIGINT, parent_code VARCHAR
            )
        """)
        conn.executemany(
            f'INSERT INTO "{staging}" VALUES (?, ?, ?)',
            [(k, new_batch_meta[k]["b_fid"], p) for k, p in new_batch],
        )
        sort_columns = _add_sort_keys(conn, staging, f"{name}_dsl_{n}_b", n, side_b)
        assign_new_codes(
            conn,
            staging,
            id_column="fid_key",
            parent_column="parent_code",
            sort_columns=sort_columns,
            code_column="code_val",
            fmt=fmt,
            level=n,
            existing_codes=retained_codes
            + [c for c in old_code_by_fid.values() if c is not None],
        )
        assigned.update(
            conn.execute(f'SELECT fid_key, code_val FROM "{staging}"').fetchall()
        )
        conn.execute(f'DROP TABLE IF EXISTS "{staging}"')

    for fid_key, new_code in assigned.items():
        meta = new_batch_meta[fid_key]
        level_new_codes[meta["b_fid"]] = new_code
        changelog.append(
            ChangeRow(
                level=n,
                old_code=meta["old_code"],
                old_name=meta["old_name"],
                new_code=new_code,
                new_name=new_name_by_fid.get(meta["b_fid"]),
                relationship_class=meta["class"],
                cluster_id=meta["cluster_id"],
                match_method=meta["match_method"],
                similarity=meta.get("similarity"),
                code_outcome="new",
                reason=meta.get("reason") or _REASONS[(meta["class"], "new")],
                predecessor_code=meta["predecessor"],
                b_fid=meta["b_fid"],
            )
        )

    new_code_by_fid[n] = level_new_codes
