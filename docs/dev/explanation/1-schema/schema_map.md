---
title: "schema-map"
sidebar:
  order: 8
  badge:
    text: Draft
    variant: caution
---

`schema-map` reads a source file's columns and a `name_field`/`code_field`
naming template (`adm{n}_name`/`adm{n}_code` by default, or user-supplied),
maps a source-column -> canonical-column crosswalk, and applies it to a
renamed copy of the file. Matching is embedding and cardinality/containment
logic only, with no LLM call and no column-name vocabulary anywhere, so it
runs outside an agentic session (unlike `hdx-cod-ab-ai`'s live Claude Code
session freehanding DuckDB `DESCRIBE` queries) and its decisions are
inspectable, versionable, and reproducible. The input file is never
modified: a default run writes the crosswalk CSV beside the mapped copy,
so a human reviews both, edits the crosswalk if needed, and re-applies it
with `--csv`.

## How it works, in plain terms

`schema-map` figures out a file's admin hierarchy purely from how values
relate to each other, never from column names or a fixed code shape:

1. **Group columns that vary in lockstep.** Same distinct-value count and
   values track together (a pcode and a name column for admin1, say) means
   the same level.
2. **Order the levels by nesting.** If every value of one group's column
   belongs to exactly one value of another group's column, the first is
   finer and nests inside the second.
3. **Pick code vs. name per level.** Whichever column's values literally
   contain its parent's value is `code`; the other is `name`.
4. **Bracket the leftovers.** A column that didn't join a level cleanly
   gets slotted in as `supplemental` if its cardinality fits between two
   levels, or `ambiguous`/`unmatched` otherwise. One that carries a
   level's naming anchor and has one value per unit of that level, such
   as a unit type, becomes that level's `attribute`.
5. **Write the crosswalk.** One row per source column, naming its target
   level/role, for a human to review and edit.
6. **Apply it.** Rename each kept column to its target and drop the rest,
   writing a mapped copy of the file.

The sections below spell out the exact rules and edge cases behind each step.

## Why column names, and value shape, are never a matching signal

Real source files never reliably use a target schema's vocabulary: a
GRID3 health-zone layer uses French field names, a national mapping
agency's shapefile uses its own local convention, and no alias/pattern
list can anticipate every source vocabulary in advance. Treating column
names as signal is unreliable by construction, not just under-tuned. See
`docs/adr/0054` for the empirical evidence (a real Madagascar admin4
shapefile) that motivated replacing the earlier name/alias/pattern-based
design.

A value-shape assumption fails the same way for *deciding what nests
where*: real national source files use pure-numeric codes, pure-alpha
codes, compound codes with a prefix longer than COD-AB's own convention,
and opaque GRID3 GUIDs, none of which match COD-AB's own p-code shape.
What every admin boundary file *does* share, regardless of vocabulary or
shape, is a purely relational fact: a hierarchy nests (each finer unit
belongs to exactly one coarser unit), and a real hierarchical code is
often (not always) *constructed* from its parent's code, so it textually
contains that parent's value. `schema-map` never uses column name or value
shape to decide chain membership or level; it uses value shape only as a
last-resort fallback for one narrower question, once a level is already
resolved by nesting: does *this* column at *that* level play the `code`
or `name` role, when nothing in the level embeds its parent to settle it
directly (see `docs/adr/0064`, `docs/adr/0066`).

## Usage

```sh
topo-tools schema-map example.geojson
# review/edit example_crosswalk.csv, then re-apply it:
topo-tools schema-map example.geojson --csv example_crosswalk.csv
```

```python
from topo_tools.api.schema_map import map

map("example.parquet")
map("example.parquet", csv_input="example_crosswalk.csv")
```

`OUTPUT_FILE` (positional, optional) defaults to `INPUT_FILE` with a
`_mapped` suffix, and `--csv-output` to `INPUT_FILE` with a
`_crosswalk.csv` name. `--map-only` writes the crosswalk alone.
`--name-field`/`--code-field` default to `adm{n}_name`/`adm{n}_code` when
omitted.

Run `topo-tools schema-map --help` for the full, always-current option
list.

## Target naming templates

The output naming is config, not hardcoded, so `schema-map` works on any
dataset, not just COD-AB; omit `--name-field`/`--code-field` to render
`adm{n}_name`/`adm{n}_code`, or pass a custom pair (each containing a `{n}`
placeholder for the discovered admin level, given together or not at all).
They control output naming only; `schema-map` never reads them while
deciding what belongs to which level.

## Pipeline

1. **`_01_inputs`**: reads and reprojects to EPSG:4326 via the shared
   `core.io.read_and_reproject()` helper, loading the full table rather
   than only its schema: the structural inference below needs real
   distinct counts, value shapes, and containment checks, not just
   column names/types.
2. **`_02_map`**: excludes GIS bookkeeping noise columns
   (`core.constants.is_noise_column()`, catching both an exact
   `NOISE_COLUMNS` name and a GDAL collision-suffixed or DBF-truncated
   form of one, e.g. `fid_1` or `Shape_Le_1`), shape-classifies and
   structurally positions every remaining source column (below), reorders
   everything, and writes one crosswalk row per column (`{name}_02`).
3. **`_03_apply`** (`core/schema_crosswalk/_03_apply.py`): applies
   `{name}_02`, or the CSV passed to `--csv` instead (skipping `_02_map`), to
   `{name}_01` via `core.schema_refactor`'s stages, see "Table namespacing"
   below. It first re-validates the crosswalk with
   `core.schema_refactor._01_inputs.validate_and_materialize_crosswalk()`:
   its `source_column` set must exactly equal the input's own non-noise
   column set, catching a stale crosswalk referencing a column the file
   no longer has, or a file column the crosswalk never decided about. For
   a freshly mapped crosswalk this is a safety net that only fails on a
   `_02_map` bug. `core.schema_refactor._02_rename` then builds one
   `SELECT` that renames every source column to its `target_column` and
   drops any column whose `target_column` is null/empty. A freshly mapped
   crosswalk's columns follow `core.admin_columns.canonical_order()`; a
   `--csv` crosswalk's follow its row order, so moving rows (in a
   spreadsheet, say) moves the output columns, and a numbered sibling
   placed before its base logs a warning. Rows are sorted by the deepest
   level's code either way. `--map-only` skips this stage.
4. **`_04_outputs`** (`core/schema_crosswalk/_04_outputs.py`): exports the
   crosswalk CSV via `core.schema_map._03_outputs.main()` and the mapped
   file via `core.schema_refactor._03_outputs.main()`, each only in a mode
   that writes it. No hard gate: nothing here modifies geometry.

## Table namespacing

`core.schema_map._02_map.main()` and `core.schema_refactor._02_rename.main()` each
hardcode their own output as `"{name}_02"` for entirely different data
(the crosswalk proposal vs. the renamed/mapped table); reusing both back
to back under the same `name` would silently overwrite one with the
other. `_03_apply.py` avoids this by giving the apply half of the
pipeline a distinct sub-namespace, `f"{name}_apply"`: it creates
`"{name}_apply_01"` as a DuckDB **view** over the already-loaded
`"{name}_01"`, rather than a copy, respecting this project's
memory-constrained deployment targets. `core.schema_refactor._02_rename.main()`
then runs unmodified against `name=f"{name}_apply"`, reading the view as
if it were its own `{name}_01`. The view is dropped immediately after the
rename stage finishes with it, not deferred to the outputs stage:
DuckDB's `DROP TABLE IF EXISTS`, which
`core.schema_refactor._03_outputs.main()`'s own cleanup uses, raises a
Catalog Error against a view, so the view must be gone by the time that
cleanup runs.

## Crosswalk semantics

A `target_column` of `null`/empty means "drop this column"; anything else
is the new name to rename it to, including the column's own original name
to keep it unchanged. Every `ambiguous`/`unmatched` row's `target_column`
is empty, so a default run drops those columns, with one warning naming
each that has more than one value; keeping one is an explicit edit a
human makes.

Applying rejects a crosswalk where two source columns share the same
non-null `target_column`, or where a `target_column` collides with a
reserved name (`fid`/`geom`/`geometry`), raising before any rename runs.
Without this check, DuckDB doesn't error on a duplicate output column
name; it silently disambiguates by appending `_1`, `_2`, etc., which would
rename the user's requested column away from the name they asked for with
no warning.

## Algorithm

1. **Group every column, code or name alike, by cardinality and
   bijection** (`_build_level_groups()`, `core/schema_map/_02_map.py`): no
   pre-filter decides code-vs-name eligibility up front, since a real
   file may use codes to build the chain at one level and names at
   another, and admin1 (not admin0) may be the first level with any real
   nesting at all. Columns sharing a `COUNT(DISTINCT)` cluster together
   only if pairwise bijective with each other (a third column sharing
   their count but not their bijection stays its own singleton, it
   doesn't break the other two apart). That bijection test covers
   fully-populated columns. A column with any NULL is compared only on the
   rows where both columns are populated, since comparing it to the whole
   dense column would miss its correspondence entirely. Sparse columns
   populated on identical rows group first, as one level's own code and
   name. A group populated on every row but a few attaches to a dense
   level if it nests into exactly that level both ways (a code missing on
   one row). Otherwise the group or a lone column joins the one cluster it
   corresponds 1:1 with on its joint rows. That takes at least 10 joint
   values, or every value of both columns (a small level). One duplicated
   pair is tolerated, but a placeholder spanning many values isn't.
   Anything matching more than one cluster joins none. Two
   fully-populated constants always cluster together, even in a
   single-row file with too few rows to test a bijection, so a
   one-feature layer's constants form one root level rather than one
   level per column. An all-null column (`COUNT
   (DISTINCT) = 0`) is excluded from this step entirely: two all-null
   columns are vacuously bijective with each other and with nothing else,
   no real evidence either way, the same principle `_embeds()` already
   applies (see `docs/adr/0069`). A date/time column is excluded the same
   way, categorically: a fully-populated pair like `created_date`/
   `update_date` can coincidentally embed into a near-unique code/name
   column and build a chain longer than the real hierarchy. A float or
   decimal column holding any non-whole value (an area, a latitude) is
   excluded the same way: its values are measurements, never identities,
   and they can pass as a unique-per-row companion by chance. All three
   still appear in the crosswalk, correctly falling through to
   `unmatched`.
2. **Build the hierarchy as a longest path over the full containment
   DAG, embedding-justified except at a true constant**
   (`_build_chain()`, `core/schema_map/_02_map.py`): dynamic programming over
   every coarser/finer pair of groups, not just cardinality-adjacent
   ones, testing that `GROUP BY finer HAVING COUNT(DISTINCT coarser) > 1`
   returns zero rows, or exactly one violating group, for each
   (containment), and additionally requiring either the coarser group's
   `COUNT(DISTINCT)` to be exactly 1 (a constant has no variation to test
   embedding against, so it's exempt), or some column in the finer group
   to textually contain (`contains(child, parent)`) some column in the
   coarser group, tolerating one violating value the same way, or, when
   no group pair anywhere in the file embeds at all, containment alone
   (DRC's GRID3 health-facility layers nest `province` through `airesante`
   by name only, no compound code anywhere, see `docs/adr/0070`). The
   single-violator tolerance (both here and in step 1's bijection check)
   catches a missing-value sentinel like Syria's `"No_Pcode"`, reused
   across many real parents, never a hardcoded literal: exactly one
   distinct value must explain every violation, or the check stays strict
   (Syria's `Admin_Unit.shp` has `SY14` genuinely duplicating five other
   governorates' district codes, a real multi-value anomaly, not a
   placeholder, so it correctly stays unresolved, see `docs/adr/0071`).
   The constant-root exemption only ever applies to an unbroken
   count-1 prefix starting at the file's own root, never a later,
   coincidentally-constant column further down the chain, and on a
   length tie a parent embedded in the finer level's codes is preferred
   over one that isn't, then a code-shaped candidate over a name-shaped one
   (an audit column otherwise chaining as far as a real admin hierarchy
   purely by coincidence, see `docs/adr/0100`). A chain level linked to
   its child only by an unembedded edge is dropped, and reported
   `supplemental, superset of level {k}`, when it alone breaks the naming
   the rest of the chain shares (one column per level agreeing on a common
   prefix and suffix); naming only ever rejects a weakly justified level
   this way, never adds one (see `docs/adr/0113`). Both the root exemption
   (when it's the edge's only justification) and the single-violator
   tolerance additionally require the finer column to be spatially
   coherent (its own value groups explain most of the file's centroid
   spread) whenever geometry is loaded on the table, a safety net against
   an audit column that passes the cheap statistical test but carries no
   real geographic information; a column reaching the chain through
   direct, tolerance-free embedding is never subject to this check (see
   `docs/adr/0100`).
   Testing every pair, not just neighbors, lets a finer level reconnect
   past one that doesn't nest cleanly: a "loose" cross-cutting attribute
   can still get baked into a compound code's construction (an urban/rural
   classifier concatenated into a barrio-level code, say) without
   breaking the chain around it. When multiple candidates tie for the
   longest path, the one with more same-level companion columns wins (a
   code+name pair beats a lone column), then the one with the higher
   (finer) `COUNT(DISTINCT)` (see `docs/adr/0066`); this is what lets a
   real, bijective code+name pair (Madagascar's `ADM1_PCODE`+`ADM1_EN`)
   win a chain slot over a coarser, independently-numbered grouping that
   also reaches the same root (`PROV_CODE_`) at the same path length.
3. **Assign each chain level's columns a `code`/`name` role,
   per column, never deferred to a sibling** (`_assign_chain_roles()`): a
   column that embeds its level's resolved parent is `code`; otherwise
   its own value shape decides (`_looks_code_shaped()`, a majority of
   non-null values containing a digit), independently of whether some
   other column at the same level embedded the parent. A column that
   fails to embed the parent still resolves to `code` on shape alone
   rather than defaulting to `name`: a companion group can have more than
   one real code representation (Angola's numeric `Cod_Prov` alongside
   its embedding `Cod_Alfa_N`), and a coincidentally bijective non-name
   attribute (Mozambique's numeric `area_sqkm`, sharing a level's
   cardinality by chance) must not claim the `name` slot away from the
   level's real name column just because it failed to embed (see
   `docs/adr/0067`).
4. **Bracket every non-chain column into the chain by cardinality**
   (`_bracket_other_columns()`): a column lands at chain level `k` if
   `code_count[k-1] < COUNT(DISTINCT col) <= code_count[k]`
   (`code_count[-1]` is 0). A column whose count doesn't fall into
   exactly one bracket is left unmatched. A bracketed column additionally
   passes a same-level function check against that level's code column
   (`GROUP BY code HAVING COUNT(DISTINCT candidate) > 1` returns zero
   rows, i.e. every code value maps to exactly one value of the
   candidate): real name columns fail a direct containment check against
   a *different* level's code (the same name legitimately repeats under
   different parents), but must pass it against their *own* level's
   code, since a given unit's code always has exactly one name. A
   bijective (exact) same-level companion can never reach this bracket
   step at all: bijection would already have merged it into the chain
   group at the grouping step (step 1). So a function-passing bracket
   candidate is always a genuine, coarser (superset) grouping over the
   level, never a same-level near-tie: by pigeonhole, an onto function
   between equal-cardinality sets is automatically one-to-one too, so a
   non-bijective function-passing candidate can't have the level's own
   cardinality. When the level's chain group already has a resolved
   `name` role member, a function-passing candidate becomes `supplemental`
   (see `docs/adr/0065`) unless its own collapse relative to the level's
   unit count (`1 - COUNT(DISTINCT candidate) / level_unit_count`) is
   `<= 0.30`, in which case it's numbered as an additional sibling instead
   (`name1`, `name2`, ...), the same numbering scheme step 5 describes: a
   same-level translation/transcription variant rather than a genuinely
   coarser grouping (see `docs/adr/0076`). When the level's chain group
   has no `name` role member yet, the function-passing candidate resolves
   to `name` directly, with no collapse-ratio check. A bracketed column
   that fails the function check entirely (neither a subset nor superset
   of the level) stays `ambiguous`.
5. **Number and emit rows**: a chain position's level number counts by
   nesting depth: with `--level N` the finest level is `N`; without it a
   constant coarsest level (a country column) is 0 and a varying one is 1,
   assuming one country above the file (see `docs/adr/0058`,
   `docs/adr/0108`, `docs/adr/0110`).
   Every code-chain column and every winning bracketed name column
   becomes a `code`/`name` row, `target_column` always rendered from the
   schema template at that level; when two or more qualify at the same
   level and role (bijective companions, or multiple function-passing
   name matches), each is numbered by source-column order, except that
   a code embedding its parent comes first, the first getting the bare
   template (`adm2_name`, `adm2_code`) and each next one the template
   plus an appended integer (`adm2_name1`, `adm2_code1`, ...) (see
   `docs/adr/0056`, `docs/adr/0118`). **A resolved level is
   excluded from output only when its own `COUNT(DISTINCT)` is exactly
   1**, a true constant; a non-constant level is resolved regardless of
   its rank in the chain, even at position 0 (see `docs/adr/0066`, which
   drops ADR-0057's position-based admin0 exclusion: `schema-map` has no country
   column to assume, so it can't tell a genuine admin0 constant from a
   coarsest-in-file level that merely isn't actually admin0). Everything
   else becomes `attribute` (one level's per-unit extra, such as a unit
   type, targeted at that level, see `docs/adr/0165`), `supplemental` (a
   bracketed column that's a confirmed coarser grouping over the level,
   see `docs/adr/0065`), `ambiguous` (bracketed but failing the function
   check entirely), or `unmatched`, `target_column` left empty for the
   last three: applying drops a column
   whose crosswalk `target_column` is empty, so keeping one under its
   own name is a decision a human makes by editing the crosswalk, not
   something `schema-map` assumes (see `docs/adr/0059`).

## Confidence tiers

A `code`/`name` row's `note` is empty: its `target_column` already
encodes the level (e.g. `adm4_name`), and its `unique_count` carries the
cardinality signal. Every other tier's `note` states its tier and level
in a fixed form: `"ambiguous, level {k}"`, `"supplemental, superset of
level {k}"` (see `docs/adr/0065`, `docs/adr/0066`) or `"attribute, level
{k}"`.

- `code` / `name`: resolved into the discovered chain by embedding (or,
  absent embedding evidence, value shape) and position; a level resolves
  regardless of its rank, unless it's a true constant.
- `supplemental`: bracketed at a resolved chain level, function-passing
  against that level's code, but a confirmed coarser (superset) grouping
  rather than the level's own code/name, because the level's chain group
  already has a resolved `name` and the candidate's own collapse ratio
  exceeds `0.30` (see `docs/adr/0065`, `docs/adr/0066`, `docs/adr/0076`).
  Below that ratio it resolves `name` instead, numbered as a sibling.
- `ambiguous`: landed at a resolved chain level but failed the function
  check entirely (neither a subset nor superset of the level).
- `attribute`: an `ambiguous`/`unmatched` column, neither temporal nor
  fractional, that carries one level's naming anchor and holds one value
  per unit of that level, the same rule packaging uses to complete a
  level's columns. A unit type with 3 values brackets into level 1 by
  count but varies within level 1 units, so only the anchor and the
  per-unit check place it at its own level. Its `note` reads
  `"attribute, level {n}"`, and its target is the level's prefix, number
  and the column's own remaining name (`adm3_type`). A target another row
  already holds stays empty, noted `"attribute, level {n}, target {t}
  taken"` (see `docs/adr/0165`).
- `unmatched`: never joined the chain and never bracketed into any
  resolved level (e.g. a free-text `NOTES`/`SOURCE`-style column, or any
  column whose only resolvable level is a true constant); `note` is
  empty.

Every row also carries `unique_count`. For a row bracketed to a level,
it's `COUNT(DISTINCT parent_code, this_column)` against the level above
it, the number of genuinely distinct units once the parent disambiguates
a repeated value (e.g. "County 1" appearing under two different
provinces is 1 raw value but 2 real units). For any other row (an
excluded constant level, or fully `unmatched`), it's the column's own
`COUNT(DISTINCT)`. See `docs/adr/0062`.

## Output ordering

Rows are ordered by resolved level descending (finest first, matching
COD-AB's own "own level, then each ancestor down to admin0" convention),
name before code within a level, then every `unmatched` column last in
the source file's own original column order.

## Not modeled in v1

- Reusing this matching logic from inside `edge-match`/`edge-mosaic`/`topo-clean` isn't
  wired up; nothing currently needs it internally. If that changes, follow
  the precedent `docs/adr/0028` sets for `topo-detect`: extract the shared
  logic into a leaf module first.
- A row-unique non-code column at the exact same cardinality as the
  finest code level (e.g. a raw feature index) can still pass the
  bijection/containment checks and falsely companion with it; noise-
  column exclusion (`core.constants.is_noise_column()`) mitigates known
  GIS bookkeeping cases (including a GDAL collision-suffixed or
  DBF-truncated duplicate, see `docs/adr/0068`), but this is an accepted
  limitation for any other coincidentally row-unique attribute, not fully
  closed, same philosophy as `docs/adr/0052`.
- A column that genuinely, coincidentally is bijective with a level's
  code (varies 1:1 with it, purely by chance, not because it's the
  level's real name) is numbered and renamed alongside any real name
  candidates there; nothing short of a vocabulary or human signal can
  tell the two apart (`docs/adr/0057`).
- A code column with no parent-value embedding evidence, at a level whose
  parent isn't a true constant, chains only if no group pair anywhere in
  the file embeds at all (`docs/adr/0070`); a genuinely mixed file (some
  levels use compound codes, this one doesn't, e.g. an independently-
  assigned per-level code convention alongside a real p-code elsewhere)
  still leaves that one level unresolved rather than guessing, since
  containment alone can't distinguish a real nesting relationship from
  coincidence once embedding evidence exists elsewhere in the same file
  (`docs/adr/0064`, `docs/adr/0066`).
- Without `--level`, a file whose coarsest level varies is assumed to sit
  under one country and numbers from 1, with a logged warning. A
  multi-country file, a single-level file, or one missing its coarser
  levels needs `--level N`. A skipped level in the source still misnumbers
  everything coarser than the gap (`docs/adr/0058`, `docs/adr/0066`,
  `docs/adr/0108`, `docs/adr/0110`).
