"""Tests for the cod-ab skill's standalone supplemental.py script."""

import importlib.util
from pathlib import Path

import duckdb
import pytest

_SCRIPT = (
    Path(__file__).parents[1]
    / "plugins/topo-tools/skills/cod-ab/scripts/supplemental.py"
)


@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("cod_ab_supplemental", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _box(x0, y0, x1, y1):
    return f"POLYGON (({x0} {y0}, {x1} {y0}, {x1} {y1}, {x0} {y1}, {x0} {y0}))"


def _write(path, rows):
    """Write rows of (codes dict, wkt) as GeoParquet."""
    columns = [*rows[0][0], "wkt"]
    values = ", ".join(str((*codes.values(), wkt)) for codes, wkt in rows)
    with duckdb.connect() as conn:
        conn.execute("INSTALL spatial; LOAD spatial;")
        conn.execute(
            f"COPY (SELECT * EXCLUDE (wkt), ST_GeomFromText(wkt) AS geometry "
            f"FROM (VALUES {values}) AS t({', '.join(columns)})) TO '{path}'"
        )


@pytest.fixture
def base(tmp_path):
    path = tmp_path / "base.parquet"
    _write(
        path,
        [
            ({"adm0_pcode": "Z", "adm1_pcode": "Z1"}, _box(0, 0, 1, 1)),
            ({"adm0_pcode": "Z", "adm1_pcode": "Z2"}, _box(1, 0, 2, 1)),
        ],
    )
    return path


def test_clip_cuts_to_parent_and_drops_orphans(script, tmp_path, base):
    supplemental = tmp_path / "supplemental.parquet"
    _write(
        supplemental,
        [
            (
                {"adm0_pcode": "Z", "adm1_pcode": "Z1", "adm2_pcode": "Z101"},
                _box(0.5, 0.2, 1.5, 0.4),
            ),
            (
                {"adm0_pcode": "Z", "adm1_pcode": "Z9", "adm2_pcode": "Z901"},
                _box(0.1, 0.1, 0.2, 0.2),
            ),
        ],
    )
    out = tmp_path / "out.parquet"
    script.clip(supplemental, base, out, "adm{n}_pcode")
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial;")
        rows = conn.execute(
            f"SELECT adm2_pcode, round(ST_XMax(geometry), 9) FROM '{out}'"
        ).fetchall()
    assert rows == [("Z101", 1.0)]


@pytest.mark.parametrize(("parent", "ok"), [("Z1", True), ("Z2", False)])
def test_check_compares_codes_with_holding_unit(script, tmp_path, base, parent, ok):
    supplemental = tmp_path / "supplemental.parquet"
    _write(
        supplemental,
        [
            (
                {"adm0_pcode": "Z", "adm1_pcode": parent, "adm2_pcode": "Z101"},
                _box(0.2, 0.2, 0.4, 0.4),
            )
        ],
    )
    if ok:
        script.check(supplemental, base, "adm{n}_pcode")
    else:
        with pytest.raises(SystemExit, match="1 supplemental unit"):
            script.check(supplemental, base, "adm{n}_pcode")
