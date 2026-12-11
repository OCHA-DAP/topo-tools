"""Correctness + portability tests for the package_lines() tool."""

import math
from pathlib import Path

import duckdb
import pytest
from click.testing import CliRunner

from topo_tools.api.package_lines import package_lines
from topo_tools.cli.main import cli
from topo_tools.core.duckdb_utils import bbox_columns_sql
from topo_tools.core.package_lines import _02_boundaries as boundaries
from topo_tools.core.package_lines._02_boundaries import (
    _noded_lines,
    _orient_left,
    _snap_ends,
)
from topo_tools.core.schema_map._identity_names import generic_names_by_family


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


def _fetch_lines(path):
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        return conn.execute(f"""
            SELECT a_pcode, b_pcode, level, ST_AsText(geometry)
            FROM '{path}'
        """).fetchall()


def test_cli_help():
    result = CliRunner().invoke(cli, ["package-lines", "--help"])
    assert result.exit_code == 0
    assert "line layer of admin boundaries" in result.output
    assert "Examples:" in result.output


def test_two_adjacent_squares_one_shared_row(tmp_path):
    input_path = tmp_path / "in.parquet"
    _write_synthetic(
        input_path,
        [
            {"adm1_pcode": "A", "wkt": "POLYGON((0 0,0 10,10 10,10 0,0 0))"},
            {"adm1_pcode": "B", "wkt": "POLYGON((10 0,10 10,20 10,20 0,10 0))"},
        ],
    )
    output_path = tmp_path / "lines.parquet"
    package_lines(
        input_path,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        overwrite=True,
    )

    rows = _fetch_lines(output_path)
    shared = [r for r in rows if r[1] is not None]
    assert len(shared) == 1
    assert {shared[0][0], shared[0][1]} == {"A", "B"}


def test_explicit_schema_carries_finest_siblings_no_metadata(tmp_path):
    """Each side carries the finest level's code/name/siblings, nothing else."""
    input_path = tmp_path / "in.parquet"
    _write_synthetic(
        input_path,
        [
            {
                "adm0_id": "Z",
                "adm0_name": "Zed",
                "adm1_id": code,
                "adm1_name": f"n{code}",
                "adm1_name1": f"m{code}",
                "adm1_pcode": f"x{code}",
                "valid_on": "2020-01-01",
                "wkt": wkt,
            }
            for code, wkt in [
                ("A", "POLYGON((0 0,0 10,10 10,10 0,0 0))"),
                ("B", "POLYGON((10 0,10 10,20 10,20 0,10 0))"),
            ]
        ],
    )
    output_path = tmp_path / "lines.parquet"
    package_lines(
        input_path, output_path, name_field="adm{n}_name", code_field="adm{n}_id"
    )
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        columns = {
            r[0]
            for r in conn.execute(f"DESCRIBE SELECT * FROM '{output_path}'").fetchall()
        }
        shared = conn.execute(f"""
            SELECT a_id, a_name, a_name1, a_pcode, b_id, b_name, b_name1, b_pcode
            FROM '{output_path}' WHERE b_id IS NOT NULL
        """).fetchall()
    assert columns == {
        *(f"{side}_{g}" for side in "ab" for g in ("id", "name", "name1", "pcode")),
        "level",
        "geometry",
    }
    assert [sorted(r[i] for i in (0, 4)) for r in shared] == [["A", "B"]]
    assert {r[0]: r[1:4] for r in shared} | {r[4]: r[5:] for r in shared} == {
        "A": ("nA", "mA", "xA"),
        "B": ("nB", "mB", "xB"),
    }


def test_depth_column_collision_with_output_column_raises(
    tmp_path,
):
    input_path = tmp_path / "in.parquet"
    _write_synthetic(
        input_path,
        [
            {"adm1_pcode": "A", "wkt": "POLYGON((0 0,0 10,10 10,10 0,0 0))"},
            {"adm1_pcode": "B", "wkt": "POLYGON((10 0,10 10,20 10,20 0,10 0))"},
        ],
    )
    output_path = tmp_path / "lines.parquet"
    with pytest.raises(ValueError, match="geom"):
        package_lines(
            input_path,
            output_path,
            name_field="adm{n}_name",
            code_field="adm{n}_pcode",
            depth_column="geom",
            overwrite=True,
        )


def test_every_exterior_row_has_null_right_code(tmp_path):
    input_path = tmp_path / "in.parquet"
    _write_synthetic(
        input_path,
        [
            {"adm1_pcode": "A", "wkt": "POLYGON((0 0,0 10,10 10,10 0,0 0))"},
            {"adm1_pcode": "B", "wkt": "POLYGON((10 0,10 10,20 10,20 0,10 0))"},
        ],
    )
    output_path = tmp_path / "lines.parquet"
    package_lines(
        input_path,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        overwrite=True,
    )

    rows = _fetch_lines(output_path)
    exterior = [r for r in rows if r[1] is None]
    assert exterior
    assert all(r[1] is None for r in exterior)


def test_three_squares_middle_produces_two_exterior_rows(tmp_path):
    input_path = tmp_path / "in.parquet"
    _write_synthetic(
        input_path,
        [
            {"adm1_pcode": "A", "wkt": "POLYGON((0 0,0 10,10 10,10 0,0 0))"},
            {"adm1_pcode": "B", "wkt": "POLYGON((10 0,10 10,20 10,20 0,10 0))"},
            {"adm1_pcode": "C", "wkt": "POLYGON((20 0,20 10,30 10,30 0,20 0))"},
        ],
    )
    output_path = tmp_path / "lines.parquet"
    package_lines(
        input_path,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        overwrite=True,
    )

    rows = _fetch_lines(output_path)
    exterior_by_code: dict[str, list[str]] = {}
    for left_code, right_code, _level, geom in rows:
        if right_code is None:
            exterior_by_code.setdefault(left_code, []).append(geom)

    expected_middle_exterior_count = 2
    middle_geoms = next(
        g for g in exterior_by_code.values() if len(g) == expected_middle_exterior_count
    )
    assert all(g.startswith("LINESTRING") for g in middle_geoms)


def test_corner_touch_produces_zero_shared_rows(tmp_path):
    input_path = tmp_path / "in.parquet"
    _write_synthetic(
        input_path,
        [
            {"adm1_pcode": "A", "wkt": "POLYGON((0 0,0 10,10 10,10 0,0 0))"},
            {"adm1_pcode": "B", "wkt": "POLYGON((10 10,10 20,20 20,20 10,10 10))"},
        ],
    )
    output_path = tmp_path / "lines.parquet"
    package_lines(
        input_path,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        overwrite=True,
    )

    rows = _fetch_lines(output_path)
    assert not [r for r in rows if r[1] is not None]


def test_sliver_overlap_t_junction_is_one_shared_edge(tmp_path):
    """A clip-seam vertex just off the neighbour's edge (no ST_Touches) shares it."""
    west, east = "21.1848499 44.7758881", "21.237854 44.7895683"
    input_path = tmp_path / "in.parquet"
    _write_synthetic(
        input_path,
        [
            {
                "adm1_pcode": "A",
                "wkt": f"POLYGON(({west},{east},21.237854 44.75,"
                f"21.1848499 44.75,{west}))",
            },
            {
                "adm1_pcode": "B",
                "wkt": f"POLYGON(({west},21.1848499 44.8,21.237854 44.8,{east},"
                f"21.2200349875 44.78496926606107,{west}))",
            },
        ],
    )
    output_path = tmp_path / "lines.parquet"
    package_lines(
        input_path,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        rows = conn.execute(f"""
            SELECT b_pcode IS NULL, count(*), sum(ST_Length(geometry))
            FROM '{output_path}' GROUP BY 1 ORDER BY 1
        """).fetchall()
        edge = conn.execute(
            f"SELECT ST_Length(ST_GeomFromText('LINESTRING({west},{east})'))"
        ).fetchall()[0][0]
    assert [r[:2] for r in rows] == [(False, 1), (True, 2)]
    assert rows[0][2] == pytest.approx(edge)


def test_crossing_sliver_at_near_miss_junction_is_one_shared_row(tmp_path):
    """Two border copies crossing within tol, ending 5e-10 apart at a third unit."""
    input_path = tmp_path / "in.parquet"
    _write_synthetic(
        input_path,
        [
            {
                "adm1_pcode": "A",
                "wkt": "POLYGON((0.1 0.1,0.5 0.1,0.5 0.5,0.1 0.5,0.1 0.1))",
            },
            {
                "adm1_pcode": "B",
                "wkt": "POLYGON((0.5 0.1,0.9 0.1,0.9 0.5,0.5000000005 0.5,"
                "0.4999999995 0.3,0.5 0.1))",
            },
            {
                "adm1_pcode": "C",
                "wkt": "POLYGON((0.1 0.5,0.9 0.5,0.9 0.9,0.1 0.9,0.1 0.5))",
            },
        ],
    )
    output_path = tmp_path / "lines.parquet"
    package_lines(
        input_path,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        rows = conn.execute(f"""
            SELECT ST_IsClosed(geometry), ST_Length(geometry) FROM '{output_path}'
            WHERE a_pcode = 'A' AND b_pcode = 'B'
        """).fetchall()
    assert len(rows) == 1
    assert not rows[0][0]
    assert rows[0][1] == pytest.approx(0.4, abs=1e-8)


_TILE_CASES = {
    "border_on_tile_line": (
        [
            ("A", "POLYGON((0.2 0.5,0.2 1,0.5 1,0.8 1,0.8 0.5,0.2 0.5))"),
            ("B", "POLYGON((0.2 1,0.2 1.5,0.8 1.5,0.8 1,0.6 1,0.3 1,0.2 1))"),
        ],
        {("A", "B"): 0.6},
    ),
    "vertex_in_tile_margin": (
        [
            ("A", "POLYGON((0.5 0.5,0.5 1.000005,0.5 1.5,0 1.5,0 0.5,0.5 0.5))"),
            ("B", "POLYGON((0.5 0.5,1.5 0.5,1.5 1.5,0.5 1.5,0.5 1.000005,0.5 0.5))"),
        ],
        {("A", "B"): 1.0},
    ),
    "four_units_at_tile_corner": (
        [
            ("A", "POLYGON((0.5 0.5,1 0.5,1 1,0.5 1,0.5 0.5))"),
            ("B", "POLYGON((1 0.5,1.5 0.5,1.5 1,1 1,1 0.5))"),
            ("C", "POLYGON((0.5 1,1 1,1 1.5,0.5 1.5,0.5 1))"),
            ("D", "POLYGON((1 1,1.5 1,1.5 1.5,1 1.5,1 1))"),
        ],
        {("A", "B"): 0.5, ("A", "C"): 0.5, ("B", "D"): 0.5, ("C", "D"): 0.5},
    ),
    "antimeridian_unit": (
        [
            (
                "A",
                (
                    "MULTIPOLYGON(((179.5 0,180 0,180 1,179.5 1,179.5 0)),"
                    "((-180 0,-179.5 0,-179.5 1,-180 1,-180 0)))"
                ),
            ),
            ("B", "POLYGON((179 0,179.5 0,179.5 1,179 1,179 0))"),
        ],
        {("A", "B"): 1.0},
    ),
    "enclosed_unit": (
        [
            ("A", "POLYGON((0 0,3 0,3 3,0 3,0 0),(1 1,1 2,2 2,2 1,1 1))"),
            ("B", "POLYGON((1 1,2 1,2 2,1 2,1 1))"),
        ],
        {("A", "B"): 4.0},
    ),
    "diagonal_across_tile_lines": (
        [
            ("A", "POLYGON((0.3 0.31,1.7 1.73,1.7 0.31,0.3 0.31))"),
            ("B", "POLYGON((0.3 0.31,0.3 1.73,1.7 1.73,0.3 0.31))"),
        ],
        {("A", "B"): math.hypot(1.4, 1.42)},
    ),
    "unit_below_tolerance_enclosed": (
        [
            (
                "A",
                (
                    "POLYGON((0 0,1e-6 0,1e-6 1e-6,0 1e-6,0 0),(4e-7 4e-7,4e-7 4.2e-7,"
                    "4.2e-7 4.2e-7,4.2e-7 4e-7,4e-7 4e-7))"
                ),
            ),
            (
                "B",
                "POLYGON((4e-7 4e-7,4.2e-7 4e-7,4.2e-7 4.2e-7,4e-7 4.2e-7,4e-7 4e-7))",
            ),
        ],
        {("A", "B"): 8e-8},
    ),
}


@pytest.mark.parametrize("case", sorted(_TILE_CASES))
def test_tiled_network_one_row_per_shared_border(tmp_path, case):
    """Borders on, across or near tile lines come out once per unit pair."""
    polygons, expected = _TILE_CASES[case]
    input_path = tmp_path / "in.parquet"
    _write_synthetic(input_path, [{"adm1_pcode": k, "wkt": w} for k, w in polygons])
    output_path = tmp_path / "lines.parquet"
    package_lines(
        input_path,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        shared = conn.execute(f"""
            SELECT least(a_pcode, b_pcode), greatest(a_pcode, b_pcode),
                   count(*), sum(ST_Length(geometry))
            FROM '{output_path}' WHERE b_pcode IS NOT NULL GROUP BY 1, 2
        """).fetchall()
        total, unioned = conn.execute(f"""
            SELECT sum(ST_Length(geometry)), ST_Length(ST_Union_Agg(geometry))
            FROM '{output_path}'
        """).fetchall()[0]
    assert {(a, b): n for a, b, n, _ in shared} == dict.fromkeys(expected, 1)
    for a, b, _, length in shared:
        assert length == pytest.approx(expected[(a, b)])
    assert total == pytest.approx(unioned)


def _snapped(lines: list[str]) -> list[str]:
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial; SET geometry_always_xy = true")
        conn.execute("CREATE TABLE t (k INTEGER, geom GEOMETRY)")
        for k, wkt in enumerate(lines):
            conn.execute("INSERT INTO t VALUES (?, ST_GeomFromText(?))", [k, wkt])
        _snap_ends(conn, "t", "k", 1e-7)
        return [
            r[0]
            for r in conn.execute("SELECT ST_AsText(geom) FROM t ORDER BY k").fetchall()
        ]


def test_snap_ends_moves_each_end_of_a_short_line_to_its_own_target():
    """Each endpoint of a line shorter than tol moves to its own least target."""
    out = _snapped(
        [
            "LINESTRING (10.5 0, 10.50000005 0)",
            "LINESTRING (10.49999995 -0.00000003, 10.4 -0.1)",
            "LINESTRING (10.49999997 0.00000003, 10.4 0.1)",
        ]
    )
    assert out[0] == "LINESTRING (10.49999995 -3e-08, 10.49999997 3e-08)"


def test_snap_ends_uses_euclidean_tolerance():
    """Endpoints within tol on each axis but further apart overall stay put."""
    out = _snapped(["LINESTRING (0 0, -1 0)", "LINESTRING (9e-08 9e-08, 1 1)"])
    assert out[1] == "LINESTRING (9e-08 9e-08, 1 1)"


def test_noded_lines_ignore_input_row_order():
    """Real seamed units (Myanmar admin4) node to the same lines in any row order."""
    fixture = Path(__file__).parent / "fixtures" / "mmr_seam.parquet"
    outputs = set()
    for seed in range(6):
        with duckdb.connect() as conn:
            conn.execute("LOAD spatial; SET geometry_always_xy = true")
            conn.execute(f"""
                CREATE TABLE base AS SELECT row_number() OVER (ORDER BY adm1_pcode)
                    AS fid, geometry AS geom FROM '{fixture}'
            """)
            conn.execute(f"SELECT setseed(0.{seed + 1})")
            conn.execute("CREATE TABLE d AS SELECT * FROM base ORDER BY random()")
            _noded_lines(conn, "x", "d")
            outputs.add(
                tuple(
                    conn.execute("""
                        SELECT left_fid, right_fid, ST_AsHEXWKB(geom)
                        FROM x_02_lines ORDER BY ALL
                    """).fetchall()
                )
            )
    assert len(outputs) == 1


def _noded_wkb(fixture_rows: str, monkeypatch, budget: int) -> list[tuple]:
    monkeypatch.setattr(boundaries, "SUBDIVIDE_MAX_VERTICES", budget)
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial; SET geometry_always_xy = true")
        conn.execute(f"CREATE TABLE d AS {fixture_rows}")
        _noded_lines(conn, "x", "d")
        return conn.execute("""
            SELECT left_fid, right_fid, ST_AsHEXWKB(geom) FROM x_02_lines ORDER BY ALL
        """).fetchall()


def test_noded_lines_same_when_long_boundaries_split(monkeypatch):
    """Splitting boundaries into vertex runs before the tile clip changes no line."""
    border = [(3 + 0.01 * math.sin(i), i * 3 / 2000) for i in range(2001)]
    shared = ", ".join(f"{x} {y}" for x, y in border)
    back = ", ".join(f"{x} {y}" for x, y in reversed(border))
    synthetic = f"""
        SELECT * FROM (VALUES
            (1, ST_GeomFromText('POLYGON((0 0, {shared}, 0 3, 0 0))')),
            (2, ST_GeomFromText('POLYGON(({back}, 6 0, 6 3, {border[-1][0]} 3))'))
        ) t(fid, geom)
    """
    fixture = Path(__file__).parent / "fixtures" / "mmr_seam.parquet"
    real = f"""
        SELECT row_number() OVER (ORDER BY adm1_pcode) AS fid, geometry AS geom
        FROM '{fixture}'
    """
    for rows in (synthetic, real):
        assert _noded_wkb(rows, monkeypatch, 50) == _noded_wkb(rows, monkeypatch, 10**9)
    shared_rows = [r[:2] for r in _noded_wkb(synthetic, monkeypatch, 50) if r[1]]
    assert shared_rows == [(1, 2)]


def test_multi_part_fid_touching_and_remote(tmp_path):
    """A 2-part fid: one part touches a neighbor, one is a remote island."""
    input_path = tmp_path / "in.parquet"
    _write_synthetic(
        input_path,
        [
            {
                "adm1_pcode": "A",
                "wkt": (
                    "MULTIPOLYGON(((0 0,0 10,10 10,10 0,0 0)),"
                    "((100 70,100 80,110 80,110 70,100 70)))"
                ),
            },
            {"adm1_pcode": "B", "wkt": "POLYGON((10 0,10 10,20 10,20 0,10 0))"},
        ],
    )
    output_path = tmp_path / "lines.parquet"
    package_lines(
        input_path,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        overwrite=True,
    )

    rows = _fetch_lines(output_path)
    shared = [r for r in rows if r[1] is not None]
    assert len(shared) == 1
    remote_exterior = [r for r in rows if r[1] is None and "100 70" in r[3]]
    assert remote_exterior


def test_every_input_code_appears_at_least_once(tmp_path):
    input_path = tmp_path / "in.parquet"
    _write_synthetic(
        input_path,
        [
            {"adm1_pcode": "A", "wkt": "POLYGON((0 0,0 10,10 10,10 0,0 0))"},
            {"adm1_pcode": "B", "wkt": "POLYGON((10 0,10 10,20 10,20 0,10 0))"},
            {"adm1_pcode": "C", "wkt": "POLYGON((20 0,20 10,30 10,30 0,20 0))"},
        ],
    )
    output_path = tmp_path / "lines.parquet"
    package_lines(
        input_path,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        overwrite=True,
    )

    rows = _fetch_lines(output_path)
    present = {r[0] for r in rows} | {r[1] for r in rows if r[1] is not None}
    assert present == {"A", "B", "C"}


def test_multi_level_classification(tmp_path):
    """4 admin2 units under 2 admin1 parents: same-parent -> finer, else coarser."""
    input_path = tmp_path / "in.parquet"
    _write_synthetic(
        input_path,
        [
            {
                "adm1_pcode": "P1",
                "adm2_pcode": "X1",
                "wkt": "POLYGON((0 0,0 10,10 10,10 0,0 0))",
            },
            {
                "adm1_pcode": "P1",
                "adm2_pcode": "X2",
                "wkt": "POLYGON((10 0,10 10,20 10,20 0,10 0))",
            },
            {
                "adm1_pcode": "P2",
                "adm2_pcode": "Y1",
                "wkt": "POLYGON((20 0,20 10,30 10,30 0,20 0))",
            },
            {
                "adm1_pcode": "P2",
                "adm2_pcode": "Y2",
                "wkt": "POLYGON((30 0,30 10,40 10,40 0,30 0))",
            },
        ],
    )
    output_path = tmp_path / "lines.parquet"
    package_lines(
        input_path,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        shared = conn.execute(f"""
            SELECT ST_X(ST_PointN(geometry, 1)), ST_X(ST_PointN(geometry, 2)),
                   level, a_pcode, b_pcode
            FROM '{output_path}' WHERE b_pcode IS NOT NULL
        """).fetchall()
        exterior = conn.execute(f"""
            SELECT DISTINCT level, a_pcode FROM '{output_path}'
            WHERE b_pcode IS NULL ORDER BY a_pcode
        """).fetchall()
    by_x = {frozenset((x1, x2)): row for x1, x2, *row in shared}
    finer_level = 2
    # Each row is labelled with the units at its own level.
    assert by_x[frozenset((10.0, 10.0))][0] == finer_level  # X1-X2, same P1
    assert set(by_x[frozenset((10.0, 10.0))][1:]) == {"X1", "X2"}
    assert by_x[frozenset((30.0, 30.0))][0] == finer_level  # Y1-Y2, same P2
    assert by_x[frozenset((20.0, 20.0))][0] == 1  # X2-Y1, P1 vs P2
    assert set(by_x[frozenset((20.0, 20.0))][1:]) == {"P1", "P2"}
    assert exterior == [(0, "P1"), (0, "P2")]


def test_cli_default_naming(tmp_path):
    input_path = tmp_path / "in.parquet"
    _write_synthetic(
        input_path,
        [
            {"adm1_pcode": "A", "wkt": "POLYGON((0 0,0 10,10 10,10 0,0 0))"},
            {"adm1_pcode": "B", "wkt": "POLYGON((10 0,10 10,20 10,20 0,10 0))"},
        ],
    )
    result = CliRunner().invoke(
        cli,
        [
            "package-lines",
            str(input_path),
            "--name-field",
            "adm{n}_name",
            "--code-field",
            "adm{n}_pcode",
        ],
    )
    assert result.exit_code == 0, result.output
    assert input_path.with_stem(input_path.stem + "_lines").exists()


def test_single_level_auto_detect_writes_code_and_name(tmp_path):
    """A single unanchored level labels each side with generic code/name."""
    input_path = tmp_path / "in.parquet"
    _write_synthetic(
        input_path,
        [
            {
                "adm2_pcode": "SN0101",
                "adm2_name": "Dakar",
                "wkt": "POLYGON((0 0,0 10,10 10,10 0,0 0))",
            },
            {
                "adm2_pcode": "SN0102",
                "adm2_name": "Pikine",
                "wkt": "POLYGON((10 0,10 10,20 10,20 0,10 0))",
            },
        ],
    )
    output_path = tmp_path / "lines.parquet"
    package_lines(input_path, output_path)
    with duckdb.connect() as conn:
        result = conn.execute(
            f"SELECT * EXCLUDE geometry FROM '{output_path}' WHERE b_code IS NOT NULL"
        )
        columns = [d[0] for d in result.description]
        out = result.fetchall()
    assert columns == ["a_code", "a_name", "b_code", "b_name", "level"]
    assert len(out) == 1
    assert {out[0][:2], out[0][2:4]} == {
        ("SN0101", "Dakar"),
        ("SN0102", "Pikine"),
    }


def test_single_level_with_repeated_names_is_one_level(tmp_path):
    """Codes sharing a name don't make the name column a coarser level."""
    names = ["France", "France", "Chad", "Mali", "Niger", "Togo"]
    rows = [
        {
            "adm0_pcode": f"U{i}",
            "adm0_name": name,
            "wkt": f"POLYGON(({i} 0,{i} 1,{i + 1} 1,{i + 1} 0,{i} 0))",
        }
        for i, name in enumerate(names)
    ]
    input_path = tmp_path / "in.parquet"
    _write_synthetic(input_path, rows)
    output_path = tmp_path / "lines.parquet"
    package_lines(input_path, output_path)
    with duckdb.connect() as conn:
        result = conn.execute(
            f"SELECT * EXCLUDE geometry FROM '{output_path}' "
            "WHERE b_code IS NOT NULL ORDER BY a_code"
        )
        columns = [d[0] for d in result.description]
        out = result.fetchall()
    assert columns == ["a_code", "a_name", "b_code", "b_name", "level"]
    assert len(out) == len(names) - 1
    assert out[0][:4] in {
        ("U0", "France", "U1", "France"),
        ("U1", "France", "U0", "France"),
    }


def test_min_level_above_every_level_raises(tmp_path):
    input_path = tmp_path / "in.parquet"
    _write_synthetic(
        input_path,
        [{"adm1_pcode": "A", "wkt": "POLYGON((0 0,0 10,10 10,10 0,0 0))"}],
    )
    with pytest.raises(ValueError, match="no admin level at or above min_level 9"):
        package_lines(
            input_path,
            tmp_path / "lines.parquet",
            name_field="adm{n}_name",
            code_field="adm{n}_pcode",
            min_level=9,
        )


def test_generic_name_clash_raises():
    families = {"_name": {1: "adm1_name"}, "name": {1: "name_adm1"}}
    with pytest.raises(ValueError, match="reduces to unusable name 'name'"):
        generic_names_by_family(families, [1], ["adm1_pcode"])


def test_generic_name_clash_is_case_insensitive():
    families = {"_pcode": {1: "adm1_pcode"}, "_PCODE": {1: "adm1_PCODE"}}
    with pytest.raises(ValueError, match="reduces to unusable name 'PCODE'"):
        generic_names_by_family(families, [1], ["adm1_pcode"])


def _country_rows(countries: list[str]) -> list[dict]:
    """Two adm1 units with two adm2 units each, per country, in a row."""
    rows = []
    for c, country in enumerate(countries):
        for p in range(2):
            for j in range(2):
                x = 40 * c + 20 * p + 10 * j
                rows.append(
                    {
                        "adm0_pcode": country,
                        "adm0_name": f"n{country}",
                        "adm1_pcode": f"{country}{p}",
                        "adm1_name": f"n{country}{p}",
                        "adm2_pcode": f"{country}{p}{j}",
                        "adm2_name": f"n{country}{p}{j}",
                        "wkt": f"POLYGON(({x} 0,{x} 10,{x + 10} 10,{x + 10} 0,{x} 0))",
                    }
                )
    return rows


@pytest.mark.parametrize("explicit", [True, False])
def test_single_country_outline_is_depth_zero(tmp_path, explicit):
    """One adm0 unit: every outer edge is its outline, at depth 0, labelled adm0."""
    input_path = tmp_path / "in.parquet"
    _write_synthetic(input_path, _country_rows(["SEN"]))
    output_path = tmp_path / "lines.parquet"
    fields = (
        {"name_field": "adm{n}_name", "code_field": "adm{n}_pcode"} if explicit else {}
    )
    package_lines(input_path, output_path, **fields)
    with duckdb.connect() as conn:
        outer = conn.execute(f"""
            SELECT DISTINCT level, columns('^a_') FROM '{output_path}'
            WHERE columns('^b_.*code$') IS NULL
        """).fetchall()
    assert outer == [(0, "SEN", "nSEN")]


def test_bare_constant_root_outline_labelled_as_code(tmp_path):
    """A bare `adm0` root column labels the outline under `a_code`, like adm1/adm2."""
    rows = [
        {k.removesuffix("_pcode"): v for k, v in r.items()}
        for r in _country_rows(["SEN"])
    ]
    input_path = tmp_path / "in.parquet"
    _write_synthetic(input_path, rows)
    output_path = tmp_path / "lines.parquet"
    package_lines(input_path, output_path)
    with duckdb.connect() as conn:
        outer = conn.execute(f"""
            SELECT DISTINCT level, a_code, a_name FROM '{output_path}'
            WHERE b_code IS NULL
        """).fetchall()
    assert outer == [(0, "SEN", "nSEN")]


def test_root_code_blank_on_some_rows_keeps_shared_depth(tmp_path):
    """A blank root on one unit never marks its shared lines as depth 0."""
    rows = _country_rows(["SEN"])
    rows[0] |= {"adm0_pcode": None, "adm0_name": None}
    input_path = tmp_path / "in.parquet"
    _write_synthetic(input_path, rows)
    output_path = tmp_path / "lines.parquet"
    package_lines(input_path, output_path)
    with duckdb.connect() as conn:
        shared = conn.execute(f"""
            SELECT LEAST(a_pcode, b_pcode), GREATEST(a_pcode, b_pcode), level
            FROM '{output_path}' WHERE b_pcode IS NOT NULL ORDER BY ALL
        """).fetchall()
    assert shared == [("SEN0", "SEN1", 1), ("SEN00", "SEN01", 2), ("SEN10", "SEN11", 2)]


def test_multi_country_outer_edges_are_depth_minus_one(tmp_path):
    """Several adm0 units: outer edges at -1, a border between two at 0."""
    input_path = tmp_path / "in.parquet"
    _write_synthetic(input_path, _country_rows(["SEN", "GMB"]))
    output_path = tmp_path / "lines.parquet"
    package_lines(
        input_path, output_path, name_field="adm{n}_name", code_field="adm{n}_pcode"
    )
    with duckdb.connect() as conn:
        depths = conn.execute(f"""
            SELECT DISTINCT level, b_pcode IS NULL FROM '{output_path}' ORDER BY ALL
        """).fetchall()
    assert depths == [(-1, True), (0, False), (1, False), (2, False)]


def test_explicit_fields_on_admin0_only_layer(tmp_path):
    """A layer whose only level is adm0 resolves explicit fields to level 0."""
    rows = [
        {"adm0_pcode": r["adm0_pcode"], "adm0_name": r["adm0_name"], "wkt": w}
        for r, w in zip(
            _country_rows(["SEN", "GMB"])[::4],
            [
                "POLYGON((0 0,0 10,40 10,40 0,0 0))",
                "POLYGON((40 0,40 10,80 10,80 0,40 0))",
            ],
            strict=True,
        )
    ]
    input_path = tmp_path / "in.parquet"
    _write_synthetic(input_path, rows)
    output_path = tmp_path / "lines.parquet"
    package_lines(
        input_path, output_path, name_field="adm{n}_name", code_field="adm{n}_pcode"
    )
    with duckdb.connect() as conn:
        shared = conn.execute(f"""
            SELECT level, a_pcode, b_pcode FROM '{output_path}'
            WHERE b_pcode IS NOT NULL
        """).fetchall()
    assert shared == [(0, "GMB", "SEN")]


_RUN_P1 = [
    ("B1", "POLYGON((0 0,10 0,10 10,0 10,0 0))"),
    ("B2", "POLYGON((0 10,10 10,10 20,0 20,0 10))"),
    ("B3", "POLYGON((0 20,10 20,10 30,0 30,0 20))"),
]
_RUN_CASES = {
    "continuous": (
        [
            ("P2", "A1", "POLYGON((10 0,20 0,20 15,10 15,10 0))"),
            ("P2", "A2", "POLYGON((10 15,20 15,20 30,10 30,10 15))"),
        ],
        [(0.0, 30.0)],
    ),
    "enclave": (
        [
            ("P2", "A1", "POLYGON((10 0,20 0,20 15,12 15,12 12,10 12,10 0))"),
            ("P2", "A2", "POLYGON((10 18,12 18,12 15,20 15,20 30,10 30,10 18))"),
            ("P3", "C1", "POLYGON((10 12,12 12,12 18,10 18,10 12))"),
        ],
        [(0.0, 12.0), (18.0, 30.0)],
    ),
}


@pytest.mark.parametrize("case", sorted(_RUN_CASES))
@pytest.mark.parametrize("reverse", [False, True])
def test_coarse_border_one_row_per_run_left_side_first(tmp_path, case, reverse):
    """A coarse border merges per run, a_* sorts first and lies left of the line."""
    others, runs = _RUN_CASES[case]
    rows = [
        {"adm1_pcode": p, "adm2_pcode": c, "wkt": w}
        for p, c, w in [*(("P1", c, w) for c, w in _RUN_P1), *others]
    ]
    input_path = tmp_path / "in.parquet"
    _write_synthetic(input_path, rows[::-1] if reverse else rows)
    output_path = tmp_path / "lines.parquet"
    package_lines(
        input_path,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        shared = conn.execute(f"""
            SELECT ST_Y(ST_StartPoint(geometry)), ST_Y(ST_EndPoint(geometry))
            FROM '{output_path}'
            WHERE level = 1 AND a_pcode = 'P1' AND b_pcode = 'P2'
            ORDER BY 1
        """).fetchall()
        swapped = conn.execute(f"""
            SELECT count(*) FROM '{output_path}' WHERE a_pcode > b_pcode
        """).fetchall()[0][0]
        right_side = conn.execute(f"""
            WITH units AS (
                SELECT adm1_pcode AS code, ST_Union_Agg(geom) AS geom
                FROM '{input_path}' GROUP BY 1
            ),
            seg AS (
                SELECT a_pcode, ST_PointN(geometry, 1) AS p,
                       ST_PointN(geometry, 2) AS q
                FROM '{output_path}' WHERE level <= 1
            )
            SELECT count(*) FROM seg JOIN units u ON u.code = seg.a_pcode
            WHERE NOT ST_Contains(u.geom, ST_Point(
                (ST_X(p) + ST_X(q)) / 2 - (ST_Y(q) - ST_Y(p)) * 0.01,
                (ST_Y(p) + ST_Y(q)) / 2 + (ST_X(q) - ST_X(p)) * 0.01
            ))
        """).fetchall()[0][0]
    assert shared == runs
    assert swapped == 0
    assert right_side == 0


def test_orient_left_outvotes_a_spike_at_the_start():
    """A spike into the unit at a line's start doesn't decide its direction."""
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial; SET geometry_always_xy = true")
        conn.execute(f"""
            CREATE TABLE runs AS SELECT 1 AS bid, 1 AS fid, 0 AS tx, 0 AS ty, geom,
                   {bbox_columns_sql("geom")}
            FROM (SELECT ST_Boundary(ST_Normalize(ST_GeomFromText(
                'POLYGON((0 0,0 0.5,0.5 0.5,0.5 0,0 0))'))) AS geom)
        """)
        conn.execute("""
            CREATE TABLE r AS SELECT 1 AS left_fid, NULL::INTEGER AS right_fid,
                   ST_GeomFromText('LINESTRING(0.25 0,0.25 0.05,0.25 0,'
                       || '0 0,0 0.5,0.5 0.5,0.5 0,0.25 0)') AS geom
        """)
        _orient_left(conn, "r", "runs")
        start = conn.execute("SELECT ST_AsText(ST_PointN(geom, 2)) FROM r").fetchall()
    assert start == [("POINT (0.5 0)",)]


def test_orient_left_turns_a_ring_shorter_than_the_tangent_step():
    """A clockwise ring a few centimetres round still ends up counter-clockwise."""
    ring = "100 0,100 2e-07,100.0000002 2e-07,100.0000002 0,100 0"
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial; SET geometry_always_xy = true")
        conn.execute(f"""
            CREATE TABLE runs AS SELECT 1 AS bid, 1 AS fid, 100 AS tx, 0 AS ty,
                   geom, {bbox_columns_sql("geom")}
            FROM (SELECT ST_Boundary(ST_Normalize(ST_GeomFromText(
                'POLYGON(({ring}))'))) AS geom)
        """)
        conn.execute(f"""
            CREATE TABLE r AS SELECT 1 AS left_fid, NULL::INTEGER AS right_fid,
                   ST_GeomFromText('LINESTRING({ring})') AS geom
        """)
        _orient_left(conn, "r", "runs")
        second = conn.execute("SELECT ST_AsText(ST_PointN(geom, 2)) FROM r").fetchall()
    assert second == [("POINT (100.0000002 0)",)]


def _reference_rows() -> list[dict]:
    """Level-0 lines around SEN and GMB, the shared border drawn in both directions."""

    def row(a, b, code, wkt):
        return {
            "a_pcode": a,
            "a_name": f"n{a}",
            "b_pcode": b,
            "b_name": f"n{b}",
            "line_code": code,
            "level": 0,
            "wkt": wkt,
        }

    return [
        row("SEN", "MLI", 1, "LINESTRING(40 0,0 0,0 10,40 10)"),
        row("OCN", "GMB", 4, "LINESTRING(40 0,80 0,80 10,40 10)"),
        row("GMB", "SEN", 3, "LINESTRING(40 10,40 0)"),
        row("SEN", "GMB", 3, "LINESTRING(40 0,40 10)"),
    ]


def _run_with_reference(tmp_path, reference: list[dict]) -> Path:
    input_path = tmp_path / "in.parquet"
    _write_synthetic(input_path, _country_rows(["SEN", "GMB"]))
    reference_path = tmp_path / "ref.parquet"
    _write_synthetic(reference_path, reference)
    output_path = tmp_path / "lines.parquet"
    package_lines(
        input_path,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        reference_lines=reference_path,
        overwrite=True,
    )
    return output_path


def test_reference_lines_label_outer_and_shared_level_zero_rows(tmp_path):
    """Outer rows take the reference's lines and neighbours, the shared one its type."""
    output_path = _run_with_reference(tmp_path, _reference_rows())
    plain_path = tmp_path / "plain.parquet"
    package_lines(
        tmp_path / "in.parquet",
        plain_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
    )
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        top = conn.execute(f"""
            SELECT level, a_pcode, b_pcode, b_name, line_code,
                   ST_AsText(ST_StartPoint(geometry))
            FROM '{output_path}' WHERE level <= 0 ORDER BY ALL
        """).fetchall()
        deeper = [
            conn.execute(f"""
                SELECT * EXCLUDE (geometry), ST_AsText(geometry) FROM '{p}'
                WHERE level > 0 ORDER BY ALL
            """).fetchall()
            for p in (output_path, plain_path)
        ]
        same_outline = conn.execute(f"""
            SELECT ST_Equals(
                (SELECT ST_Union_Agg(geometry) FROM '{output_path}' WHERE level < 0),
                (SELECT ST_Union_Agg(geometry) FROM '{plain_path}' WHERE level < 0)
            )
        """).fetchall()[0][0]
    assert top == [
        (-1, "GMB", "OCN", "nOCN", 4, "POINT (40 0)"),
        (-1, "SEN", "MLI", "nMLI", 1, "POINT (40 10)"),
        (0, "GMB", "SEN", "nSEN", 3, "POINT (40 10)"),
    ]
    assert same_outline
    assert [(*r[:-2], r[-1]) for r in deeper[0]] == deeper[1]
    assert {r[-2] for r in deeper[0]} == {None}


def test_reference_lines_leaving_an_outer_row_uncovered_raises(tmp_path):
    with pytest.raises(ValueError, match="1 outer line"):
        _run_with_reference(tmp_path, _reference_rows()[:1])
    assert not (tmp_path / "lines.parquet").exists()


def test_reference_lines_missing_a_side_column_raises(tmp_path):
    rows = [{k: v for k, v in r.items() if k != "b_name"} for r in _reference_rows()]
    with pytest.raises(ValueError, match="b_name"):
        _run_with_reference(tmp_path, rows)


def test_reference_lines_cut_a_closed_outline_across_its_start(tmp_path):
    """Two reference lines split one country's ring, one crossing the ring's start."""
    input_path = tmp_path / "in.parquet"
    _write_synthetic(input_path, _country_rows(["SEN"]))
    reference_path = tmp_path / "ref.parquet"
    _write_synthetic(
        reference_path,
        [
            {
                "a_pcode": "SEN",
                "a_name": "nSEN",
                "b_pcode": b,
                "b_name": f"n{b}",
                "line_code": code,
                "wkt": wkt,
            }
            for b, code, wkt in [
                ("MLI", 1, "LINESTRING(20 0,40 0,40 10,20 10)"),
                ("OCN", 4, "LINESTRING(20 10,0 10,0 0,20 0)"),
            ]
        ],
    )
    output_path = tmp_path / "lines.parquet"
    package_lines(input_path, output_path, reference_lines=reference_path)
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        outline = conn.execute(f"""
            SELECT b_pcode, line_code, ST_Length(geometry),
                   ST_AsText(ST_StartPoint(geometry)), ST_AsText(ST_EndPoint(geometry))
            FROM '{output_path}' WHERE level = 0 AND b_pcode IN ('MLI', 'OCN')
            ORDER BY 1
        """).fetchall()
    assert outline == [
        ("MLI", 1, 50.0, "POINT (20 0)", "POINT (20 10)"),
        ("OCN", 4, 50.0, "POINT (20 10)", "POINT (20 0)"),
    ]


@pytest.mark.parametrize(
    ("stub", "main"),
    [
        ("LINESTRING(40 10,39.7 10)", "LINESTRING(39.7 10,0 10,0 0,40 0)"),
        ("LINESTRING(39.7 0,40 0)", "LINESTRING(40 10,0 10,0 0,39.7 0)"),
    ],
    ids=["at-start", "at-end"],
)
def test_reference_stub_shorter_than_a_vertex_gap_is_dropped(
    tmp_path, caplog, stub, main
):
    """A break snaps to the nearest outline vertex; a piece left with no length goes."""
    rows = _reference_rows()
    stub_row = rows[0] | {"line_code": 3, "wkt": stub}
    rows[0] |= {"wkt": main}
    output_path = _run_with_reference(tmp_path, [stub_row, *rows])
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        sen = conn.execute(f"""
            SELECT line_code, ST_AsText(ST_StartPoint(geometry)),
                   ST_AsText(ST_EndPoint(geometry))
            FROM '{output_path}' WHERE level < 0 AND a_pcode = 'SEN'
        """).fetchall()
    assert sen == [(1, "POINT (40 10)", "POINT (40 0)")]
    assert "moved 1 reference line break" in caplog.text


def test_reference_step_runs_on_its_own(tmp_path):
    """Running the steps one at a time gives the same lines as one call."""
    whole = _run_with_reference(tmp_path, _reference_rows())
    stepped = tmp_path / "stepped.parquet"
    for step in ("inputs", "boundaries", "reference", "outputs"):
        package_lines(
            tmp_path / "in.parquet",
            stepped,
            name_field="adm{n}_name",
            code_field="adm{n}_pcode",
            reference_lines=tmp_path / "ref.parquet",
            tmp_dir=tmp_path / "work",
            step=step,
        )
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        got = [
            conn.execute(f"""
                SELECT * EXCLUDE (geometry), ST_AsText(geometry) FROM '{p}'
                ORDER BY ALL
            """).fetchall()
            for p in (whole, stepped)
        ]
    assert got[0] == got[1]


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        (
            [
                ("MLI", "LINESTRING(20 0,40 0,40 10,0 10,0 0,19.9 0)"),
                ("OCN", "LINESTRING(19.9 0,20 0)"),
            ],
            [("MLI", 100.0)],
        ),
        (
            [
                ("OCN", "LINESTRING(9.9 0,10 0)"),
                ("MLI", "LINESTRING(10 0,30 0)"),
                ("GIN", "LINESTRING(30 0,40 0,40 10,0 10,0 0,9.9 0)"),
            ],
            [("GIN", 80.0), ("MLI", 20.0)],
        ),
        (
            [
                ("MLI", "LINESTRING(10 0,20.01 0,19.99 0,30 0)"),
                ("GIN", "LINESTRING(30 0,40 0,40 10,0 10,0 0,10 0)"),
            ],
            [("GIN", 80.0), ("MLI", 20.0)],
        ),
    ],
    ids=["breaks-on-one-vertex", "stub-at-ring-start", "backtrack-at-midpoint"],
)
def test_reference_ring_cuts_keep_the_whole_ring(tmp_path, case, expected):
    """Each ring keeps every vertex, split among the pieces that span it."""
    input_path = tmp_path / "in.parquet"
    _write_synthetic(input_path, _country_rows(["SEN"]))
    reference_path = tmp_path / "ref.parquet"
    _write_synthetic(
        reference_path,
        [
            {
                "a_pcode": "SEN",
                "a_name": "nSEN",
                "b_pcode": b,
                "b_name": f"n{b}",
                "wkt": wkt,
            }
            for b, wkt in case
        ],
    )
    plain_path = tmp_path / "plain.parquet"
    package_lines(input_path, plain_path)
    output_path = tmp_path / "lines.parquet"
    package_lines(input_path, output_path, reference_lines=reference_path)
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        outline = conn.execute(f"""
            SELECT b_pcode, ST_Length(geometry) FROM '{output_path}'
            WHERE level = 0 AND b_pcode NOT LIKE 'SEN%' ORDER BY 1
        """).fetchall()
        same = conn.execute(f"""
            SELECT ST_Equals(
                (SELECT ST_Union_Agg(geometry) FROM '{output_path}'),
                (SELECT ST_Union_Agg(geometry) FROM '{plain_path}')
            )
        """).fetchall()[0][0]
    assert outline == expected
    assert same


def test_reference_columns_named_like_internal_ones_pass_through(tmp_path):
    rows = [r | {"tid": 7, "n": r["line_code"]} for r in _reference_rows()]
    output_path = _run_with_reference(tmp_path, rows)
    with duckdb.connect() as conn:
        got = conn.execute(f"""
            SELECT DISTINCT a_pcode, line_code, tid, n FROM '{output_path}'
            WHERE level <= 0 ORDER BY ALL
        """).fetchall()
    assert got == [("GMB", 3, 7, 3), ("GMB", 4, 7, 4), ("SEN", 1, 7, 1)]


def _single_unit_with_reference(tmp_path, unit_wkt, reference_wkts):
    input_path = tmp_path / "in.parquet"
    _write_synthetic(
        input_path, [{"adm0_pcode": "SEN", "adm0_name": "nSEN", "wkt": unit_wkt}]
    )
    reference_path = tmp_path / "ref.parquet"
    _write_synthetic(
        reference_path,
        [
            {
                "a_pcode": "SEN",
                "a_name": "nSEN",
                "b_pcode": b,
                "b_name": f"n{b}",
                "wkt": wkt,
            }
            for b, wkt in reference_wkts
        ],
    )
    output_path = tmp_path / "lines.parquet"
    package_lines(
        input_path,
        output_path,
        name_field="adm{n}_name",
        code_field="adm{n}_pcode",
        reference_lines=reference_path,
    )
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        return conn.execute(f"""
            SELECT b_pcode, ST_NPoints(geometry), ST_Length(geometry)
            FROM '{output_path}' ORDER BY 1
        """).fetchall()


@pytest.mark.parametrize("points", [2697, 2698, 2699])
def test_reference_long_ring_split_into_runs(tmp_path, points):
    """A ring whose last vertex would start a new vertex run comes out whole."""
    bottom = [(i * 0.0001, -(i % 2) * 0.00001) for i in range(points - 4)]
    x = bottom[-1][0]
    ring = [*bottom, (x, 0.001), (x / 2, 0.0011), (0.0, 0.001), bottom[0]]
    wkt = ",".join(f"{a} {b}" for a, b in ring)
    got = _single_unit_with_reference(
        tmp_path, f"POLYGON(({wkt}))", [("MLI", f"LINESTRING({wkt})")]
    )
    package_lines(tmp_path / "in.parquet", tmp_path / "plain.parquet")
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        plain = conn.execute(f"""
            SELECT ST_NPoints(geometry) FROM '{tmp_path / "plain.parquet"}'
        """).fetchall()
    assert [(b, n) for b, n, _ in got] == [("MLI", plain[0][0])]


def test_reference_part_offset_from_a_straight_row_matches(tmp_path):
    """A part within the tolerance of an axis-aligned row is still its candidate."""
    got = _single_unit_with_reference(
        tmp_path,
        "POLYGON((0 0,10 0,10 10,0 10,0 0))",
        [
            ("MLI", "LINESTRING(0 1e-9,10 1e-9)"),
            ("GIN", "LINESTRING(10 0,10 10,0 10,0 0)"),
        ],
    )
    assert [(b, length) for b, _, length in got] == [("GIN", 30.0), ("MLI", 10.0)]
