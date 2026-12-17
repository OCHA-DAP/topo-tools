---
name: cod-ab
description: Clean, code, and package COD-AB administrative boundary polygons with topo-tools (schema mapping, topology repair, edge matching, hierarchical coding, name review, cartographic packaging).
---

Guide the user through cleaning and reconciling a COD-AB administrative
boundary layer with topo-tools. Ask only where no documented default
exists or a step can't be undone; otherwise state the choice and
continue. Ask with the AskUserQuestion tool, in terms of the data, never
flag names, offering your inferred answer as the first, recommended
option.

File a GitHub issue against this repo, rather than patching around it,
whenever a command crashes or raises unexpectedly, output looks wrong (bad
geometry, a miscount, a column that shouldn't be null), or behavior differs
across platforms (macOS/Linux/Windows path handling, available memory): use
the
[bug report template](https://raw.githubusercontent.com/OCHA-DAP/topo-tools/main/.github/ISSUE_TEMPLATE/bug_report.yml).
When a stage needs something `topo-tools` can't currently do, use the
[feature request template](https://raw.githubusercontent.com/OCHA-DAP/topo-tools/main/.github/ISSUE_TEMPLATE/feature_request.yml)
instead. See
[CONTRIBUTING.md](https://raw.githubusercontent.com/OCHA-DAP/topo-tools/main/CONTRIBUTING.md)
for either.

Whenever a step writes Parquet with DuckDB directly, not through a
topo-tools command, match topo-tools' own output: name the geometry column
`geometry` and write with `COPY ... TO '<out>.parquet' (FORMAT PARQUET,
COMPRESSION ZSTD, COMPRESSION_LEVEL 15, GEOPARQUET_VERSION 'V2')`. Convert
source files to GeoParquet and GeoParquet to GDB only with
`uv run <skill-dir>/scripts/convert.py`. Never read a GDB with DuckDB's
`ST_Read`, which returns 0 rows on Esri-authored GDBs.

`<skill-dir>` is this skill's own directory. If `<skill-dir>/scripts/`
doesn't exist (this file was pasted or fetched, not installed as a
plugin), use
`https://raw.githubusercontent.com/OCHA-DAP/topo-tools/main/plugins/topo-tools/skills/cod-ab`
as `<skill-dir>` in every command below, e.g.
`uv run https://raw.githubusercontent.com/OCHA-DAP/topo-tools/main/plugins/topo-tools/skills/cod-ab/scripts/convert.py`.

## Setup

1. Check whether `uv` resolves on `PATH`. If not, install it with its
   platform installer (`curl -LsSf https://astral.sh/uv/install.sh | sh`
   on macOS/Linux, `powershell -ExecutionPolicy ByPass -c "irm
https://astral.sh/uv/install.ps1 | iex"` on Windows).
2. Check whether the current directory's `pyproject.toml` has a
   `[tool.topo-tools-cod-ab]` table. If it does, treat the environment as
   already prepared: run `uv lock --upgrade && uv sync` to refresh
   versions, then continue. If it doesn't (no `pyproject.toml`, or one
   without that table), help set up a dedicated working directory:
   `uv init --bare --vcs none` there, `uv add topo-tools`, add a
   `[tool.topo-tools-cod-ab]` table to the new `pyproject.toml`, then the
   same refresh. When the table has no `contributor` or
   `update_frequency`, ask for the OCHA office or team processing the data
   and how often the source updates (every 1 or 2 years, default 1), and
   store both in it. Run every command below via `uv run topo-tools ...`.
3. Create `00_shared/`, `01_inputs/`, `02_working/`, and `03_outputs/`
   at the workspace root if missing, then check `01_inputs/` and `02_working/`.
   - Files exist in `01_inputs/`: for each, ask the user its country and
     whether it's the new source or the old (previous) version, plus a
     third option, a file returned by an external reviewer, only when
     `03_outputs/` already holds a candidate for that country (then ask
     which candidate it responds to, see [Candidates](#candidates)). For a
     new source, run
     `uv run <skill-dir>/scripts/fetch_reference.py {iso3}`: it writes the
     previous release from the `.gdb` of HDX's `cod-ab-{iso3}` dataset to
     `02_working/_split/{iso3}/00a_old/` (one `{iso3}_admin{n}.parquet`
     per level, admin0 included, with any disputed areas as their own
     features, plus `{iso3}_adminlines.parquet` when the release has one)
     and prints `ref_version`/`version`
     (`ref_version=none version=v01` when there's none,
     `ref_version=unknown` when the release has no single version: ask the
     user for it). Then write `02_working/_split/{iso3}/metadata.json`
     with `country_name`, `country_iso2`, `source` (the organisation) and
     `source_layers`, one entry per layer used: `level`, `url` (the layer's
     own endpoint or file link, never a query URL or viewer page, null for
     data handed over directly without a download URL), `request`
     (the exact download request), `date_fetched`, and `date_updated` from
     the layer's own metadata (an ArcGIS layer's
     `editingInfo.lastEditDate`, else the latest value of a per-feature
     update-date column), null when it publishes none. Take these
     from what the user already said about where the data came from, and ask
     only when they haven't. Check the source's licence (an ArcGIS
     service's `copyrightText`, its portal item's `licenseInfo`, the
     publisher's terms page) without asking, and record it as
     `source_licence` (`name`, `url`). Data is published under CC BY-IGO:
     write any attribution or change-notice condition into
     `methodology_dataset`, and an unresolved one (no licence published,
     third-party data excluded) into `caveats`. If the user also dropped an
     old version, ask which one to compare against. For a user-supplied
     old version, ask its version; `{version}` is the next one after it.
     Propose `{version}` and have the user confirm it. Extract a `.zip`
     into `01_inputs/` first with
     `uv run python -m zipfile -e {zip} 01_inputs/`, not `unzip` (it
     misreads non-UTF-8 member names), and treat each dataset inside it
     (`.shp`, `.gdb`, `.gpkg`, `.geojson`) as its own file. Convert each
     file with
     `uv run <skill-dir>/scripts/convert.py to-parquet {file} 02_working/_split/{iso3}/{00a_old|00b_new}/`.
     It writes one GeoParquet per layer, named after its source with
     accents stripped, and exits non-zero when a layer's written feature
     count doesn't match its source. If the source has no `.cpg` file and
     accented or typographic characters come out wrong (e.g. `’` or `€`
     missing), delete its GeoParquet and rerun with `--encoding cp1252`
     (or the source's actual codepage). Delete the file from `01_inputs/` (a
     zip together with everything extracted from it) only after it
     converts cleanly. On a failure, stop and keep the file. When
     `00a_old/` ends up without `{iso3}_admin0.parquet` and `00_shared/`
     holds no admin0 GeoParquet, ask the user to put their own admin0 file
     in `00_shared/`, never proposing one. Convert any other format with
     `uv run <skill-dir>/scripts/convert.py to-parquet {file} 00_shared/`,
     and delete the original once it converts cleanly.

     A previous release can hold several adm0 codes: India's holds IND
     plus XJK (Jammu and Kashmir), XAP (Arunachal Pradesh), XAC and XXX.
     Once the new source is converted, run
     `uv run <skill-dir>/scripts/locations.py split {iso3} {version} 02_working/_split/{iso3}/00b_new/*.parquet --admin1-field {column}`,
     with the source column naming each unit's state or province. The
     source replaces all of `{iso3}`. split lists each other code the
     source subdivides, with that code's admin1 units and how much of each
     the source covers.

     - No other code listed: rerun with `--write` without asking.
     - Otherwise: for each listed code, show its units and ask which ones
       the source updates, then rerun with
       `--write --replace {admin1 codes}` (e.g. `--replace XJK.004`). The
       other units keep their previous geometry and codes.

     `--write` creates one folder per updated code, such as
     `02_working/ind/v02/` and `02_working/xjk/v02/`. Run the stages in
     each folder separately.
   - `01_inputs/` is empty and `02_working/` has no country folders
     (`_split/` doesn't count): ask the user which country to start, or
     point them to `01_inputs/`.
   - `01_inputs/` is empty and exactly one country folder exists: ask the
     user to confirm they want to continue it.
   - `01_inputs/` is empty and multiple country folders exist: ask which
     one to work on.

   Set `{iso3}` to the lowercase adm0 code of the folder being processed
   (the country's ISO3 code, or a code such as `xjk`) and `{version}` to the
   confirmed `vNN` for the rest of this skill. `00a_old/` is absent when
   there's no previous version.
4. Check `02_working/{iso3}/{version}/` for stage folders (`01_schema/`
   through `06_packaging/`). Each stage's own tool output,
   and, where produced, its issues file, is the audit trail, no separate
   report file. A stage counts as complete only when its defining output
   exists, not just an issues file (a stage that ran
   `topo-clean`/`edge-match`/`code-create` and stopped at the issues
   file, without writing the tool's own `OUTPUT_FILE`, is in progress,
   not done: resume there, don't skip past it):

   | Stage | Defining output |
   | --- | --- |
   | `01_schema/` | `{iso3}_admin{n}.parquet` for every supplied level below admin0, plus `{iso3}_admin{n}_issues.parquet` only where `schema-join` wrote issues and `{iso3}_admin{n}_schema_issues.parquet` from `schema-detect` on the base's finest level and each supplemental layer; no other parquet |
   | `02_topology/` | the topo-cleaned file (the finer-level edge-match is conditional, skip if not applicable) |
   | `03_edge_matching/` | the edge-matched file |
   | `04_codes/` | the coded file |
   | `05_names/` | the name-cleaned file plus `{iso3}_admin{n}_name_issues.parquet` from the final `name-detect` check (any row count, even zero) |
   | `06_packaging/` | one parquet per output layer, plus `package` issues reports, validation summary and, except in a folder for another adm0 code, `{iso3}_metadata.csv` and `.parquet` |

   The highest-numbered stage with its defining output present marks the
   last completed stage; resume at the next one. No stage folders yet
   (only `00a_old/`/`00b_new/`): start at stage 1. When `06_packaging/` is
   complete, go to [Candidates](#candidates), unless the newest candidate
   in `03_outputs/{iso3}/{version}/` is newer than every file in
   `06_packaging/`: then say it's already exported and stop.
5. If starting at stage 1 (no stage folders exist yet, per step 4), inspect
   the source file(s) in `00b_new/` before proposing stage 1. For a
   multi-layer archive (GDB, GPKG), list layers first. For each candidate
   file/layer, report feature count, column names, and a few sample
   p-code/name values via DuckDB. Use the deepest full-coverage file/layer
   as the base, carried past stage 1 with any supplemental layer (every
   ancestor level is derived from it by dissolve in stage 6), and the
   folder's adm0 code in capitals (`PAK`, `XJK`) as stage 4's
   `--root-code`. State both before continuing, with the base's name,
   feature count, and why it qualifies,
   plus each level's concept name (Province, District, ...) suggested
   from the source's layer or column names, recorded as `admin_names`
   (`{"1": "Province", ...}`) in `metadata.json`, plus each name column's
   language in column order as `name_languages` (ISO 639-1, e.g.
   `["en", "ar"]`). When the source includes a point layer of unit label
   points (one point per unit, with a level column), confirm it with the
   user and record its file name as `points_layer`; likewise a capitals
   layer (one point per capital, with a level column) as `capitals_layer`.
   Check each level's coverage before choosing: sum
   `ST_Area(ST_Transform(geometry, 'EPSG:6933'))` per level and per parent
   unit (`SET geometry_always_xy = true`), and compare with the parent
   level. A level under 95% of its parent's area,
   or with any parent unit under half covered, is partial (settlement
   footprints, for one), however complete its codes, counts and bounds look.
   When the deepest level is partial, propose the deepest full level as the
   base, show the coverage figures, and ask whether to drop the partial
   level or carry it as a supplemental layer. For a supplemental layer,
   record its level in `metadata.json`'s `supplemental_levels` (`[4]`) and
   a caveat giving its coverage share. Also ask the user to pick a
   shallower base if the deepest one looks low quality (missing
   codes/names, or far fewer units than its parent level implies; judge
   from feature counts, never file sizes). Stage 1
   normalizes every supplied level below admin0 into
   `01_schema/{iso3}_admin{n}.parquet` (one file per level, updated in
   place by each step, never a suffixed copy). Only the base and any
   supplemental layer continue past stage 1. The others are
   `schema-join`'s join layers. Leave the admin0
   file (one feature) out of stage 1. Skip
   this step when resuming past stage 1.

## Stages

Work through these in order, writing each stage's own output into its
matching `02_working/{iso3}/{version}/0N_stage/` folder (the linked guides below
use generic placeholder filenames, substitute your own paths there).
Keep admin columns finest level first (`adm2_*`, then `adm1_*`, then
`adm0_*`), with names before codes within a level, in every file written
outside a topo-tools command.

Save every rendered image in its stage's `previews/` folder (e.g.
`02_topology/previews/`) and give the user its path, clearing that
folder first whenever a stage reruns. To show specific
units, run `uv run <skill-dir>/scripts/preview.py features {layer} {png} --where {sql} --label {name column}`,
using the first name column. For any other render, run
`preview.py basemap {xmin} {ymin} {xmax} {ymax} {stem}` and draw over its
PNGs using the JSON sidecar's pixel mapping and font, never by importing
`preview.py`.

Whenever the user decides how to handle the data (a gap left open, units
dropped, codes kept as given, a column dropped), append one sentence
stating the result to `metadata.json`'s `caveats` list (limits a data
user should know) or `admin_notes` list (levels, codes and names),
without asking. Stage 4's answer sets `methodology_pcodes` (e.g.
"Sequential P-codes, source codes in adm{n}_srcid"). Stage 6 sets
`update_type` from `change` against `00a_old/` (it defaults to `major`).

A supplemental layer (`metadata.json`'s `supplemental_levels`) runs
through every stage beside the base, into the same stage folders, as each
stage below describes. Its gaps are expected: never fill or merge them,
and leave its `gap` rows unreviewed.

1. [Schema](https://raw.githubusercontent.com/OCHA-DAP/topo-tools/main/docs/pages/1-schema/how-to.md)
2. [Topology](https://raw.githubusercontent.com/OCHA-DAP/topo-tools/main/docs/pages/2-topology/how-to.md)

   Run `topo-clean` with its defaults, skipping the guide's separate
   `topo-detect` run, since `topo-clean` reports the same defects. For each `gap` row it leaves
   unfilled, measure its overlap with every coarser layer the source
   supplied (the `schema-join` join layers) and report its area per
   parent unit. Render the largest with
   `uv run <skill-dir>/scripts/preview.py issues {issues} 02_topology/previews/ --units {input}`,
   read each PNG to judge water against land, and show the user each
   gap's area, width, parent overlap and PNG path, plus whether
   `00a_old/` has the same holes. Then ask once, for all of them, which
   are lakes or other water bodies left outside every unit. Recommend
   land for a gap fully inside one parent unit and water for a gap no
   parent unit covers, and ask per gap when the overlap is split or no
   coarser layer exists.

   Merge each land gap into one unit with `ST_Union`, in a copy of the
   stage 1 file saved as `02_topology/{iso3}_admin{n}_gapfill.parquet`
   and kept as the record of these merges. A gap touching one unit goes
   into that unit. For a gap between several units, render its edges
   coloured by neighbour and ask which neighbour's edge is the real
   boundary. Recommend the neighbour under the parent unit that covers
   the gap, else the one with the longest shared boundary. A merge the
   source's coarser layers settle (the gap lies inside one parent and
   touches one unit, or the parent decides between neighbours) needs no
   caveat; note it once in `methodology_dataset` (e.g. "gaps filled to
   match the source's province boundaries"). Record in `caveats` the
   unit, area and basis of each merge the coarser layers don't settle:
   no coarser layer, a split overlap, or a choice between neighbours
   under one parent. Then rerun `topo-clean` on
   the gapfill file, overwriting the
   stage 2 output and its issues file, and show the filled gap rows for
   review. Never trace a fill from OpenStreetMap, whose licence is
   incompatible with CC BY-IGO.
3. [Edge matching](https://raw.githubusercontent.com/OCHA-DAP/topo-tools/main/docs/pages/3-edge/how-to.md)

   In a folder for another adm0 code (its `metadata.json` holds only
   `adm0_names`, as in `xjk/`), write the reference admin0 with
   `uv run <skill-dir>/scripts/locations.py outline {iso3} {version}`,
   the outline of the units the source replaces, instead of taking one as
   below. After `edge-match` and measuring restored units, run
   `uv run <skill-dir>/scripts/locations.py append {output} {iso3} {version} --code-field {code column template, e.g. adm{n}_code}`,
   which adds the kept units, then `schema-fill` its
   `{output stem}_snapshot.parquet` into
   `03_edge_matching/{iso3}_admin{N}.parquet`, N being the deepest level in
   `00a_old/`, with the same templates. Stage 4 codes that file.

   Take the reference admin0 from the admin0 file in `00_shared/` (ask
   which when there are several), which may cover many countries, else
   `00a_old/{iso3}_admin0.parquet`. When neither exists, ask for one as in
   setup step 3. Extract the country from `00_shared/` with DuckDB
   (`spatial` loaded, `SET geometry_always_xy = true`; drop the `REPLACE`
   when `DESCRIBE` shows the geometry with no CRS), filtering on a column whose values include
   `{iso3}` in any case. When none does, ask whether the whole file is
   this country (then drop the `WHERE`), or which column and value select
   it; when matching columns select different features, ask which:
   `COPY (SELECT * REPLACE (ST_Transform(geometry, 'OGC:CRS84') AS geometry) FROM '00_shared/{admin0}.parquet' WHERE trim(upper("{column}"::VARCHAR)) = upper('{iso3}')) TO '02_working/{iso3}/{version}/03_edge_matching/{iso3}_admin0.parquet' (FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL 15, GEOPARQUET_VERSION 'V2')`.

   Run `edge-match` with `--restore-dropped`, which keeps each unit lying
   wholly outside every polygon of the reference admin0 with its own
   geometry, as a `restored` issue row. Then measure each stage 2 unit's
   area inside the reference admin0 with DuckDB (`spatial` loaded,
   `SET geometry_always_xy = true`,
   `ST_Area(ST_Transform(ST_Intersection(unit, admin0), 'EPSG:6933'))`). A
   unit with none inside is still kept: restored with its own geometry (a
   `restored` row), or, when its extension reached admin0, as a piece of
   admin0 near its own land. One with under half inside is partly cut.
   Check that the output has as many units as the stage 2 file, and report
   the unit counts before and after, the restored and partly cut counts,
   the total area before and after, and each cluster of units with none
   inside (number, unit count, centre, parent names) with its PNG path,
   rendered by
   `preview.py features {stage 2 file} 03_edge_matching/previews/{iso3}_outside.png --cluster --label {first name column} --units {stage 2 file} --reference {admin0} --where "ST_Area(ST_Intersection(geometry, (SELECT ST_Union_Agg(geometry) FROM read_parquet('{admin0}')))) = 0"`.

   A remaining `clip-empty`, `unassigned` or `dropped_group` row is a unit
   still dropped, which is a defect: stop and report those units' count
   and names, and every parent unit, at each coarser level, whose units
   were all dropped (grouped by its code column, or its name column when
   it has no codes). Then ask the user to choose: continue without these
   units, or rerun stage 3 with a different admin0 the user puts in
   `00_shared/` (never propose one). Continue only on an explicit choice,
   and ask again when resuming at stage 4 before `04_codes/` has output.

   Render the output's largest `gap` and `detached-part` rows with
   `preview.py issues {issues} 03_edge_matching/previews/ --units {output} --reference {admin0} --kind {kind}`
   and check them against both base layers before accepting the output.

   A supplemental layer skips `edge-match`. Once the base's stage 3
   output exists, cut each supplemental unit to its parent there with
   `uv run <skill-dir>/scripts/supplemental.py clip {stage 2 supplemental} {stage 3 base} {clipped} --code-field {code column template}`,
   then run `topo-clean` on `{clipped}` into
   `03_edge_matching/{iso3}_admin{n}.parquet`. Show the user the units it
   reports dropped (no parent with that code, or nothing left inside it)
   and ask how to handle them before continuing.
4. [Codes](https://raw.githubusercontent.com/OCHA-DAP/topo-tools/main/docs/pages/4-codes/how-to.md)

   Show a few code values from each level of the file to code, and from
   the base-level file in `00a_old/` when present. Then:

   - `00a_old/` codes are P-codes in the dotted ISO3 format
     (`MLI.001.012`), or repeat the adm0 code at every level (`XAP`, an
     undivided area, which also needs
     `--root-code {ISO3} --delimiter . --min-width 3`): `code-update`, with
     that file as OLD. Before
     accepting the result, review the changelog's `modified` rows with the
     user. `--tau-same` (default 0.98) sets how closely a unit must keep
     its OLD shape to keep its code, and the changelog's `similarity`
     column shows each unit's value. A refinement such as a redrawn
     coastline or a re-matched border can fall below it, small units most
     often. Render those units over OLD and let the user decide: accept
     the new codes, or rerun with another `--tau-same`. Record the value
     used and why in `metadata.json`'s `admin_notes`.
   - Otherwise: `code-create --root-code {ISO3} --delimiter . --min-width 3`,
     adding `--source-codes copy` when the file has source codes
     (government codes, earlier COD-AB P-codes or another organisation's
     IDs).

   Pass the `--code-field`/`--name-field` templates in every case, so the
   output gets level 0's code column. If `code-create` stops on units with
   no source code and the same names, show them to the user and ask
   whether to merge them or tell them apart. Skip the guide's closing
   `code-detect` run: `package` runs it at stage 6.

   Code a supplemental layer with the same command and flags as the base,
   then run
   `uv run <skill-dir>/scripts/supplemental.py check {coded supplemental} {coded base} --code-field {code column template}`.
   It exits non-zero when a supplemental unit's coarser codes differ from
   the base unit holding it: show the user the units it lists and stop.
5. [Names](https://raw.githubusercontent.com/OCHA-DAP/topo-tools/main/docs/pages/5-names/how-to.md)

   Run `name-clean` on the base and on any supplemental layer, then read
   every name in each cleaned file, not only the flagged ones, in batches
   by parent unit. Judge each `warn` row and look
   for what the checks can't catch (typos, inconsistent spellings across
   levels or language columns, casing). Propose a fix per unit with its
   code, apply the ones the user approves, then re-check with `name-detect`.
   Write both reports as `.parquet`: `{iso3}_admin{n}_name_fixes.parquet`
   from `name-clean` and `{iso3}_admin{n}_name_issues.parquet` from the
   final `name-detect`. Then run
   `uv run <skill-dir>/scripts/adm0.py {iso3} {version}` with the stage 4
   templates. It writes admin0 names and the GAUL L0 code into the base and
   every supplemental layer: the official UN M49 names for the six UN
   languages, names for any other language, or an area not in M49, from
   `metadata.json`'s `adm0_names` (`{"sq": "..."}`), and the code as the
   admin0 code column's first sibling (`adm0_code1`), from `metadata.json`'s
   `adm0_srcid` when set, else `00a_old/`'s admin0 `adm0_srcid`. On a
   missing name or code, ask the user for it, add it to `metadata.json`,
   then rerun.
6. [Packaging](https://raw.githubusercontent.com/OCHA-DAP/topo-tools/main/docs/pages/6-packaging/how-to.md)

   Admin0 is always an output. Before the stage's first `package` call,
   clear `06_packaging/`, then package the name-cleaned file in
   `05_names/` as `{iso3}_admin{n}` (polygons, points and lines).
   Rerunning one stopped call doesn't clear it.

   When `00a_old/{iso3}_adminlines.parquet` exists, pass it to every
   `package` call with `--reference-lines`, so the admin0 lines carry their
   neighbour and `line_type`. `package` stops with an error when those
   lines no longer cover the new outline (the boundary changed since the
   previous release). Show the user the uncovered length it reports and ask
   whether to package without `--reference-lines`.

   When the source supplies its own label points (`metadata.json`'s
   `points_layer`), pass that file in `00b_new/` to every `package` call
   with `--reference-points`. Its matched points replace the generated
   ones, except points on their unit's centroid or on the generated spot.
   Show the user every error row of `{stem}_points_issues.parquet` and
   handle them like the other reports.

   When the source supplies capitals (`capitals_layer`), pass that file in
   `00b_new/` to the base's `package` call with `--capitals`, which writes
   `{iso3}_capitals.parquet` with the new codes and the represented unit's
   code in `loc_pcode`. Show the user every row of
   `{stem}_capitals_issues.parquet` and handle the error rows like the
   other reports.

   Package a supplemental layer at level `{n}` with
   `package --min-level {n} --no-block --output 06_packaging/supplemental/{iso3}_{x}.parquet`.
   Its `notch` errors are accepted: give the user their count and record
   it in `metadata.json`'s `caveats`. Show the user every other `error` row
   of its summary and leave its outputs in `supplemental/` until each is
   fixed and the call rerun, or the user accepts it. Then move its
   `{iso3}_admin{n}.parquet`, its issues reports and its validate summary
   up into `06_packaging/`, append its points to the
   base's with
   `COPY (FROM '06_packaging/{iso3}_points.parquet' UNION ALL BY NAME FROM '06_packaging/supplemental/{iso3}_points.parquet') TO '06_packaging/{iso3}_points_all.parquet' (FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL 15, GEOPARQUET_VERSION 'V2')`,
   replace `{iso3}_points.parquet` with that file, and delete the
   folder.

   `package` writes `{stem}_{stage}_issues.parquet` reports and
   `{stem}_validate_summary.csv` into `06_packaging/` and stops on any
   `error` row. Show the user every `error` row of the summary; once they
   are fixed, rerun, or once the user accepts them, rerun with
   `--no-block`.

   After packaging, except in a folder for another adm0 code (say it was
   skipped in the summary), compare the finest base layer
   `06_packaging/{iso3}_admin{N}.parquet` with
   `00a_old/{iso3}_admin{N}.parquet`, when it exists, with
   `topo-tools change {old} {new} 02_working/{iso3}/{version}/candidates/{iso3}_release_changelog.parquet --link-by-code`,
   and set `metadata.json`'s `update_type` to `minor` when every changelog
   row is `unchanged` or `renamed`, else `major`. Then run
   `uv run <skill-dir>/scripts/metadata.py {iso3} {version}`
   with `--code-field adm{n}_pcode`, from the workspace root. It
   writes `06_packaging/{iso3}_metadata.csv` and `{iso3}_metadata.parquet`
   with the
   [COD-AB metadata](https://raw.githubusercontent.com/OCHA-DAP/topo-tools/main/docs/pages/6-packaging/metadata.md)
   columns, from `metadata.json`, the
   `[tool.topo-tools-cod-ab]` table and the packaged layers, and exits
   non-zero when `source`, `contributor` or `methodology_dataset` is
   empty: ask for each, then rerun. Show the user
   the printed record and any open licence condition.

## Candidates

After stage 6, ask whether the result is about to be shared for review.
If not, stop: `06_packaging/` holds the result, and a rerun replaces it.
If so, export it as a release candidate (`rc`):

1. Set `{NN}` to the next candidate number after the highest in
   `03_outputs/{iso3}/{version}/`, starting at `01`. Never overwrite an
   existing candidate.
2. Write every layer parquet directly in `06_packaging/` (not any
   `_issues.parquet` report) as one layer of
   `03_outputs/{iso3}/{version}/{iso3}_{version}_rc{NN}.gdb` with
   `uv run <skill-dir>/scripts/convert.py to-gdb {gdb} {parquet}...`, and
   the metadata, when present, as a `metadata` table (`metadata={iso3}_metadata.parquet`).
3. Set `{changelog}` to the comparison with the previous release or
   candidate: for `rc01`, stage 6's
   `02_working/{iso3}/{version}/candidates/{iso3}_release_changelog.parquet`
   (none when `00a_old/` is absent); else run
   `topo-tools change {old} 06_packaging/{iso3}_admin{N}.parquet 02_working/{iso3}/{version}/candidates/{iso3}_rc{NN}_changelog.parquet --link-by-code`,
   `{old}` being the same layer from the previous candidate's GDB, written
   with
   `uv run <skill-dir>/scripts/convert.py to-parquet {previous gdb} 02_working/{iso3}/{version}/candidates/rc{MM}/`,
   `{MM}` being the previous candidate's number. Each run also writes
   `{changelog stem}_overlay.parquet` beside it.
4. Write `03_outputs/{iso3}/{version}/{iso3}_{version}_rc{NN}_review.gdb` with
   `convert.py to-gdb {gdb} {stage}={issues.parquet}... change={changelog stem}_overlay.parquet changelog={changelog}`,
   leaving out `change` and `changelog` when there's no `{changelog}`:
   each stage's issues file as a layer named after its stage without the
   number prefix (`schema`, `topology`, ...), with `schema` taking the
   `schema-detect` report, `schema_join` the `schema-join` one and `names`
   taking `{iso3}_admin{n}_name_fixes.parquet`, a file at any level other
   than that stage's base file (admin{N} from stage 3 on in a folder for
   another adm0 code) with `_admin{n}` appended (`schema_join_admin2`,
   `topology_admin4`), plus step 3's map layer as
   `change` and its table as `changelog`, and each `package` report in
   `06_packaging/` (`{stem}_schema_issues.parquet` and so on) as
   `validate_schema`, `validate_topo`, `validate_code` and
   `validate_name`, plus `validate_points` for
   `{stem}_points_issues.parquet` and `validate_capitals` for
   `{stem}_capitals_issues.parquet` and `validate_polygons_admin{n}` for
   `{iso3}_admin{n}_issues.parquet`, a supplemental layer's `package`
   stage reports with `_admin{n}` appended (`validate_topo_admin4`).

For a file returned by the reviewer (step 3 of Setup), ask which stage it
re-enters at, place it there as GeoParquet or CSV, and rerun from that
stage.
