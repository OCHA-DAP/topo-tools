"""Correctness + portability tests for the package_points() tool."""

import duckdb
import pytest
from click.testing import CliRunner

from topo_tools.api.package_points import package_points
from topo_tools.cli.main import cli

_STEPS = ["inputs", "points", "outputs"]

_ROWS = [
    {
        "adm1_pcode": "P1",
        "adm2_pcode": "A1",
        "wkt": "POLYGON((0 0, 0 10, 10 10, 10 0, 0 0))",
    },
    {
        "adm1_pcode": "P1",
        "adm2_pcode": "A2",
        "wkt": "POLYGON((10 0, 10 10, 20 10, 20 0, 10 0))",
    },
    {
        "adm1_pcode": "P2",
        "adm2_pcode": "B1",
        "wkt": "POLYGON((0 10, 0 20, 10 20, 10 10, 0 10))",
    },
]

_STATUS_BY_ADM2 = {"A1": "Urban", "A2": "Rural", "B1": "Urban"}
_ROWS_WITH_STATUS = [
    {**r, "office_status": _STATUS_BY_ADM2[r["adm2_pcode"]]} for r in _ROWS
]

_ROWS_WITH_COUNTRY = [{"adm0_pcode": "Z", "adm0_name": "Zed", **r} for r in _ROWS]

_ROWS_WORD_ANCHORED = [
    {"state_code": r["adm1_pcode"], "county_code": r["adm2_pcode"], "wkt": r["wkt"]}
    for r in _ROWS
]
_ROWS_WORD_ANCHORED_WITH_COUNTRY = [
    {"country_code": "Z", "country_name": "Zed", **r} for r in _ROWS_WORD_ANCHORED
]


def _sql_literal(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, str):
        return f"'{value}'"
    return str(value)


def _write_synthetic(path, rows: list[dict]) -> None:
    cols = [k for k in rows[0] if k != "wkt"]
    col_list = ", ".join([*cols, "geom"])
    values = ", ".join(
        "("
        + ", ".join(_sql_literal(r[c]) for c in cols)
        + f", ST_GeomFromText('{r['wkt']}'))"
        for r in rows
    )
    with duckdb.connect() as conn:
        conn.execute("INSTALL spatial; LOAD spatial;")
        conn.execute(
            f"CREATE TABLE synth AS SELECT * FROM (VALUES {values}) AS t({col_list})"
        )
        conn.execute(f"COPY synth TO '{path}'")


@pytest.fixture
def admin2_input(tmp_path):
    path = tmp_path / "admin2.parquet"
    _write_synthetic(path, _ROWS)
    return path


@pytest.fixture
def admin2_input_with_status(tmp_path):
    path = tmp_path / "admin2_status.parquet"
    _write_synthetic(path, _ROWS_WITH_STATUS)
    return path


@pytest.fixture
def admin2_input_with_country(tmp_path):
    path = tmp_path / "admin2_country.parquet"
    _write_synthetic(path, _ROWS_WITH_COUNTRY)
    return path


@pytest.fixture
def word_anchored_input_with_country(tmp_path):
    path = tmp_path / "word_anchored_country.parquet"
    _write_synthetic(path, _ROWS_WORD_ANCHORED_WITH_COUNTRY)
    return path


def test_auto_detected_code_uses_source_naming_and_drops_finest_only_attribute(
    admin2_input_with_status, tmp_path
):
    """Every level's own code shares one column; a non-generalizing attribute drops."""
    output_path = tmp_path / "points.parquet"
    package_points(admin2_input_with_status, output_path, overwrite=True)

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        columns = {
            row[0]
            for row in conn.execute(
                f"DESCRIBE SELECT * FROM '{output_path}'"
            ).fetchall()
        }
        level1_pcode = conn.execute(
            f"SELECT pcode FROM '{output_path}' WHERE level = 1 ORDER BY pcode"
        ).fetchall()
        level2_pcode = conn.execute(
            f"SELECT pcode FROM '{output_path}' WHERE level = 2 ORDER BY pcode"
        ).fetchall()
    assert {"pcode", "level", "geometry"} <= columns
    assert "adm1_pcode" not in columns
    assert "adm2_pcode" not in columns
    assert "office_status" not in columns
    assert level1_pcode == [("P1",), ("P2",)]
    assert level2_pcode == [("A1",), ("A2",), ("B1",)]


def test_auto_detected_constant_root_becomes_its_own_level_zero_row(
    admin2_input_with_country, tmp_path
):
    """A whole-file-constant family (e.g. adm0_*) gets its own row, no adm0_* column."""
    output_path = tmp_path / "points.parquet"
    package_points(admin2_input_with_country, output_path, overwrite=True)

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        columns = {
            row[0]
            for row in conn.execute(
                f"DESCRIBE SELECT * FROM '{output_path}'"
            ).fetchall()
        }
        level0 = conn.execute(f"""
            SELECT pcode, name FROM '{output_path}' WHERE level = 0
        """).fetchall()
        other_levels = conn.execute(f"""
            SELECT DISTINCT pcode, name FROM '{output_path}'
            WHERE level != 0 AND pcode IN ('Z', 'P1', 'P2')
            ORDER BY pcode
        """).fetchall()
    assert not {"adm0_pcode", "adm0_name"} & columns
    assert level0 == [("Z", "Zed")]
    assert other_levels == [("P1", None), ("P2", None)]


def test_word_anchored_constant_root_becomes_its_own_level_zero_row(
    word_anchored_input_with_country, tmp_path
):
    """A word-anchored constant family (e.g. country_*) also gets its own row."""
    output_path = tmp_path / "points.parquet"
    package_points(word_anchored_input_with_country, output_path, overwrite=True)

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        columns = {
            row[0]
            for row in conn.execute(
                f"DESCRIBE SELECT * FROM '{output_path}'"
            ).fetchall()
        }
        level0 = conn.execute(f"""
            SELECT code, name FROM '{output_path}' WHERE level = 0
        """).fetchall()
        other_levels = conn.execute(f"""
            SELECT DISTINCT code, name FROM '{output_path}'
            WHERE level != 0 AND code IN ('Z', 'P1', 'P2')
            ORDER BY code
        """).fetchall()
    assert not {"country_code", "country_name", "state_code", "county_code"} & columns
    assert level0 == [("Z", "Zed")]
    assert other_levels == [("P1", None), ("P2", None)]


@pytest.mark.parametrize("with_names", [True, False])
def test_bare_constant_root_code_lands_under_code(tmp_path, with_names):
    """A bare `adm0` root column pairs with the finer bare codes, never `name`."""
    rows = [
        {
            "adm0": "Z",
            **({"adm0_name": "Zed"} if with_names else {}),
            "adm1": r["adm1_pcode"],
            **({"adm1_name": f"n{r['adm1_pcode']}"} if with_names else {}),
            "adm2": r["adm2_pcode"],
            **({"adm2_name": f"n{r['adm2_pcode']}"} if with_names else {}),
            "wkt": r["wkt"],
        }
        for r in _ROWS
    ]
    input_path = tmp_path / "bare.parquet"
    _write_synthetic(input_path, rows)
    output_path = tmp_path / "points.parquet"
    package_points(input_path, output_path)

    with duckdb.connect() as conn:
        level0 = conn.execute(f"""
            SELECT columns('^(code|name)$') FROM '{output_path}' WHERE level = 0
        """).fetchall()
    assert level0 == ([("Z", "Zed")] if with_names else [("Z",)])


def test_cli_help():
    result = CliRunner().invoke(cli, ["package-points", "--help"])
    assert result.exit_code == 0
    assert "label point" in result.output
    assert "Examples:" in result.output


def test_row_count_matches_units_per_level(admin2_input, tmp_path):
    output_path = tmp_path / "points.parquet"
    package_points(
        admin2_input,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        counts = dict(
            conn.execute(
                f"SELECT level, COUNT(*) FROM '{output_path}' GROUP BY level"
            ).fetchall()
        )
    expected_level1_count = 2
    expected_level2_count = 3
    assert counts == {1: expected_level1_count, 2: expected_level2_count}


def test_every_point_covered_by_its_own_polygon(admin2_input, tmp_path):
    output_path = tmp_path / "points.parquet"
    package_points(
        admin2_input,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        uncovered = conn.execute(f"""
            SELECT COUNT(*) FROM '{output_path}' p
            JOIN '{admin2_input}' src
              ON src.adm2_pcode IS NOT DISTINCT FROM p.pcode
            WHERE p.level = 2
              AND NOT ST_Covers(ST_SetCRS(src.geom, 'OGC:CRS84'), p.geometry)
        """).fetchone()[0]
    assert uncovered == 0


def test_own_level_code_is_generic_no_ancestor_column(admin2_input, tmp_path):
    """Every level's own code lands in one shared column, no numbered ancestor."""
    output_path = tmp_path / "points.parquet"
    package_points(
        admin2_input,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        columns = {
            row[0]
            for row in conn.execute(
                f"DESCRIBE SELECT * FROM '{output_path}'"
            ).fetchall()
        }
    assert {"pcode", "level", "geometry"} <= columns
    assert "adm1_pcode" not in columns
    assert "adm2_pcode" not in columns


def test_explicit_schema_keeps_own_level_siblings_drops_ancestors(tmp_path):
    """Each point carries only its own level's code/name/siblings and depth."""
    rows = [
        {
            "adm0_id": "Z",
            "adm0_name": "Zed",
            "adm0_name1": "Zedd",
            "adm0_pcode": "ZZ",
            "adm1_id": r["adm1_pcode"],
            "adm1_name": f"n{r['adm1_pcode']}",
            "adm1_name1": f"m{r['adm1_pcode']}",
            "adm1_pcode": f"x{r['adm1_pcode']}",
            "adm2_id": r["adm2_pcode"],
            "adm2_name": f"n{r['adm2_pcode']}",
            "adm2_name1": f"m{r['adm2_pcode']}",
            "adm2_pcode": f"x{r['adm2_pcode']}",
            "valid_on": "2020-01-01",
            "wkt": r["wkt"],
        }
        for r in _ROWS
    ]
    input_path = tmp_path / "admin2.parquet"
    output_path = tmp_path / "points.parquet"
    _write_synthetic(input_path, rows)
    package_points(
        input_path, output_path, name_field="adm{n}_name", code_field="adm{n}_id"
    )
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        columns = [
            r[0]
            for r in conn.execute(f"DESCRIBE SELECT * FROM '{output_path}'").fetchall()
        ]
        out = conn.execute(f"""
            SELECT level, id, name, name1, pcode FROM '{output_path}'
            ORDER BY level, id
        """).fetchall()
    assert columns == ["geometry", "id", "name", "name1", "pcode", "level"]
    assert out == [
        (0, "Z", "Zed", "Zedd", "ZZ"),
        (1, "P1", "nP1", "mP1", "xP1"),
        (1, "P2", "nP2", "mP2", "xP2"),
        (2, "A1", "nA1", "mA1", "xA1"),
        (2, "A2", "nA2", "mA2", "xA2"),
        (2, "B1", "nB1", "mB1", "xB1"),
    ]


def test_unanchored_level_writes_generic_code_and_name(tmp_path):
    """A level with no naming anchor writes its code and name as code/name."""
    rows = [
        {
            "adm0_pcode": "Z",
            "adm0_name": "Zed",
            "adm1_pcode": r["adm2_pcode"],
            "adm1_name": f"n{r['adm2_pcode']}",
            "valid_on": "2020",
            "wkt": r["wkt"],
        }
        for r in _ROWS
    ]
    input_path = tmp_path / "admin1.parquet"
    output_path = tmp_path / "points.parquet"
    _write_synthetic(input_path, rows)
    package_points(input_path, output_path)
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        result = conn.execute(
            f"SELECT * EXCLUDE geometry FROM '{output_path}' ORDER BY ALL"
        )
        columns = [d[0] for d in result.description]
        out = result.fetchall()
    assert columns == ["code", "name", "level"]
    assert out == [("A1", "nA1", 1), ("A2", "nA2", 1), ("B1", "nB1", 1)]


def test_min_level_above_every_level_raises(admin2_input, tmp_path):
    with pytest.raises(ValueError, match="no admin level at or above min_level 9"):
        package_points(admin2_input, tmp_path / "points.parquet", min_level=9)


def test_custom_depth_column(admin2_input, tmp_path):
    output_path = tmp_path / "points.parquet"
    package_points(
        admin2_input,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        depth_column="adm_lvl",
        overwrite=True,
    )
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        columns = {
            row[0]
            for row in conn.execute(
                f"DESCRIBE SELECT * FROM '{output_path}'"
            ).fetchall()
        }
    assert "adm_lvl" in columns
    assert "level" not in columns


def test_existing_depth_column_replaced(tmp_path):
    rows = [{**r, "level": 9} for r in _ROWS]
    input_path = tmp_path / "admin2.parquet"
    output_path = tmp_path / "points.parquet"
    _write_synthetic(input_path, rows)
    package_points(
        input_path,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
    )
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        rows = conn.execute(
            f"SELECT pcode, level FROM '{output_path}' ORDER BY pcode"
        ).fetchall()
    assert rows == [("A1", 2), ("A2", 2), ("B1", 2), ("P1", 1), ("P2", 1)]


def test_filled_down_unit_gets_no_finer_point(tmp_path):
    undivided = {**_ROWS[2], "adm2_pcode": "P2", "adm2_name": "Province2"}
    rows = [{**r, "level": 2} for r in _ROWS[:2]] + [{**undivided, "level": 1}]
    input_path = tmp_path / "filled.parquet"
    output_path = tmp_path / "points.parquet"
    _write_synthetic(input_path, rows)
    package_points(input_path, output_path)
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        rows = conn.execute(
            f"SELECT pcode, level FROM '{output_path}' ORDER BY level, pcode"
        ).fetchall()
    assert rows == [("P1", 1), ("P2", 1), ("A1", 2), ("A2", 2)]


def test_level_of_only_filled_down_units_gets_no_points(tmp_path):
    rows = [
        {**r, "adm1_name": r["adm1_pcode"], "adm2_name": r["adm2_pcode"], "level": 1}
        for r in _ROWS
    ]
    input_path = tmp_path / "filled.parquet"
    output_path = tmp_path / "points.parquet"
    _write_synthetic(input_path, rows)
    package_points(
        input_path,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
    )
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        rows = conn.execute(
            f"SELECT pcode, level FROM '{output_path}' ORDER BY pcode"
        ).fetchall()
    assert rows == [("P1", 1), ("P2", 1)]


def test_every_selected_level_filled_down_raises(tmp_path):
    rows = [
        {**r, "adm1_name": r["adm1_pcode"], "adm2_name": r["adm2_pcode"], "level": 1}
        for r in _ROWS
    ]
    input_path = tmp_path / "filled.parquet"
    _write_synthetic(input_path, rows)
    with pytest.raises(ValueError, match="no units at or above any selected level"):
        package_points(
            input_path,
            tmp_path / "points.parquet",
            name_field="adm{n}_name",
            code_field="adm{n}_pcode",
            min_level=2,
        )


def test_step_reuse(admin2_input, tmp_path):
    output_path = tmp_path / "points.parquet"
    work_dir = tmp_path / "work"
    for step in _STEPS:
        package_points(
            admin2_input,
            output_path,
            name_field="adm{n}_name",
            code_field="adm{n}_pcode",
            tmp_dir=work_dir,
            step=step,
            overwrite=True,
        )
    assert output_path.exists()


def test_default_output_path(admin2_input):
    package_points(
        admin2_input,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        overwrite=True,
    )
    expected = admin2_input.with_stem(admin2_input.stem + "_points")
    assert expected.exists()


def test_cli_overwrite_false_raises_on_existing_output(admin2_input, tmp_path):
    output_path = tmp_path / "points.parquet"
    output_path.touch()
    result = CliRunner().invoke(
        cli,
        [
            "package-points",
            str(admin2_input),
            str(output_path),
            "--name-field",
            "adm{n}_name",
            "--code-field",
            "adm{n}_pcode",
            "--overwrite=false",
        ],
    )
    assert result.exit_code != 0
    assert "output already exists" in result.output


def test_generic_name_clash_raises(tmp_path):
    """Two auto-detected families reducing to one name raise, never `name_1`."""
    rows = [
        {
            "adm1_pcode": parent,
            "adm1_name": parent.lower(),
            "adm1name": f"{parent.lower()}x",
            "adm2_pcode": f"{parent}A{j}",
            "adm2_name": f"n{parent}{j}",
            "adm2name": f"n{parent}{j}x",
            "wkt": f"POLYGON(({x} 0,{x} 10,{x + 10} 10,{x + 10} 0,{x} 0))",
        }
        for parent, xs in (("P1", [0, 10]), ("P2", [20, 30]))
        for j, x in enumerate(xs)
    ]
    input_path = tmp_path / "in.parquet"
    _write_synthetic(input_path, rows)
    with pytest.raises(ValueError, match="reduces to unusable name 'name'"):
        package_points(input_path, tmp_path / "points.parquet")
