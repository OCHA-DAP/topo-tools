---
title: "package-lines"
sidebar:
  order: 6
  badge:
    text: Draft
    variant: caution
---

## Inputs

- `package-lines` MUST read the input, reproject it to EPSG:4326 and
  merge or drop its micro-polygons.
- `package-lines` MUST detect every admin level present, either
  structurally (`core.schema_map`'s cardinality/containment matcher, no
  naming convention assumed, the default when `name_field`/`code_field`
  are omitted) or via an explicit `name_field`/`code_field` pair, raising
  `ValueError` if no level is found.
- With auto-detection, a whole-table-constant column family sharing the
  detected levels' own naming style (e.g. `adm0_*` beside a detected
  `adm1_*`/`adm2_*`) MUST be treated as its own coarsest level, dissolved
  to a single row.

## Boundary extraction

- `package-lines` MUST dissolve the input once, at the finest detected
  level only; every coarser boundary is already contained in that level's
  own adjacency, so no per-level repeat dissolve is needed.
- `package-lines` MUST build shared and exterior boundaries from one noded
  line network of every unit's boundary, labelling each edge by the units
  whose boundary lies within `10 * SNAP_TOLERANCE` of its midpoint: one
  unit makes it exterior, two make it shared, and more than two keep the
  two nearest. Units that overlap by a sliver or meet at a T-junction
  vertex off the other's segment MUST still produce one shared row.
- Rows sharing every `a_*`/`b_*` value and depth MUST merge into one
  `LineString` per contiguous run, so a border shows once per run, never
  twice or split at a finer level's nodes. A pair whose polygons only
  touch at a point (corner touch) MUST produce zero shared rows.
- `package-lines` MUST produce the same output on every run of the same
  input.
- `package-lines` MUST dump every multi-part shared or exterior geometry
  into atomic `LineString` rows; a unit with multiple disjoint exterior
  segments MUST produce one row per segment, never a single
  `MultiLineString`.
- Every output row MUST carry each side's identity at the row's own depth
  (the coarsest detected level for an outer edge) under
  single-letter-prefixed generic columns, `a_*` for one side and `b_*` for
  the other (e.g. `a_pcode`/`b_pcode`, `a_name`/`b_name`), one pair of
  columns per identity kind the detected levels' naming families
  detect (`group_families_by_level()`/`level_family_names()`, or, for an
  explicit schema, `generic_families()`: each family's suffix after the
  level number, e.g. `pcode`, `name`, `name1`, falling back to
  `code`/`name` for a field with none, e.g. `GID_{n}`), never a raw `fid`. Single-letter
  prefixes keep every generated field name within a Shapefile DBF field's
  10-character limit. There is no `boundary_type` column: a row is
  exterior exactly when every `b_*` column is `NULL`, never shared. On a
  shared row `a_*` MUST be the side whose code at the row's depth sorts
  first, and every row's line MUST run with the `a_*` unit on its left.
- `package-lines` MUST classify every shared row by the coarsest detected
  level at which its two sides' code columns first differ, into a depth
  column (`level` by default, overridable via `depth_column`). An
  exterior row MUST take the coarsest detected level's depth when that
  level has a single unit (its outline), and one level coarser
  (`min(levels) - 1`, e.g. -1) otherwise, where it MAY be a coastline or a
  land border with an area outside the input. When adm0 is a detected
  level with several units, depth 0 is a border between two adm0 units.
- `package-lines` MUST raise `ValueError` if any finest-level unit is
  absent from every output row (matched internally by `fid`, dropped from
  the output once the `a_*`/`b_*` columns resolve each side's identity).
- `package-lines` MUST raise `ValueError` if `depth_column` collides with
  one of its own fixed output column names (`left_fid`, `right_fid`,
  `geom`).

## Reference lines

- With `reference_lines`, `package-lines` MUST read that line layer,
  raising `ValueError` that lists any `a_*`/`b_*` column it lacks for a
  `b_*` column of the output.
- A reference line matches an output row when its whole length lies within
  `2 * SNAP_TOLERANCE` of the row and its sides match. For an exterior
  row, either side's code must equal the row's `a_*` code. For a shared
  row at the coarsest shared depth, the line must have the same two codes,
  in either order. Other reference lines MUST be ignored, and a line drawn
  twice MUST count once.
- `package-lines` MUST raise `ValueError`, writing nothing, when the
  matching lines leave part of an exterior row uncovered, giving the row
  count and the uncovered metres.
- Each exterior row MUST be cut where one matching line ends and the next
  begins, at the nearer of the row's own two vertices on either side of
  that break, logging a warning
  with the distance when a break moves more than `2 * SNAP_TOLERANCE`. A
  piece left with no length MUST be dropped. Every piece keeps the row's
  own vertices, `a_*` and depth, and takes `b_*` from its reference line's
  side whose code isn't the row's.
- Every reference column the output lacks, other than `fid` and the depth
  column (e.g. `line_code`, `line_type`), MUST be added to the output. Cut
  pieces take it from their own line, and shared rows at the coarsest
  shared depth take it from their longest matching line. Every other row
  gets NULL.

## Outputs

- `package-lines` performs no topology hard gate; it is a derived
  cartographic layer, not a coverage layer.
- `package-lines` MUST combine shared and exterior rows from every level
  into one output file, deduplicated so no boundary segment repeats across
  levels.

## Configuration (`api.package_lines.package_lines()` / CLI)

- `package-lines` MUST process exactly one input file per call.
- The output path MUST default to the input path with a `_lines` suffix.
- `package-lines` MUST raise `FileExistsError` if the output path already
  exists and overwriting wasn't requested.
- `step`, if given, MUST be one of `inputs`, `boundaries`, `reference`, `outputs`; any
  other value MUST raise `ValueError`.
- `name_field`/`code_field` MUST be given together, or both omitted; when
  both are omitted, `package-lines` MUST fall back to full structural
  auto-detection of every level.
- `min_level`, if given, MUST leave out every row whose depth is below it,
  and MUST raise `ValueError` if no level is at or above it.

## Examples

### Example 1: default naming

Produces `adm3_lines.geojson`, combining shared and exterior boundaries
from every detected level, deduplicated so no segment repeats:

    topo-tools package-lines adm3.geojson

### Example 2: style by boundary depth

`level` (or a custom `--depth-column`) lets a web map style an
international boundary (level 0) differently from a sub-national one:

    topo-tools package-lines adm3.geojson --depth-column boundary_level

### Example 3: line types from a reference

Cuts the outline where an `adminlines` layer's line types change, adding
each piece's neighbour in the `b_*` columns and `line_code`/`line_type`:

    topo-tools package-lines adm2.geojson --reference-lines adminlines.parquet
