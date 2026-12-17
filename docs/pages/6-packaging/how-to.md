---
title: "Packaging"
sidebar:
  order: 2
  label: "How-to"
---

Run `package` on the name-cleaned output of [step 5](../5-names/how-to.md).

    topo-tools package admin3_names_edited.parquet --output "release/{x}.parquet" \
      --name-field "adm{n}_name" --code-field "adm{n}_code" \
      --output-column "adm{n}_code=adm{n}_pcode" \
      --output-column "adm{n}_code1=adm{n}_srcid"

It first coverage-cleans the layer if it has gaps or overlaps, then runs
`schema-detect`, `topo-detect`, `code-detect` and `name-detect` on it,
writing each report plus a summary into `release/`. Any error stops the run
before packaging, with exit status 1. Open
`release/admin3_names_edited_validate_summary.csv` for one row per stage and
kind found, including the reference points and capitals reports when
given; each row names the report with the details. Fix the errors and
rerun, or pass `--no-block` to package anyway.

Earlier steps work with generic column names. `--output-column` renames
them for the release: each level's code to `adm{n}_pcode`, and the source
code kept by `code-create --source-codes copy` in `adm{n}_code1` to
`adm{n}_srcid`.

Writes one `release/admin{n}.parquet` per detected level,
`release/points.parquet` (one label point per admin unit), and
`release/lines.parquet` (the deduplicated boundary network).

`topo-clean`, `edge-match`, and `code-create` each write an issues file
only when they find something to report; load one as a map layer, not
just a table, to see exactly which polygons it touched.
