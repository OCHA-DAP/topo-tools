---
title: "package"
description: "Clean, check and package one input into polygons, points and lines."
sidebar:
  order: 3
---

Clean, check and package one input into polygons, points and lines.

## Synopsis

```text
topo-tools package [OPTIONS] INPUT_FILE
```

## Description

Coverage-cleans INPUT_FILE, then runs schema-detect, topo-detect, code-detect and name-detect on it, each writing its own report beside the outputs plus a summary. Any error stops the run before packaging, with exit status 1. Then runs package-polygons, package-points and package-lines on the cleaned layer, and package-capitals with `--capitals`.

## Options

- `--output TEXT`: Output path containing "{x}", replaced by "admin{n}", "points", "lines" or "capitals" for each output. Without it, each tool's default name is used.
- `--name-field TEXT`: Name column of each level, with {n} for the level number, e.g. 'adm{n}_name'. Give it with `--code-field`. Without both, levels are detected from the data.
- `--code-field TEXT`: Code column of each level, with {n} for the level number, e.g. 'adm{n}_code'. Give it with `--name-field`. Without both, levels are detected from the data.
- `--output-column TEXT`: Rename a column in every output, as 'from=to'. Use {n} on both sides for each level's column, e.g. 'adm{n}_code=adm{n}_pcode'. Numbered siblings follow unless renamed on their own. Repeat for more columns.
- `--aggregation TEXT`: How package-polygons combines a column whose values differ inside one unit, as 'column=function', where function is sum, min, max, avg or first. By default numbers are summed and other columns dropped. Repeat for more columns.
- `--depth-column TEXT`: Name of the level column in the polygons, points and lines. [default: level]
- `--reference-lines TEXT`: Line layer, such as an HDX adminlines layer, that splits the outline where its lines break. Each piece gets its neighbour in the b_ columns, and the outline and coarsest shared lines get the layer's other columns, such as line_type.
- `--reference-points TEXT`: Point layer, such as an HDX adminpoints layer, whose points replace the generated ones, as in package-points. Its issues report goes beside the other reports.
- `--capitals TEXT`: Capitals layer, such as an HDX admincapitals layer, to give the new codes, as in package-capitals. Its issues report goes beside the other reports.
- `--min-level INTEGER`: Lowest admin level to write in every output, e.g. 1 to leave out the admin0 polygons and points, and the outer edges and admin0 borders in lines. Without it, every level is written.
- `--no-clean`: Skip the coverage clean and the topology check, writing invalid edges to the package-polygons issues files instead of stopping. For inputs too large to clean, such as a global layer.
- `--no-block`: Package even when the schema, topology, code or name checks, `--reference-points` or `--capitals` find errors. The reports are still written.
- `--overwrite BOOLEAN`: Replace output files that already exist. Pass `--overwrite=false` to stop with an error instead. [default: True]
- `--threads INTEGER`: Number of threads DuckDB uses (default: all CPU cores).
- `--debug`: Keep intermediate tables, export them to Parquet, and log the time and memory each query takes.
- `--tmp-dir TEXT`: Folder for the working DuckDB database and intermediate files (default: a new temporary folder, deleted afterwards unless `--debug` is set).

## Examples

Defaults for all three outputs:

```sh
topo-tools package admin3.geojson
```

Choose where the outputs go:

```sh
topo-tools package admin3.geojson --output "web/{x}.geojson"
```

A global layer too large to clean, invalid edges reported instead:

```sh
topo-tools package global_admin2.parquet --no-clean
```

Leave out admin0, e.g. when it comes from another layer:

```sh
topo-tools package global_admin2.parquet --min-level 1
```
