# 0162: Package output column renames

## Status

Accepted.

## Context

`package` and `package-polygons` renamed output columns through two flags, `--output-name-field` and `--output-code-field`, each covering one template family and its numbered siblings. The COD-AB specification publishes the source code as `adm{N}_srcid` beside `adm{N}_pcode`, while every earlier step works with generic names: `code-create --source-codes copy` keeps the source code in `adm{N}_code1`, a sibling of `adm{N}_code`. Under the two flags it came out as `adm{N}_pcode1`.

## Decision

One repeatable `--output-column from=to` (API `output_columns`) replaces both flags. A pair with `{n}` on both sides renames a family at every level, siblings included. A pair naming a sibling's own template wins over the family rule, so `adm{n}_code1=adm{n}_srcid` beside `adm{n}_code=adm{n}_pcode` gives both spec columns. A pair without `{n}` renames one column. Input templates aren't required. A mismatched pair or a collision raises.

## Consequences

Intermediate files keep generic names and the release schema is set in one place, the `package` call. Each further spec field is one more pair. Removing the two flags breaks callers that used them. `package-points` and `package-lines` keep their own per-role columns and aren't renamed.
