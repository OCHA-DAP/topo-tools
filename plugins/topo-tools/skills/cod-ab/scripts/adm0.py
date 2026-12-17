# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "duckdb",
# ]
# ///
"""Write the admin0 names and GAUL code into the stage 5 name-checked files, in place.

Run from the workspace root after the final name-detect:

    uv run <skill-dir>/scripts/adm0.py <iso3> <version> \
        [--code-field adm{n}_code] [--name-field adm{n}_name]

Names come from data/m49.csv for the six UN languages, and from
metadata.json's `adm0_names` for any other language or an area not in M49.
The GAUL L0 code, written as the admin0 code's first sibling, comes from the
previous release's admin0 `adm0_srcid`, or metadata.json's `adm0_srcid`.
"""

import argparse
import csv
import io
import json
import logging
import re
import sys
import urllib.request
from pathlib import Path

import duckdb

logging.basicConfig(format="%(message)s", level=logging.INFO)
log = logging.getLogger(__name__)

_M49_LOCAL = Path(__file__).resolve().parent.parent / "data" / "m49.csv"
_M49_URL = (
    "https://raw.githubusercontent.com/OCHA-DAP/topo-tools/main/"
    "plugins/topo-tools/skills/cod-ab/data/m49.csv"
)
_UN_LANGUAGES = ("ar", "zh", "en", "fr", "ru", "es")
_COPY = (
    "FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL 15, GEOPARQUET_VERSION 'V2'"
)


def m49_row(iso3: str) -> dict[str, str] | None:
    """Return the M49 row for iso3, or None for an area not in M49."""
    if _M49_LOCAL.exists():
        text = _M49_LOCAL.read_text(encoding="utf-8")
    else:
        with urllib.request.urlopen(_M49_URL, timeout=60) as response:
            text = response.read().decode("utf-8")
    rows = csv.DictReader(io.StringIO(text))
    return next((r for r in rows if r["iso3"] == iso3.upper()), None)


def named_files(working: Path, iso3: str, supplemental: list[int]) -> list[Path]:
    """Return the base and each supplemental {iso3}_admin{n}.parquet in 05_names/."""
    folder = working / "05_names"
    pattern = rf"{re.escape(iso3)}_admin(\d+)\.parquet"
    files = {
        int(m.group(1)): p
        for p in folder.glob("*.parquet")
        if (m := re.fullmatch(pattern, p.name))
    }
    base = sorted(set(files) - set(supplemental))
    missing = sorted(set(supplemental) - set(files))
    if len(base) != 1 or missing:
        sys.exit(
            f"expected one base {iso3}_admin{{n}}.parquet in {folder} plus "
            f"supplemental_levels {supplemental}, got {sorted(files.values())}"
        )
    return [files[n] for n in [*base, *sorted(supplemental)]]


def adm0_names(
    languages: list[str], m49: dict[str, str] | None, extra: dict[str, str]
) -> list[str]:
    """One admin0 name per language: M49 for UN languages, else metadata's own."""
    names = []
    for lang in languages:
        if m49 is not None and lang in _UN_LANGUAGES:
            if lang in extra:
                sys.exit(f"adm0_names[{lang!r}] is set, but M49 names {lang!r}")
            names.append(m49[f"name_{lang}"])
        elif extra.get(lang, "").strip():
            names.append(extra[lang].strip())
        else:
            sys.exit(f"no admin0 name for {lang!r}: add it to adm0_names")
    return names


def gaul_code(working: Path, iso3: str, record: dict) -> str:
    """Return metadata.json's `adm0_srcid`, else the previous release's one value."""
    given = record.get("adm0_srcid")
    if isinstance(given, int | str) and not isinstance(given, bool):
        if str(given).strip():
            return str(given).strip()
    elif given is not None:
        sys.exit(
            f"metadata.json's adm0_srcid must be text or a whole number: {given!r}"
        )
    old = working / "00a_old" / f"{iso3}_admin0.parquet"
    found = []
    columns = (
        [r[0] for r in duckdb.sql(f"DESCRIBE FROM '{old}'").fetchall()]
        if old.exists()
        else []
    )
    if "adm0_srcid" in columns:
        found = [
            r[0]
            for r in duckdb.sql(
                f"SELECT DISTINCT trim(adm0_srcid::VARCHAR) FROM '{old}' "
                "WHERE nullif(trim(adm0_srcid::VARCHAR), '') IS NOT NULL"
            ).fetchall()
        ]
    if len(found) != 1:
        sys.exit(
            f"no single adm0_srcid in {old} (found {found}): "
            "add the GAUL L0 code to metadata.json's adm0_srcid"
        )
    return found[0]


def _log_replaced(
    conn: duckdb.DuckDBPyConnection,
    path: Path,
    srcid: str,
    gaul: str,
    columns: list[str],
) -> None:
    """Warn about every value in srcid other than gaul, which replaces it."""
    if srcid not in columns:
        return
    replaced = [
        r[0]
        for r in conn.execute(
            f"SELECT DISTINCT \"{srcid}\"::VARCHAR FROM '{path}' "
            f'WHERE "{srcid}"::VARCHAR IS DISTINCT FROM ?',
            [gaul],
        ).fetchall()
    ]
    if replaced:
        log.warning("%s: %s %s replaced by %s", path.name, srcid, replaced, gaul)


def write_names(  # noqa: PLR0913
    path: Path,
    *,
    iso3: str,
    gaul: str,
    record: dict,
    m49: dict[str, str] | None,
    code_field: str,
    name_field: str,
) -> None:
    """Fill or add every admin0 name column and the GAUL code in one file."""
    conn = duckdb.connect()
    conn.execute("INSTALL spatial; LOAD spatial;")
    columns = [r[0] for r in conn.execute(f"DESCRIBE FROM '{path}'").fetchall()]
    name1 = name_field.format(n=1)
    level1_names = [c for c in columns if re.fullmatch(rf"{re.escape(name1)}\d*", c)]
    languages = record.get("name_languages", [])
    if len(languages) != len(level1_names):
        sys.exit(
            f"name_languages has {len(languages)} entries but {path.name} has "
            f"{len(level1_names)} level 1 name columns {level1_names}"
        )

    code0 = code_field.format(n=0)
    if code0 not in columns:
        sys.exit(f"{path.name} has no {code0!r}; run code-create with --code-field")
    codes = {
        r[0]
        for r in conn.execute(f"SELECT DISTINCT \"{code0}\" FROM '{path}'").fetchall()
    }
    allowed = {iso3.upper(), record.get("country_iso2", "").upper()}
    if m49 is not None:
        allowed |= {m49["iso2"], m49["iso3"]}
    if len(codes) != 1 or not codes <= allowed - {""}:
        sys.exit(f"{code0} holds {sorted(codes, key=str)}, expected one of {allowed}")

    name0 = name_field.format(n=0)
    targets = [name0 + c.removeprefix(name1) for c in level1_names]
    values = dict(
        zip(
            targets,
            adm0_names(languages, m49, record.get("adm0_names", {})),
            strict=True,
        )
    )
    srcid = f"{code0}1"
    values[srcid] = gaul
    _log_replaced(conn, path, srcid, gaul, columns)
    # Missing name columns go right before the code column, the GAUL code after it.
    select, params = [], []
    for column in columns:
        if column == srcid:
            continue
        added = [t for t in targets if t not in columns] if column == code0 else []
        after = [srcid] if column == code0 else []
        for name in [*added, column, *after]:
            if name in values:
                select.append(f'?::VARCHAR AS "{name}"')
                params.append(values[name])
            else:
                select.append(f'"{name}"')
    tmp = path.with_suffix(".tmp.parquet")
    conn.execute(
        f"COPY (SELECT {', '.join(select)} FROM '{path}') TO '{tmp}' ({_COPY})",
        params,
    )
    tmp.replace(path)
    for target in [*targets, srcid]:
        log.info("%s: %s = %s", path.name, target, values[target])


def main() -> None:
    """Fill or add every admin0 name column, exiting non-zero on any mismatch."""
    parser = argparse.ArgumentParser(description="Write admin0 names from M49.")
    parser.add_argument("iso3", help="Country ISO3 code (e.g. syr)")
    parser.add_argument("version", help="Dataset version (e.g. v01)")
    parser.add_argument("--code-field", default="adm{n}_code")
    parser.add_argument("--name-field", default="adm{n}_name")
    args = parser.parse_args()
    iso3 = args.iso3.lower()
    working = Path("02_working") / iso3 / args.version
    record = json.loads((working / "metadata.json").read_text(encoding="utf-8"))
    m49 = m49_row(iso3)
    gaul = gaul_code(working, iso3, record)
    for path in named_files(working, iso3, record.get("supplemental_levels", [])):
        write_names(
            path,
            iso3=iso3,
            gaul=gaul,
            record=record,
            m49=m49,
            code_field=args.code_field,
            name_field=args.name_field,
        )


if __name__ == "__main__":
    main()
