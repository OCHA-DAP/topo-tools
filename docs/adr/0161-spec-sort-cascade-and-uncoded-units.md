# 0161: Spec sort cascade and units without a source code

## Status

Accepted.

## Context

The COD-AB P-code specification numbers units within each parent by `adm{N}_srcid`, then `adm{N}_name`, then `adm{N}_name1` to `adm{N}_name3`, nulls last at each step, with digit-only source codes sorted by numeric value ahead of other values, which sort as text. `code-create` sorted by the raw source code as text only, so `10` came before `9`. It also raised on any row without a source code. `code-update` numbered new units by an internal `n{level}_{fid}` key. The cod-app global build worked around both by writing a composite sort key into the code column before calling `code-create`.

In that build, null source codes occur at 34 country-levels: most are whole levels without codes, and COG has 2 of 12 adm1 and 13 of 102 adm2 units without one. Digit-only source codes of different lengths share a parent in 34 parents (EGY, KHM, URY, KWT, PAK). 16 groups of units tie on source code and every name under one parent. In 13 EGY groups the units share one government code for land outside the cultivated area. In PLW and SLE, three pairs of units have no code and the same name.

## Decision

`core.code.cascade_sort_keys()` builds the sort keys once, and `code-create` and `code-update` both use it. A unit is one distinct combination of source code, name column and its consecutive numbered siblings under one parent. `replace` and `copy` accept a missing source code and sort such units after every coded one, by their names. `embed` still raises, since there is nothing to embed. At the finest level, rows without a source code that share every name under one parent raise, naming them. Rows sharing a source code and names stay one unit. Coarser levels in a flat input carry no information that separates such units, so they form one unit.

## Consequences

Recoding KHM, URY, COG and PAK from the cod-app global build with `code-create --source-codes copy` reproduces every code. KWT keeps the build's order, numbered without the gaps the build left after dropping units later. EGY differs only at the tied groups, which become one unit each, and their later siblings. The PLW and SLE pairs raise until the caller merges or renames them. Two units that differ only by an id outside the input get one code, and the caller fixes such units in its own data.
