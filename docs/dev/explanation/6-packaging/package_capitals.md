---
title: "package-capitals"
sidebar:
  order: 12
  badge:
    text: Draft
    variant: caution
---

`package-capitals` gives a supplied capitals layer, such as an HDX
`admincapitals` layer, the codes of a newly coded admin layer. A capital
is a town's location, so unlike `package-points` it never swaps in a
generated point: it keeps every capital where it was placed and only
rewrites codes.

## Usage

```sh
topo-tools package-capitals admin3.parquet ukr_admincapitals.parquet
```

```python
from topo_tools.api import package_capitals

package_capitals("admin3.parquet", "ukr_admincapitals.parquet")
```

`package --capitals` runs it after `package-lines`. Run
`topo-tools package-capitals --help` for the full option list.

## Pipeline

1. **`_01_inputs`** and **`_02_points`**: `package-points`' own stages,
   with `keep_units`, so `{name}_02` holds each unit's codes (the new code
   and any `code-create --source-codes copy` old code) and
   `{name}_02_units` its polygon.
2. **`_03_capitals`**: `package-points`' `_03_reference.link()` matches
   each capital to a unit by value, the same match reference points use.
   Exact duplicate rows are dropped first, then each remaining capital
   gets its issue kind. Each matched code column has its old codes
   replaced with the new codes at that column's level, an old code shared
   by several units taking the one holding the capital, and `loc_pcode`
   gets the code of the unit the capital represents. Names are compared,
   not rewritten: a capitals layer's name columns carry no shared key with
   the packaged ones (`adm3_pcode` against `adm3_code`), so each level
   pairs columns by agreement instead. Every pair agreeing on at least
   90% of the linked capitals is checked, since a level often has several
   name columns (`adm2_name`, `adm2_name1`) and the best-agreeing pair
   alone would skip a typo in the other.
3. **`_04_outputs`**: `package-points`' export stage.

## Why `loc_pcode`

HDX capitals layers carry `loc_pcode` in every surveyed country, empty in
all but Ukraine, where it holds the town's own settlement code. A capital
of an admin1 unit is not always in an admin4 unit, and not every country
has settlements coded, so the one code every capital can carry is the code
of the unit it represents. A supplied settlement code stays next to it as
`loc_pcode1`, the same numbered-sibling convention `code-create` uses for
old codes.

## Surveyed HDX capitals layers

Run against each of the 33 `*_admincapitals.parquet` layers in the HDX
COD-AB archive and its own admin layer, 28 link. The other five have no
capital whose code matches a unit at its own level, because the capitals
carry another version's codes (`CM08` against `CM008`, `CAF022` against
`CF12`), or, in one, an `adm2_pcode` column holding admin1 codes. The
linked layers report duplicate rows, two capitals for one unit, and
capitals in another unit, the largest being 391 level-3 capitals in
another unit, a median of 121 km from the unit their codes name.
