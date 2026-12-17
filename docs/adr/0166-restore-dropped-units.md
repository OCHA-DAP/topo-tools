# 0166: `--restore-dropped` keeps input polygons no overlay polygon touches

## Status

Accepted.

## Context

`edge-match` and `edge-mosaic` drop an input polygon whose clip is empty (`clip-empty`), and `--assign many` drops one with no overlay overlap (`unassigned`). These are mostly small islands a coarse admin0 leaves out. Against the adm0-app build admin0, 281 of Maldives' 1,556 admin2 units drop this way. COD-AB releases keep every unit unless it's dropped on purpose.

## Decision

- A `--restore-dropped` flag, off by default, keeps each such polygon with its own geometry when it intersects no overlay polygon at all, and reports it as a `kind='restored'` issue row.
- A polygon that intersects any overlay polygon, such as a neighbour's in a multi-country overlay, stays dropped, since restoring it could overlap that polygon's clipped units.
- Every clipped row lies inside an overlay polygon and the input is a clean coverage, so a restored polygon can't overlap or touch another output row. Restored rows go through the coverage clean and validation like the rest.
- Land a kept unit loses outside the overlay at the coast stays out of scope.

## Consequences

With the flag, all 1,556 Maldives units are kept and the 281 restored ones keep their source geometry. Without it, the Maldives output matches the release before this flag row for row. The cod-ab skill passes the flag at stage 3.
