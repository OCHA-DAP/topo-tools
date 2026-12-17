"""Tests for package-capitals and package --capitals."""

import duckdb
import pytest

from topo_tools.api.package import package
from topo_tools.api.package_capitals import package_capitals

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


def _capitals(path, rows):
    values = ", ".join(
        f"({level}, '{town}', '{a1}', {repr(a2) if a2 else 'NULL'}, "
        f"{repr(loc) if loc else 'NULL'}, ST_Point({x}, {y}))"
        for level, town, a1, a2, loc, x, y in rows
    )
    with _con() as conn:
        conn.execute(
            f"COPY (SELECT * FROM (VALUES {values}) AS t(adm_p_lvl, name, "
            f"adm1_pcode, adm2_pcode, loc_pcode, geom)) TO '{path}'"
        )


def _read(path, columns):
    with _con() as conn:
        return conn.execute(f"SELECT {columns} FROM '{path}' ORDER BY ALL").fetchall()


@pytest.fixture
def clean_capitals(tmp_path):
    path = tmp_path / "capitals.parquet"
    _capitals(
        path,
        [
            (1, "North", "p1", "a1", "g1", 2, 3),
            (1, "South", "p2", "b1", None, 3, 14),
            (2, "Town", "p1", "a2", None, 15, 5),  # centroid
            (2, "Town", "p1", "a2", None, 15, 5),  # exact copy
        ],
    )
    return path


def test_capitals_get_new_codes(polygons, clean_capitals, tmp_path):
    out = tmp_path / "out.parquet"
    package_capitals(polygons, clean_capitals, out, *_FIELDS)
    rows = _read(
        out,
        "adm_p_lvl, name, adm1_pcode, adm2_pcode, loc_pcode, loc_pcode1, "
        "ST_X(geometry), ST_Y(geometry)",
    )
    assert rows == [
        (1, "North", "P1", "A1", "P1", "g1", 2.0, 3.0),
        (1, "South", "P2", "B1", "P2", None, 3.0, 14.0),
        (2, "Town", "P1", "A2", "A2", None, 15.0, 5.0),
    ]
    with _con() as conn:
        columns = [r[0] for r in conn.execute(f"DESCRIBE FROM '{out}'").fetchall()]
    assert columns.index("loc_pcode") + 1 == columns.index("loc_pcode1")
    issues = _read(tmp_path / "out_issues.parquet", "kind, severity, level")
    assert issues == [("auto-placed", "warn", 2), ("duplicate-row", "warn", 2)]


def test_empty_location_code_has_no_sibling(polygons, tmp_path):
    capitals = tmp_path / "capitals.parquet"
    _capitals(capitals, [(1, "North", "p1", "a1", None, 2, 3)])
    out = tmp_path / "out.parquet"
    package_capitals(polygons, capitals, out, *_FIELDS)
    with _con() as conn:
        columns = [r[0] for r in conn.execute(f"DESCRIBE FROM '{out}'").fetchall()]
    assert "loc_pcode1" not in columns
    assert _read(out, "loc_pcode") == [("P1",)]


@pytest.fixture
def bad_capitals(tmp_path):
    path = tmp_path / "capitals.parquet"
    _capitals(
        path,
        [
            (1, "North", "p1", "a1", None, 2, 3),
            (1, "Other", "p1", "a2", None, 12, 3),  # second capital of p1
            (2, "Away", "p2", "b1", None, 12, 15),  # outside its unit
            (2, "Lost", "p2", "zz", None, 5, 15),  # unknown code
            (3, "Deep", "p1", "a1", None, 1, 1),  # level not packaged
        ],
    )
    return path


def test_capital_errors_block(polygons, bad_capitals, tmp_path):
    out = tmp_path / "out.parquet"
    with pytest.raises(ValueError, match="5 capital error"):
        package_capitals(polygons, bad_capitals, out, *_FIELDS)
    assert not out.exists()
    issues = _read(tmp_path / "out_issues.parquet", "kind, severity, level")
    assert issues == [
        ("duplicate", "error", 1),
        ("duplicate", "error", 1),
        ("level-not-packaged", "error", 3),
        ("outside-unit", "error", 2),
        ("unknown-code", "error", 2),
    ]


def test_no_block_keeps_every_capital(polygons, bad_capitals, tmp_path):
    out = tmp_path / "out.parquet"
    package_capitals(polygons, bad_capitals, out, *_FIELDS, block=False)
    assert _read(out, "name, loc_pcode") == [
        ("Away", "B1"),
        ("Deep", None),
        ("Lost", None),
        ("North", "P1"),
        ("Other", "P1"),
    ]


def test_package_writes_capitals(polygons, clean_capitals, tmp_path):
    package(
        polygons,
        str(tmp_path / "web" / "{x}.parquet"),
        *_FIELDS,
        capitals=clean_capitals,
        block=False,
    )
    assert _read(tmp_path / "web" / "capitals.parquet", "loc_pcode") == [
        ("A2",),
        ("P1",),
        ("P2",),
    ]
    assert (tmp_path / "web" / "admin2_capitals_issues.parquet").exists()
    summary = _read(
        tmp_path / "web" / "admin2_validate_summary.csv",
        "stage, kind, severity, count",
    )
    assert ("capitals", "auto-placed", "warn", 1) in summary
    assert ("capitals", "duplicate-row", "warn", 1) in summary
    assert not any(row[0] == "points" for row in summary)


@pytest.mark.parametrize(
    ("parents", "expected"),
    [(("a", "a", "b"), ["P1", "P1", "P2"]), (("x", "y", "z"), ["x", "y", "z"])],
)
def test_parent_code_found_by_nesting(polygons, tmp_path, caplog, parents, expected):
    caps, out = tmp_path / "capitals.parquet", tmp_path / "out.parquet"
    towns = [("a1", 2, 3), ("a2", 12, 3), ("b1", 2, 13)]
    _capitals(
        caps,
        [
            (2, f"Town {a2}", p, a2, None, x, y)
            for p, (a2, x, y) in zip(parents, towns, strict=True)
        ],
    )
    package_capitals(polygons, caps, out, *_FIELDS)
    rows = _read(out, "adm2_pcode, adm1_pcode")
    assert [r[1] for r in rows] == expected
    assert [r[0] for r in rows] == ["A1", "A2", "B1"]
    warned = "no single level-1 code column" in caplog.text
    assert warned == (expected[0] == "x")


def test_blank_column_never_nests(polygons, tmp_path, caplog):
    caps, out = tmp_path / "capitals.parquet", tmp_path / "out.parquet"
    _capitals(caps, [(2, "Town a1", "", "a1", None, 2, 3)])
    package_capitals(polygons, caps, out, *_FIELDS)
    assert _read(out, "adm1_pcode, loc_pcode") == [("", "A1")]
    assert "no single level-1 code column nests the level-2 codes ([])" in caplog.text


def test_code_on_several_units_goes_to_the_one_covering_the_capital(tmp_path, caplog):
    polygons = tmp_path / "admin2.parquet"
    values = ", ".join(
        f"('{p}', '{p}', '{p_old}', '{a}', '{a}', "
        f"'{a_old if p == 'P2' else 's'}', ST_GeomFromText('{w}'))"
        for p, p_old, a, a_old, w in _UNITS
    )
    with _con() as conn:
        conn.execute(
            f"COPY (SELECT * FROM (VALUES {values}) AS t(adm1_name, adm1_pcode, "
            f"adm1_pcode1, adm2_name, adm2_pcode, adm2_pcode1, geom)) TO '{polygons}'"
        )
    caps, out = tmp_path / "capitals.parquet", tmp_path / "out.parquet"
    _capitals(
        caps,
        [(1, "East", "p1", "s", None, 12, 3), (1, "North", "p2", "s", None, 2, 13)],
    )
    package_capitals(polygons, caps, out, *_FIELDS)
    assert _read(out, "name, adm2_pcode") == [("East", "A2"), ("North", "s")]
    assert "1 adm2_pcode value(s) match no single unit" in caplog.text


def test_admin_name_differing_from_its_unit_is_warned(tmp_path):
    polygons = tmp_path / "admin2.parquet"
    capitals = tmp_path / "capitals.parquet"
    with _con() as conn:
        conn.execute(f"""
            COPY (SELECT 'P1' AS adm1_name, 'P1' AS adm1_pcode,
                         'a' || i AS adm2_name, 'A' || i AS adm2_pcode,
                         ST_MakeEnvelope(i, 0, i + 1, 1) AS geom
                  FROM range(10) t(i)) TO '{polygons}'
        """)
        conn.execute(f"""
            COPY (SELECT 2 AS adm_p_lvl, 'Town' || i AS name,
                         CASE WHEN i = 0 THEN 'Q1' ELSE 'P1' END AS adm1_name,
                         'P1' AS adm1_pcode, 'A' || i AS adm2_pcode,
                         ST_Point(i + 0.2, 0.2) AS geom
                  FROM range(10) t(i)) TO '{capitals}'
        """)
    out = tmp_path / "out.parquet"
    package_capitals(polygons, capitals, out, *_FIELDS)
    assert _read(out, "adm1_name") == [("P1",)] * 9 + [("Q1",)]
    issues = _read(
        tmp_path / "out_issues.parquet",
        "kind, severity, level, pcode, supplied_name, unit_name",
    )
    assert issues == [("name-mismatch", "warn", 1, "P1", "Q1", "P1")]


def test_package_summary_counts_capital_errors(polygons, bad_capitals, tmp_path):
    package(
        polygons,
        str(tmp_path / "web" / "{x}.parquet"),
        *_FIELDS,
        capitals=bad_capitals,
        block=False,
    )
    summary = _read(
        tmp_path / "web" / "admin2_validate_summary.csv",
        "stage, kind, severity, count",
    )
    assert ("capitals", "duplicate", "error", 2) in summary


def test_package_summary_has_no_issues_row_for_clean_capitals(polygons, tmp_path):
    capitals = tmp_path / "capitals.parquet"
    _capitals(capitals, [(1, "North", "p1", "a1", None, 2, 3)])
    package(
        polygons,
        str(tmp_path / "web" / "{x}.parquet"),
        *_FIELDS,
        capitals=capitals,
        block=False,
    )
    summary = _read(
        tmp_path / "web" / "admin2_validate_summary.csv", "stage, count, reason"
    )
    assert ("capitals", 0, "no issues") in summary


def test_package_summary_ignores_a_stale_capitals_report(polygons, tmp_path):
    web = tmp_path / "web"
    web.mkdir()
    (web / "admin2_capitals_issues.parquet").write_bytes(b"stale")
    with pytest.raises(duckdb.IOException):
        package(
            polygons,
            str(web / "{x}.parquet"),
            *_FIELDS,
            capitals=tmp_path / "missing.parquet",
            block=False,
            overwrite=True,
        )
    summary = _read(web / "admin2_validate_summary.csv", "stage")
    assert ("capitals",) not in summary
