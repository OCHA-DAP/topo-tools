# 0163: An input depth column is replaced, not raised on

## Status

Accepted. Supersedes the depth-column guard in ADR-0093 and ADR-0095.

## Context

`schema-fill` and `edge-match`/`edge-mosaic --fill-schema` raised `ValueError` when the input already had a column named by `depth_column`. With the default named `level`, every HDX COD-AB layer and every `schema-fill` output hits that guard, and `--fill-schema` only raised at export, after the whole edge-match had run. HDX's `level` holds each row's own depth, the value `schema-fill` computes.

## Decision

`schema-fill` and `--fill-schema` drop an input column named by `depth_column` before level detection and stamp it afresh, logging a warning. `package-polygons` and `package-points` replace one the same way.

## Consequences

Running `schema-fill` again on its own output, or on an HDX layer, works without `--depth-column`. A column of that name holding something else is overwritten, with the warning as the only signal.
