"""Portability smoke tests for the standalone fill() tool."""

import duckdb
import pytest
from click.testing import CliRunner

from topo_tools.api.schema_fill import fill
from topo_tools.cli.main import cli
from topo_tools.core.dissolve import _01_inputs as _dissolve_inputs
from topo_tools.core.dissolve import _02_dissolve as _dissolve_stage
from topo_tools.core.io import export_geometry_table

_STEPS = ["inputs", "fill", "outputs"]
_LEVEL_1, _LEVEL_2, _LEVEL_3 = 1, 2, 3

_LEAF_ROWS = [
    {
        "adm1_code": "AA",
        "adm1_name": "Country A",
        "adm2_code": "AA01",
        "adm2_name": "Prov1",
        "adm3_code": "AA0101",
        "adm3_name": "Dist1",
        "wkt": "POLYGON((0 0, 1 0, 1 1, 0 1, 0 0))",
    },
    {
        "adm1_code": "AA",
        "adm1_name": "Country A",
        "adm2_code": "AA01",
        "adm2_name": "Prov1",
        "adm3_code": "AA0102",
        "adm3_name": "Dist2",
        "wkt": "POLYGON((1 0, 2 0, 2 1, 1 1, 1 0))",
    },
    {
        "adm1_code": "AA",
        "adm1_name": "Country A",
        "adm2_code": "AA02",
        "adm2_name": "Prov2",
        "adm3_code": None,
        "adm3_name": None,
        "wkt": "POLYGON((0 1, 1 1, 1 2, 0 2, 0 1))",
    },
    {
        "adm1_code": "BB",
        "adm1_name": "Country B",
        "adm2_code": None,
        "adm2_name": None,
        "adm3_code": None,
        "adm3_name": None,
        "wkt": "POLYGON((5 5, 6 5, 6 6, 5 6, 5 5))",
    },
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


def _fetch(path):
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        rows = conn.execute(
            f"SELECT * EXCLUDE (geometry) FROM '{path}' ORDER BY adm1_code, "
            "adm2_code, adm3_code"
        ).fetchall()
        cols = [d[0] for d in conn.description]
    keys = [cols.index(c) for c in ("adm1_code", "adm2_code", "adm3_code")]
    return cols, {tuple(r[i] for i in keys): r for r in rows}


@pytest.fixture
def leaf_input(tmp_path):
    path = tmp_path / "leaf.parquet"
    _write_synthetic(path, _LEAF_ROWS)
    return path


@pytest.fixture
def admin1_only_input(tmp_path):
    path = tmp_path / "leaf1.parquet"
    rows = [
        {"adm1_code": "AA", "adm1_name": "Country A", "wkt": _LEAF_ROWS[0]["wkt"]},
        {"adm1_code": "BB", "adm1_name": "Country B", "wkt": _LEAF_ROWS[-1]["wkt"]},
    ]
    _write_synthetic(path, rows)
    return path


def test_cli_help():
    result = CliRunner().invoke(cli, ["schema-fill", "--help"])
    assert result.exit_code == 0
    assert "Fill each row's empty finer admin columns" in result.output


def test_fills_down_and_stamps_depth(leaf_input, tmp_path):
    output_path = tmp_path / "out.parquet"
    fill(leaf_input, output_path=output_path, overwrite=True)

    cols, by_code = _fetch(output_path)
    assert "level" in cols
    lvl = cols.index("level")
    name3 = cols.index("adm3_name")

    row_aa0101 = by_code[("AA", "AA01", "AA0101")]
    assert row_aa0101[lvl] == _LEVEL_3

    row_aa02 = by_code[("AA", "AA02", "AA02")]
    assert row_aa02[lvl] == _LEVEL_2
    assert row_aa02[name3] == "Prov2"

    row_bb = by_code[("BB", "BB", "BB")]
    assert row_bb[lvl] == _LEVEL_1
    assert row_bb[name3] == "Country B"


def test_keeps_input_column_order(tmp_path):
    input_path, output_path = tmp_path / "in.parquet", tmp_path / "out.parquet"
    order = ["adm3_name", "adm3_code", "adm2_name", "adm2_code", "adm1_name"]
    _write_synthetic(
        input_path,
        [{c: r[c] for c in [*order, "adm1_code", "wkt"]} for r in _LEAF_ROWS],
    )
    fill(input_path, output_path=output_path, overwrite=True)
    cols, _ = _fetch(output_path)
    assert cols == [*order, "adm1_code", "level"]


def test_extends_to_a_single_level(admin1_only_input, tmp_path):
    output_path = tmp_path / "out1.parquet"
    fill(admin1_only_input, output_path=output_path, overwrite=True)

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        rows = conn.execute(
            f"SELECT adm1_code, level FROM '{output_path}' ORDER BY adm1_code"
        ).fetchall()
    assert rows == [("AA", 1), ("BB", 1)]


def test_missing_level_column_raises(tmp_path):
    """adm2_name alone must not pass as a code, even though it varies by row."""
    path = tmp_path / "missing_level.parquet"
    renamed = {"Prov1": "Providence", "Prov2": "Piedmont"}
    rows = [
        {
            k: (renamed.get(v, v) if k == "adm2_name" else v)
            for k, v in row.items()
            if k != "adm2_code"
        }
        for row in _LEAF_ROWS
    ]
    _write_synthetic(path, rows)
    with pytest.raises(ValueError, match="missing code column"):
        fill(path, overwrite=True)


def test_default_output_path(leaf_input):
    fill(leaf_input, overwrite=True)
    assert leaf_input.with_stem(leaf_input.stem + "_fill").exists()


def test_steps(leaf_input, tmp_path):
    output_path = tmp_path / "steps_out.parquet"
    work_dir = tmp_path / "work"
    for step in _STEPS:
        fill(
            leaf_input,
            output_path=output_path,
            tmp_dir=work_dir,
            step=step,
            overwrite=True,
        )
    assert output_path.exists()


def test_custom_target_schema(tmp_path):
    rows = [
        {
            "level1_id": "X1",
            "level1_name": "Region1",
            "level2_id": "X101",
            "level2_name": "District1",
            "wkt": "POLYGON((0 0, 1 0, 1 1, 0 1, 0 0))",
        },
    ]
    input_path = tmp_path / "custom_leaf.parquet"
    _write_synthetic(input_path, rows)

    output_path = tmp_path / "custom_out.parquet"
    fill(
        input_path,
        name_field="level{n}_name",
        code_field="level{n}_id",
        output_path=output_path,
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        cols = {
            row[0]
            for row in conn.execute(
                f"DESCRIBE SELECT * FROM '{output_path}'"
            ).fetchall()
        }
    assert "level" in cols


def test_mismatched_name_code_prefixes_both_fill(tmp_path):
    """name_field and code_field with unrelated prefixes must both cascade."""
    rows = [
        {
            "GID_1": "X1",
            "NAME_1": "Region1",
            "GID_2": "X101",
            "NAME_2": "District1",
            "wkt": "POLYGON((0 0, 1 0, 1 1, 0 1, 0 0))",
        },
        {
            "GID_1": "X1",
            "NAME_1": "Region1",
            "GID_2": "X102",
            "NAME_2": None,
            "wkt": "POLYGON((0 1, 1 1, 1 2, 0 2, 0 1))",
        },
    ]
    input_path = tmp_path / "gadm_leaf.parquet"
    _write_synthetic(input_path, rows)

    output_path = tmp_path / "gadm_out.parquet"
    fill(
        input_path,
        name_field="NAME_{n}",
        code_field="GID_{n}",
        output_path=output_path,
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        result = conn.execute(
            f"SELECT NAME_2, level FROM '{output_path}' ORDER BY GID_2"
        ).fetchall()
    assert result == [("District1", _LEVEL_2), (None, _LEVEL_2)]


def test_custom_depth_column_name(leaf_input, tmp_path):
    output_path = tmp_path / "custom_depth_out.parquet"
    fill(leaf_input, output_path=output_path, overwrite=True, depth_column="my_depth")

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        cols = {
            row[0]
            for row in conn.execute(
                f"DESCRIBE SELECT * FROM '{output_path}'"
            ).fetchall()
        }
    assert "my_depth" in cols
    assert "level" not in cols


def test_fills_fieldmaps_shaped_column_family_set(tmp_path):
    """adm{n}_id/_src/_name/_name1/_name2 (fieldmaps' own convention) all cascade."""
    rows = [
        {
            "adm1_id": "AA",
            "adm1_src": "src-AA",
            "adm1_name": "Country A",
            "adm1_name1": "Country A (fr)",
            "adm1_name2": "Country A (es)",
            "adm2_id": "AA01",
            "adm2_src": "src-AA01",
            "adm2_name": "Prov1",
            "adm2_name1": "Prov1 (fr)",
            "adm2_name2": "Prov1 (es)",
            "wkt": "POLYGON((0 0, 1 0, 1 1, 0 1, 0 0))",
        },
        {
            "adm1_id": "AA",
            "adm1_src": "src-AA",
            "adm1_name": "Country A",
            "adm1_name1": "Country A (fr)",
            "adm1_name2": "Country A (es)",
            "adm2_id": None,
            "adm2_src": None,
            "adm2_name": None,
            "adm2_name1": None,
            "adm2_name2": None,
            "wkt": "POLYGON((0 1, 1 1, 1 2, 0 2, 0 1))",
        },
    ]
    input_path = tmp_path / "fieldmaps_leaf.parquet"
    _write_synthetic(input_path, rows)

    output_path = tmp_path / "fieldmaps_out.parquet"
    fill(
        input_path,
        name_field="adm{n}_name",
        code_field="adm{n}_id",
        output_path=output_path,
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        result = conn.execute(
            f"SELECT adm2_src, adm2_name, adm2_name1, adm2_name2, level "
            f"FROM '{output_path}' ORDER BY adm1_id, adm2_id"
        ).fetchall()
    assert result == [
        ("src-AA", "Country A", "Country A (fr)", "Country A (es)", _LEVEL_1),
        ("src-AA01", "Prov1", "Prov1 (fr)", "Prov1 (es)", _LEVEL_2),
    ]


def test_dissolve_after_fill_keeps_lvl_column(leaf_input, tmp_path):
    """Once filled, plain dissolve builds each level, auto-keeping level."""
    filled_path = tmp_path / "filled.parquet"
    fill(leaf_input, output_path=filled_path, overwrite=True)

    adm2_path = tmp_path / "adm2.parquet"
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        group_by = ["adm2_code", "adm1_code"]
        _dissolve_inputs.main(conn, "t", filled_path, group_by=group_by)
        _dissolve_stage.main(conn, "t_01", "t_02", group_by=group_by)
        export_geometry_table(conn, "t_02", adm2_path)

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        rows = conn.execute(
            f"SELECT adm2_code, level FROM '{adm2_path}' ORDER BY adm2_code"
        ).fetchall()
    assert rows == [("AA01", 3), ("AA02", 2), ("BB", 1)]


def test_falls_back_to_level_zero_when_present(tmp_path):
    rows = [
        {
            "adm0_code": "AA",
            "adm0_name": "Country A",
            "adm1_code": "AA01",
            "adm1_name": "Prov1",
            "wkt": "POLYGON((0 0, 1 0, 1 1, 0 1, 0 0))",
        },
        {
            "adm0_code": "AA",
            "adm0_name": "Country A",
            "adm1_code": "AA02",
            "adm1_name": "Prov2",
            "wkt": "POLYGON((1 0, 2 0, 2 1, 1 1, 1 0))",
        },
        {
            "adm0_code": "BB",
            "adm0_name": "Country B",
            "adm1_code": None,
            "adm1_name": None,
            "wkt": "POLYGON((5 5, 6 5, 6 6, 5 6, 5 5))",
        },
    ]
    input_path = tmp_path / "with_adm0.parquet"
    _write_synthetic(input_path, rows)

    output_path = tmp_path / "with_adm0_out.parquet"
    fill(input_path, output_path=output_path, overwrite=True)

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        result = conn.execute(
            f"SELECT adm0_code, adm1_code, adm1_name, level "
            f"FROM '{output_path}' ORDER BY adm0_code, adm1_code"
        ).fetchall()
    assert result == [
        ("AA", "AA01", "Prov1", _LEVEL_1),
        ("AA", "AA02", "Prov2", _LEVEL_1),
        ("BB", "BB", "Country B", 0),
    ]


def test_pins_to_each_rows_own_real_depth_by_default(tmp_path):
    """A NULL at a row's own real depth stays NULL, not backfilled further up."""
    rows = [
        {
            "adm1_code": "DZ",
            "adm1_name": "Algeria",
            "adm2_code": "DZ01",
            "adm2_name": None,
            "adm3_code": None,
            "adm3_name": None,
            "wkt": "POLYGON((0 0, 1 0, 1 1, 0 1, 0 0))",
        },
        {
            "adm1_code": "DZ",
            "adm1_name": "Algeria",
            "adm2_code": "DZ02",
            "adm2_name": "Oran",
            "adm3_code": "DZ0201",
            "adm3_name": "Es Senia",
            "wkt": "POLYGON((0 1, 1 1, 1 2, 0 2, 0 1))",
        },
    ]
    input_path = tmp_path / "dza_leaf.parquet"
    _write_synthetic(input_path, rows)

    output_path = tmp_path / "dza_out.parquet"
    fill(input_path, output_path=output_path, overwrite=True)

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        row = conn.execute(
            "SELECT adm2_name, adm3_code, adm3_name, level "
            f"FROM '{output_path}' WHERE adm2_code = 'DZ01'"
        ).fetchone()

    assert row == (None, "DZ01", None, _LEVEL_2)


def test_per_row_depth_scoping(tmp_path):
    """Each row's own real depth governs its own fill; no shared file-wide level."""
    rows = [
        {
            "adm1_code": "AA",
            "adm1_name": "Country A",
            "adm2_code": None,
            "adm2_name": None,
            "adm3_code": None,
            "adm3_name": None,
            "wkt": "POLYGON((0 0, 1 0, 1 1, 0 1, 0 0))",
        },
        {
            "adm1_code": "BB",
            "adm1_name": "Country B",
            "adm2_code": "BB01",
            "adm2_name": None,
            "adm3_code": None,
            "adm3_name": None,
            "wkt": "POLYGON((0 1, 1 1, 1 2, 0 2, 0 1))",
        },
    ]
    # Ten named adm2 units give the sparse name column enough joint evidence.
    rows += [
        {
            "adm1_code": "CC",
            "adm1_name": "Country C",
            "adm2_code": f"CC{p:02d}",
            "adm2_name": f"Prov{p}",
            "adm3_code": f"CC{p:02d}{d:02d}",
            "adm3_name": f"Dist{p}_{d}",
            "wkt": f"POLYGON(({p} {d + 4}, {p + 1} {d + 4}, {p + 1} {d + 5}, "
            f"{p} {d + 5}, {p} {d + 4}))",
        }
        for p in range(1, 11)
        for d in range(1, 3)
    ]
    input_path = tmp_path / "mixed_depth_leaf.parquet"
    _write_synthetic(input_path, rows)

    output_path = tmp_path / "mixed_depth_out.parquet"
    fill(input_path, output_path=output_path, overwrite=True)

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        result = conn.execute(
            "SELECT adm1_code, adm2_name, adm3_name, level "
            f"FROM '{output_path}' ORDER BY adm1_code, adm3_code LIMIT 3"
        ).fetchall()

    assert result == [
        ("AA", "Country A", "Country A", _LEVEL_1),
        ("BB", None, None, _LEVEL_2),
        ("CC", "Prov1", "Dist1_1", _LEVEL_3),
    ]


def test_existing_depth_column_replaced(tmp_path):
    plain = tmp_path / "plain.parquet"
    _write_synthetic(plain, _LEAF_ROWS)
    stale = tmp_path / "stale.parquet"
    _write_synthetic(stale, [{**row, "level": 99} for row in _LEAF_ROWS])
    outputs = []
    for path in (plain, stale):
        output_path = path.with_stem(path.stem + "_out")
        fill(path, output_path=output_path, overwrite=True)
        with duckdb.connect() as conn:
            conn.execute("LOAD spatial")
            outputs.append(
                conn.execute(
                    f"SELECT level FROM '{output_path}' ORDER BY ALL"
                ).fetchall()
            )
    assert outputs[1] == outputs[0]


def test_cli_default_naming(leaf_input, tmp_path):
    output_path = tmp_path / "cli_out.parquet"
    result = CliRunner().invoke(cli, ["schema-fill", str(leaf_input), str(output_path)])
    assert result.exit_code == 0, result.output
    assert output_path.exists()


def test_cli_error_on_existing_output(leaf_input, tmp_path):
    output_path = tmp_path / "exists.parquet"
    output_path.touch()
    result = CliRunner().invoke(
        cli,
        [
            "schema-fill",
            str(leaf_input),
            str(output_path),
            "--overwrite=false",
        ],
    )
    assert result.exit_code != 0
    assert "output already exists" in result.output
