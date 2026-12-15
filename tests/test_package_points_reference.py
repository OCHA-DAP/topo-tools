"""Tests for package-points' --reference-points step."""

import duckdb
import pytest

from topo_tools.api.package_points import package_points

_FIELDS = ("adm{n}_name", "adm{n}_pcode")
_UNITS = [
    ("P1", "p1", "A1", "a1", "POLYGON((0 0, 10 0, 10 10, 0 10, 0 0))"),
    ("P1", "p1", "A2", "a2", "POLYGON((10 0, 20 0, 20 10, 10 10, 10 0))"),
    ("P2", "p2", "B1", "b1", "POLYGON((0 10, 10 10, 10 20, 0 20, 0 10))"),
]


def _con():
    conn = duckdb.connect()
    conn.execute("INSTALL spatial; LOAD spatial;")
    return conn


@pytest.fixture
def polygons(tmp_path):
    path = tmp_path / "admin2.parquet"
    values = ", ".join(
        f"('{p}', '{p}', '{p_old}', '{a}', '{a}', '{a_old}', ST_GeomFromText('{w}'))"
        for p, p_old, a, a_old, w in _UNITS
    )
    with _con() as conn:
        conn.execute(
            f"COPY (SELECT * FROM (VALUES {values}) AS t(adm1_name, adm1_pcode, "
            f"adm1_pcode1, adm2_name, adm2_pcode, adm2_pcode1, geom)) TO '{path}'"
        )
    return path


def _generated(polygons, tmp_path, level, code):
    out = tmp_path / "generated.parquet"
    package_points(polygons, out, *_FIELDS)
    with _con() as conn:
        return conn.execute(
            f"SELECT ST_X(geometry), ST_Y(geometry) FROM '{out}' "
            f"WHERE level = {level} AND pcode = '{code}'"
        ).fetchall()[0]


def _reference(path, rows):
    values = ", ".join(
        f"({level}, '{a1}', {repr(a2) if a2 else 'NULL'}, ST_Point({x}, {y}))"
        for level, a1, a2, x, y in rows
    )
    with _con() as conn:
        conn.execute(
            f"COPY (SELECT * FROM (VALUES {values}) AS t(admin_level, adm1_pcode, "
            f"adm2_pcode, geom)) TO '{path}'"
        )


@pytest.fixture
def reference(polygons, tmp_path):
    mic = _generated(polygons, tmp_path, 1, "P2")
    path = tmp_path / "points.parquet"
    _reference(
        path,
        [
            (2, "p1", "a1", 2, 3),  # hand-placed
            (2, "p1", "a2", 15, 5),  # centroid
            (2, "p2", "b1", 12, 15),  # outside its unit
            (2, "p2", "zz", 5, 15),  # unknown code
            (1, "p1", None, 3, 4),  # two points for one unit
            (1, "p1", None, 4, 4),
            (1, "p2", None, *mic),  # at the generated spot
            (3, "p1", "a1", 1, 1),  # level not packaged
        ],
    )
    return path


def test_reference_errors_block(polygons, reference, tmp_path):
    out = tmp_path / "out.parquet"
    with pytest.raises(ValueError, match="4 reference point error"):
        package_points(polygons, out, *_FIELDS, reference_points=reference)
    assert not out.exists()
    assert (tmp_path / "out_issues.parquet").exists()


def test_reference_points_replace_generated(polygons, reference, tmp_path):
    out = tmp_path / "out.parquet"
    package_points(polygons, out, *_FIELDS, reference_points=reference, block=False)
    with _con() as conn:
        placed = conn.execute(
            f"SELECT level, pcode, placement, ST_X(geometry), ST_Y(geometry) "
            f"FROM '{out}' ORDER BY level, pcode"
        ).fetchall()
        issues = conn.execute(
            f"SELECT kind, severity, level, source_code "
            f"FROM '{tmp_path / 'out_issues.parquet'}' ORDER BY ALL"
        ).fetchall()
    assert [(lvl, code, p) for lvl, code, p, _, _ in placed] == [
        (1, "P1", "generated"),
        (1, "P2", "generated"),
        (2, "A1", "supplied"),
        (2, "A2", "generated"),
        (2, "B1", "generated"),
    ]
    assert placed[2][3:] == (2.0, 3.0)
    assert issues == [
        ("auto-placed", "warn", 1, "p2"),
        ("auto-placed", "warn", 2, "a2"),
        ("duplicate", "error", 1, "p1"),
        ("duplicate", "error", 1, "p1"),
        ("outside-unit", "error", 2, "b1"),
        ("unknown-code", "error", 2, "zz"),
    ]


def test_numbered_id_column_is_not_the_level(polygons, reference, tmp_path):
    with_id = tmp_path / "with_id.parquet"
    with _con() as conn:
        conn.execute(
            f"COPY (SELECT row_number() OVER ()::INTEGER AS objectid, * "
            f"FROM '{reference}') TO '{with_id}'"
        )
    out = tmp_path / "out.parquet"
    package_points(polygons, out, *_FIELDS, reference_points=with_id, block=False)
    with _con() as conn:
        supplied = conn.execute(
            f"SELECT pcode FROM '{out}' WHERE placement = 'supplied'"
        ).fetchall()
    assert supplied == [("A1",)]
