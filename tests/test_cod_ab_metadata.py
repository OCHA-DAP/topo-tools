"""Tests for the cod-ab skill's standalone metadata.py script."""

import csv
import importlib.util
import json
import sys
from pathlib import Path

import duckdb
import pytest

_SCRIPT = (
    Path(__file__).parents[1] / "plugins/topo-tools/skills/cod-ab/scripts/metadata.py"
)


_SQUARE = "POLYGON ((0 0, 1 0, 1 1, 0 1, 0 0))"


def _write(conn, path, units, wkt):
    columns = ", ".join([*units[0], "wkt"])
    values = ", ".join(str((*row.values(), wkt)) for row in units)
    conn.execute(
        f"COPY (SELECT * EXCLUDE (wkt), ST_GeomFromText(wkt) AS geometry "
        f"FROM (VALUES {values}) AS t({columns})) TO '{path}'"
    )


def _run(tmp_path, monkeypatch, layers, units, *args, partial=None):
    """Write a workspace covering a unit square, run metadata.py and return the CSV row.

    partial adds one deeper layer covering a tenth of the square.
    """
    working = tmp_path / "02_working/zzz/v01"
    packaging = working / "06_packaging"
    packaging.mkdir(parents=True)
    level = len(units[0])
    with duckdb.connect() as conn:
        conn.execute("INSTALL spatial; LOAD spatial;")
        _write(conn, packaging / "zzz_admin0.parquet", [{"adm0_code": "Z"}], _SQUARE)
        _write(conn, packaging / f"zzz_admin{level}.parquet", units, _SQUARE)
        if partial:
            tenth = "POLYGON ((0 0, 0.1 0, 0.1 1, 0 1, 0 0))"
            _write(conn, packaging / f"zzz_admin{level + 1}.parquet", partial, tenth)
    record = {
        "source": "Survey office",
        "methodology_dataset": "Handed over by the survey office.",
        "source_layers": layers,
    }
    (working / "metadata.json").write_text(json.dumps(record))
    (tmp_path / "pyproject.toml").write_text(
        '[tool.topo-tools-cod-ab]\ncontributor = "OCHA"\n'
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["metadata.py", "zzz", "v01", *args])
    spec = importlib.util.spec_from_file_location("cod_ab_metadata", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.main()
    with (packaging / "zzz_metadata.csv").open(newline="") as f:
        return next(csv.DictReader(f))


@pytest.mark.parametrize(
    ("urls", "expected"),
    [
        ([None, None], ""),
        (
            ["https://example.org/a1", None, "https://example.org/a3"],
            "https://example.org/a1; https://example.org/a3",
        ),
    ],
    ids=["all-null", "mixed"],
)
def test_source_url_skips_null_urls(tmp_path, monkeypatch, urls, expected):
    layers = [{"level": n, "url": url} for n, url in enumerate(urls, 1)][::-1]
    row = _run(tmp_path, monkeypatch, layers, [{"adm1_code": "Z1"}])
    assert row["source_url"] == expected


@pytest.mark.parametrize(
    ("args", "expected"), [((), "2"), (("--code-field", "adm{n}_pcode"), "1")]
)
def test_admin_level_full_follows_code_field(tmp_path, monkeypatch, args, expected):
    units = [
        {"adm1_pcode": "Z1", "adm2_pcode": "Z101"},
        {"adm1_pcode": "Z1", "adm2_pcode": ""},
    ]
    layers = [{"level": 2, "url": "https://example.org/a2"}]
    row = _run(tmp_path, monkeypatch, layers, units, *args)
    assert row["admin_level_full"] == expected


def test_admin_level_full_skips_partial_level(tmp_path, monkeypatch):
    units = [{"adm1_code": "Z1", "adm2_code": "Z101"}]
    partial = [{"adm1_code": "Z1", "adm2_code": "Z101", "adm3_code": "Z10101"}]
    layers = [{"level": 3, "url": "https://example.org/a3"}]
    row = _run(tmp_path, monkeypatch, layers, units, partial=partial)
    assert (row["admin_level_full"], row["admin_level_max"]) == ("2", "3")


@pytest.mark.parametrize(("with_partial", "expected"), [(False, "2"), (True, "2")])
def test_admin_level_full_without_code_column(
    tmp_path, monkeypatch, with_partial, expected
):
    units = [{"adm1_code": "Z1", "adm2_code": "Z101"}]
    partial = [{"adm1_code": "Z1", "adm2_code": "Z101", "adm3_code": "Z10101"}]
    layers = [{"level": 2, "url": "https://example.org/a2"}]
    args = ("--code-field", "adm{n}_pcode")
    row = _run(
        tmp_path,
        monkeypatch,
        layers,
        units,
        *args,
        partial=partial if with_partial else None,
    )
    assert row["admin_level_full"] == expected
