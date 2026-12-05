"""Matches admin-hierarchy columns against `{n}`-templated field names, by name only."""

import re

DEFAULT_NAME_FIELD = "adm{n}_name"
DEFAULT_CODE_FIELD = "adm{n}_code"

_NAME, _OTHER, _CODE = 0, 1, 2


def sibling_name(column: str, index: int) -> str:
    """Name column's index-th numbered sibling, `_`-separated after a trailing digit."""
    return f"{column}_{index}" if column[-1:].isdigit() else f"{column}{index}"


def next_free_sibling(column: str, taken: set[str]) -> str:
    """Column's lowest-numbered sibling name not already in taken."""
    n = 1
    while sibling_name(column, n) in taken:
        n += 1
    return sibling_name(column, n)


def field_prefix(template: str) -> str:
    """Return a `{n}`-templated field's prefix, e.g. "adm" from "adm{n}_pcode"."""
    return template.split("{n}", maxsplit=1)[0]


def column_families(
    columns: list[str], levels: list[int], prefix: str
) -> dict[str, dict[int, str]]:
    """Group level columns by suffix, e.g. {"_pcode": {1: "adm1_pcode", ...}}."""
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)(.*)$")
    families: dict[str, dict[int, str]] = {}
    for column in columns:
        match = pattern.match(column)
        if not match:
            continue
        level, suffix = int(match.group(1)), match.group(2)
        if level not in levels:
            continue
        families.setdefault(suffix, {})[level] = column
    return families


def template_families(
    columns: list[str], levels: list[int], name_field: str, code_field: str
) -> dict[str, dict[int, str]]:
    """Group level columns under both templates' prefixes, keyed like "adm{n}_name"."""
    families: dict[str, dict[int, str]] = {}
    for prefix in dict.fromkeys([field_prefix(code_field), field_prefix(name_field)]):
        for suffix, per_level in column_families(columns, levels, prefix).items():
            families[f"{prefix}{{n}}{suffix}"] = per_level
    return families


class ColumnNameError(ValueError):
    """A column family reduces to an empty, reserved or shared output name."""


def check_generic_names(
    names: list[tuple[str, str]], reserved: set[str] = frozenset()
) -> None:
    """Raise ColumnNameError if a (source, generic) name is empty, reserved, shared."""
    taken = {r.lower() for r in reserved}
    for source, name in names:
        if not name or name.lower() in taken:
            msg = f"column family {source!r} reduces to unusable name {name!r}"
            raise ColumnNameError(msg)
        taken.add(name.lower())


def generic_families(
    columns: list[str],
    levels: list[int],
    name_field: str,
    code_field: str,
    *,
    reserved: set[str] = frozenset(),
) -> dict[str, dict[int, str]]:
    """Key template families by their suffix (pcode, name1), else code or name.

    Raises ValueError if a name is empty, reserved, or shared, case-insensitively.
    """
    fallback = {code_field: "code", name_field: "name"}
    named = []
    for key, per_level in template_families(
        columns, levels, name_field, code_field
    ).items():
        name = key.split("{n}", 1)[1].strip("_") or fallback.get(key, "")
        named.append((key, name, per_level))
    check_generic_names([(key, name) for key, name, _ in named], reserved)
    return {name: per_level for _, name, per_level in named}


def _family_pattern(template: str) -> re.Pattern:
    """Match a template's own column and its siblings (`adm2_name1`, `GID_2_1`)."""
    before, _, after = template.partition("{n}")
    sep = "_" if not after or after[-1].isdigit() else ""
    return re.compile(rf"^{re.escape(before)}(\d+){re.escape(after)}(?:{sep}(\d+))?$")


def family_level(column: str, template: str) -> int | None:
    """Level of column within a template's family (`adm2_name1` -> 2), else None."""
    match = _family_pattern(template).match(column)
    return int(match[1]) if match else None


def check_output_columns(output_columns: dict[str, str]) -> None:
    """Raise unless each pair has `{n}` on both sides or on neither."""
    for source, target in output_columns.items():
        if not source or not target or ("{n}" in source) != ("{n}" in target):
            msg = (
                f"output column {source!r}={target!r}: give both names, with "
                "{n} on both sides or on neither"
            )
            raise ValueError(msg)


def output_renames(
    columns: list[str], output_columns: dict[str, str]
) -> dict[str, str]:
    """Map columns per {source: target} templates, siblings following their family.

    A column named by a template itself wins over a sibling match. Raises
    ValueError if a renamed column collides with a kept or other renamed one.
    """
    renames: dict[str, str] = {}
    for siblings in (False, True):
        for source, target in output_columns.items():
            if "{n}" not in source:
                if not siblings and source in columns:
                    renames[source] = target
                continue
            pattern = _family_pattern(source)
            for column in columns:
                match = pattern.match(column)
                if column in renames or not match or bool(match[2]) != siblings:
                    continue
                name = target.format(n=int(match[1]))
                renames[column] = (
                    sibling_name(name, int(match[2])) if siblings else name
                )
    targets = list(renames.values())
    kept = set(columns) - set(renames)
    collisions = sorted({t for t in targets if t in kept or targets.count(t) > 1})
    if collisions:
        msg = f"output column(s) {collisions} collide with existing column(s)"
        raise ValueError(msg)
    return renames


def canonical_order(
    columns: list[str], name_field: str, code_field: str
) -> tuple[list[str], str | None]:
    """Order columns deepest level first (names, other, codes), then the rest.

    Also returns the deepest level's own code column to sort rows by, if any.
    """
    name_re, code_re = _family_pattern(name_field), _family_pattern(code_field)
    prefix = field_prefix(code_field)
    level_re = re.compile(rf"^{re.escape(prefix)}(\d+)(?!\d)") if prefix else None
    keys: dict[str, tuple[int, int, int]] = {}
    for column in columns:
        if match := code_re.match(column):
            keys[column] = (int(match[1]), _CODE, int(match[2] or 0))
        elif match := name_re.match(column):
            keys[column] = (int(match[1]), _NAME, int(match[2] or 0))
    levels = {level for level, _, _ in keys.values()}
    for position, column in enumerate(columns):
        if column in keys or not level_re or not (match := level_re.match(column)):
            continue
        if int(match[1]) in levels:
            keys[column] = (int(match[1]), _OTHER, position)
    ordered = sorted(keys, key=lambda c: (-keys[c][0], keys[c][1], keys[c][2]))
    codes = {
        level: column
        for column, (level, _, _) in keys.items()
        if column == code_field.format(n=level)
    }
    sort_column = codes[max(codes)] if codes else None
    return ordered + [c for c in columns if c not in keys], sort_column
