# 0165: `schema-map` targets a level's per-unit extras

## Status

Accepted. Narrows ADR-0059.

## Context

`schema-map` brackets a column into a level by its `COUNT(DISTINCT)`. A unit type has a handful of values, so it brackets into the coarsest level, fails the function check there and lands `ambiguous` with an empty target, which applying drops. The Ukraine release lost `adm3_type`/`adm3_type1` and `adm4_type`/`adm4_type1` this way. The loss surfaced only at stage 5, when duplicate names could only be told apart by type, so stages 1 to 4 ran again. Packaging already completes a level with every column that carries its naming anchor and holds one value per unit (`detect_level_columns()`).

## Decision

- After resolution, an `ambiguous`/`unmatched` column with more than one value, neither temporal nor fractional, becomes confidence `attribute` when it carries one level's naming anchor and holds at most one value per unit of that level, the packaging rule.
- Its target is the `name_field` prefix, the level number and the column name without the anchor (`adm3_type`). A target another row holds stays empty, with a note and a warning.
- `schema-map` logs one warning naming every column with more than one value it leaves without a target.
- The rule runs only in `schema-map`'s crosswalk stage, not in `resolve_columns()`, so other tools' level detection is unchanged.

## Consequences

Ukraine's admin3 and admin4 type columns map with no edit, and so do `adm4_type_old`/`adm4_type1_old`, which a release that drops them still blanks by hand. A type column without the level's naming anchor, or a file with one coded level, stays `ambiguous` and appears in the warning. The 8 West Africa admin2 crosswalks are unchanged, and each run warns about `area_sqkm`, `center_lat` and `center_lon`.
