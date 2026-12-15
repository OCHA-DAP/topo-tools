---
title: "package-capitals"
description: "Give a capitals layer the codes of the admin units in INPUT_FILE."
sidebar:
  order: 7
---

Give a capitals layer the codes of the admin units in INPUT_FILE.

## Synopsis

```text
topo-tools package-capitals [OPTIONS] INPUT_FILE CAPITALS_FILE [OUTPUT_FILE]
```

## Description

CAPITALS_FILE holds one point per capital, with a level column and the code of the unit it is the capital of, such as an HDX admincapitals layer. Each capital is matched to its unit by that code and never moved. Its code columns get the codes from INPUT_FILE, and loc_pcode gets the code of the unit it represents, keeping a supplied loc_pcode as loc_pcode1. Problems go to an issues report beside OUTPUT_FILE, which defaults to INPUT_FILE with a "_capitals" suffix.

## Options

- `--name-field TEXT`: Name column of each level, with {n} for the level number, e.g. 'adm{n}_name'. Give it with `--code-field`. Without both, levels are detected from the data.
- `--code-field TEXT`: Code column of each level, with {n} for the level number, e.g. 'adm{n}_code'. Give it with `--name-field`. Without both, levels are detected from the data.
- `--no-block`: Write the capitals even when the issues report has error rows.
- `--overwrite BOOLEAN`: Replace output files that already exist. Pass `--overwrite=false` to stop with an error instead. [default: True]
- `--threads INTEGER`: Number of threads DuckDB uses (default: all CPU cores).
- `--debug`: Keep intermediate tables, export them to Parquet, and log the time and memory each query takes.
- `--tmp-dir TEXT`: Folder for the working DuckDB database and intermediate files (default: a new temporary folder, deleted afterwards unless `--debug` is set).
- `--step [inputs|units|capitals|outputs]`: Run only this step of the tool, for debugging.

## Examples

```sh
topo-tools package-capitals admin3.parquet capitals.parquet
```
