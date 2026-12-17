"""Portability smoke tests for mosaic(), plus a cross-border invalid-edge check."""

import logging

import duckdb
import pytest
from click.testing import CliRunner

import topo_tools.core.edge_extend.attempt as attempt_module
from topo_tools.api.edge_extend import extend
from topo_tools.api.edge_match import match
from topo_tools.api.edge_mosaic import (
    _load_nearby_originals,
    _needs_originals,
    _original_bboxes,
    _paired_original,
    _warn_keyless,
    mosaic,
)
from topo_tools.cli.main import cli
from topo_tools.core.assign._inputs import load_input, load_original
from topo_tools.core.coverage import has_invalid_edges

_LEVEL_1, _LEVEL_2 = 1, 2

# One-file-one-overlay: inputs 1+2 tile Overlay A, winning the majority
# vote, so input 3 (Overlay B territory) and input 4 (unassignable) both drop.
_INPUT_WKT = [
    (1, "POLYGON((-5 -5, 1.5 -5, 1.5 5, -5 5, -5 -5))"),
    (2, "POLYGON((1.5 -5, 8 -5, 8 5, 1.5 5, 1.5 -5))"),
    (3, "POLYGON((8 -5, 20 -5, 20 20, 8 20, 8 5, 8 -5))"),
    (4, "POLYGON((100 80, 101 80, 101 81, 100 81, 100 80))"),
]
_OVERLAY_WKT = [
    (1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))"),
    (2, "POLYGON((10 0, 13 0, 13 3, 10 3, 10 0))"),
]

_OVERLAY_A_AREA = 9.0

_STEPS = ["inputs", "assign", "clip", "clean", "outputs"]


def _write_synthetic(path, wkt_rows, *, codes=False, ids=False, keep_id=True):
    values = ", ".join(f"({fid}, ST_GeomFromText('{wkt}'))" for fid, wkt in wkt_rows)
    code_sql = ", 'C' || id AS adm1_pcode, 'N' || id AS adm1_name" if codes else ""
    code_sql += ", 'X' || id AS adm1_id" if ids else ""
    with duckdb.connect() as conn:
        conn.execute("INSTALL spatial; LOAD spatial;")
        conn.execute(f"""--sql
            CREATE TABLE synth AS
            SELECT {"id" if keep_id else "NULL AS _"}{code_sql}, geom
            FROM (VALUES {values}) AS t(id, geom)
        """)
        conn.execute(f"COPY synth TO '{path}'")


@pytest.fixture
def synthetic_inputs(tmp_path):
    """Write a small synthetic already-extended input feature-layer GeoParquet."""
    path = tmp_path / "children.parquet"
    _write_synthetic(path, _INPUT_WKT)
    return path


@pytest.fixture
def synthetic_overlays(tmp_path):
    """Write a small synthetic overlay-layer GeoParquet."""
    path = tmp_path / "parents.parquet"
    _write_synthetic(path, _OVERLAY_WKT)
    return path


@pytest.fixture
def synthetic_inputs_split(tmp_path):
    """Write inputs 1 & 2 (the Overlay A tiling pair) to separate files."""
    path_a = tmp_path / "child_a.parquet"
    path_b = tmp_path / "child_b.parquet"
    _write_synthetic(path_a, [_INPUT_WKT[0]])
    _write_synthetic(path_b, [_INPUT_WKT[1]])
    return [path_a, path_b]


# Input 2 straddles into Overlay B with a bigger individual overlap there
# (area 6 vs 4.5, its own plurality pick), but file_a's vote count still picks A.
_MAJORITY_INPUT_A = (1, "POLYGON((-5 -5, 1.5 -5, 1.5 5, -5 5, -5 -5))")
_MAJORITY_INPUT_STRADDLE = (2, "POLYGON((1.5 -5, 12 -5, 12 5, 1.5 5, 1.5 -5))")
_MAJORITY_INPUT_B_ONLY = (3, "POLYGON((8 -5, 20 -5, 20 20, 8 20, 8 -5))")


@pytest.fixture
def synthetic_inputs_file_majority(tmp_path):
    """file_a tiles Overlay A, one input straddling B; file_b feeds Overlay B alone."""
    path_a = tmp_path / "file_a.parquet"
    path_b = tmp_path / "file_b.parquet"
    _write_synthetic(path_a, [_MAJORITY_INPUT_A, _MAJORITY_INPUT_STRADDLE])
    _write_synthetic(path_b, [_MAJORITY_INPUT_B_ONLY])
    return [path_a, path_b]


def test_cli_help():
    result = CliRunner().invoke(cli, ["edge-mosaic", "--help"])
    assert result.exit_code == 0
    assert "Fit an already-extended input layer" in result.output
    assert "Examples:" in result.output


def test_mosaic_full_run(synthetic_inputs, synthetic_overlays, tmp_path):
    output_path = tmp_path / "out.parquet"
    mosaic(synthetic_inputs, synthetic_overlays, output_path, overwrite=True)

    assert output_path.exists()
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        ids = [
            row[0]
            for row in conn.execute(
                f"SELECT id FROM '{output_path}' ORDER BY id"
            ).fetchall()
        ]
    assert ids == [1, 2]


def test_mosaic_drops_unassigned_and_warns(synthetic_overlays, tmp_path, caplog):
    """A whole file with no overlay overlap at all is dropped and warned about."""
    file_far = tmp_path / "file_far.parquet"
    file_a = tmp_path / "file_a.parquet"
    _write_synthetic(
        file_far, [_INPUT_WKT[3]]
    )  # sole input feature, far from any overlay feature
    _write_synthetic(file_a, [_INPUT_WKT[0], _INPUT_WKT[1]])  # tiles Overlay A

    output_path = tmp_path / "out.parquet"
    with caplog.at_level(logging.WARNING):
        mosaic([file_far, file_a], synthetic_overlays, output_path, overwrite=True)

    assert any("dropping 1 input fid(s)" in r.message for r in caplog.records)


def test_mosaic_issues_file_default_path(
    synthetic_inputs, synthetic_overlays, tmp_path
):
    output_path = tmp_path / "out.parquet"
    mosaic(synthetic_inputs, synthetic_overlays, output_path, overwrite=True)

    expected_issues_path = output_path.with_stem(output_path.stem + "_issues")
    assert expected_issues_path.exists()


def test_mosaic_issues_file_records_clip_empty_input(
    synthetic_inputs, synthetic_overlays, tmp_path
):
    """Inputs 3/4 are forced onto Overlay A, then dropped as clip-empty."""
    output_path = tmp_path / "out.parquet"
    issues_path = tmp_path / "issues.parquet"
    mosaic(
        synthetic_inputs,
        synthetic_overlays,
        output_path,
        issues_path,
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        rows = conn.execute(f"SELECT * FROM '{issues_path}'").fetchall()
        cols = [
            d[0] for d in conn.execute(f"SELECT * FROM '{issues_path}'").description
        ]

    expected_clip_empty_fids = {3, 4}
    assert len(rows) == len(expected_clip_empty_fids)
    by_fid = {dict(zip(cols, row, strict=True))["unit_a"]: row for row in rows}
    assert set(by_fid) == expected_clip_empty_fids
    for row in rows:
        parsed = dict(zip(cols, row, strict=True))
        assert parsed["kind"] == "clip-empty"
        assert parsed["overlay_fid"] == 1
        assert parsed["reason"] is not None
        assert parsed["geometry"] is not None


def test_mosaic_issues_file_absent_when_nothing_dropped(tmp_path):
    """Overlay B's single-input case succeeds cleanly, so no issues file is written."""
    input_path = tmp_path / "children_single.parquet"
    overlays_path = tmp_path / "parents_single.parquet"
    _write_synthetic(input_path, [_INPUT_WKT[2]])  # fid 3 only
    _write_synthetic(overlays_path, [_OVERLAY_WKT[1]])  # Overlay B only

    output_path = tmp_path / "out.parquet"
    issues_path = tmp_path / "issues.parquet"
    mosaic(input_path, overlays_path, output_path, issues_path, overwrite=True)

    assert not issues_path.exists()


# An overlay feature with a real interior hole (e.g. Lesotho inside South Africa);
# two already-extended input features exactly tile the outer square, no self-gap.
_ENCLAVE_OVERLAY_WKT = [
    (1, "POLYGON((0 0, 10 0, 10 10, 0 10, 0 0), (4 4, 6 4, 6 6, 4 6, 4 4))"),
]
_ENCLAVE_INPUT_WKT = [
    (1, "POLYGON((0 0, 5 0, 5 10, 0 10, 0 0))"),
    (2, "POLYGON((5 0, 10 0, 10 10, 5 10, 5 0))"),
]


def test_mosaic_tolerates_overlay_layer_enclave(tmp_path):
    """A real hole in the overlay's own shape must not raise."""
    input_path = tmp_path / "children_enclave.parquet"
    overlays_path = tmp_path / "parents_enclave.parquet"
    _write_synthetic(input_path, _ENCLAVE_INPUT_WKT)
    _write_synthetic(overlays_path, _ENCLAVE_OVERLAY_WKT)

    output_path = tmp_path / "out.parquet"
    issues_path = tmp_path / "issues.parquet"
    mosaic(input_path, overlays_path, output_path, issues_path, overwrite=True)

    assert output_path.exists()


def test_mosaic_clip_bounds_output_to_overlay(
    synthetic_inputs, synthetic_overlays, tmp_path
):
    """Oversized already-extended inputs clip down to the overlay's true extent."""
    output_path = tmp_path / "out.parquet"
    mosaic(synthetic_inputs, synthetic_overlays, output_path, overwrite=True)

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        area = conn.execute(f"""--sql
            SELECT ST_Area(ST_Union_Agg(geometry))
            FROM '{output_path}' WHERE id IN (1, 2)
        """).fetchone()[0]
    assert area == pytest.approx(_OVERLAY_A_AREA, abs=1e-6)


def test_mosaic_all_unassigned(tmp_path):
    """All input features unassigned: mosaic() must raise, not write an empty output."""
    input_path = tmp_path / "children_far.parquet"
    overlays_path = tmp_path / "parents_near.parquet"
    _write_synthetic(input_path, [_INPUT_WKT[3]])  # fid 4, far from any overlay feature
    _write_synthetic(overlays_path, _OVERLAY_WKT)

    output_path = tmp_path / "out.parquet"
    with pytest.raises(RuntimeError, match="no input polygon got an overlay"):
        mosaic(input_path, overlays_path, output_path, overwrite=True)


def test_mosaic_default_output_path(synthetic_inputs, synthetic_overlays):
    mosaic(synthetic_inputs, synthetic_overlays, overwrite=True)

    expected = synthetic_inputs.with_stem(synthetic_inputs.stem + "_mosaicked")
    assert expected.exists()


def test_cli_positional_args(synthetic_inputs, synthetic_overlays, tmp_path):
    output_path = tmp_path / "cli_out.parquet"
    result = CliRunner().invoke(
        cli,
        [
            "edge-mosaic",
            str(synthetic_inputs),
            str(synthetic_overlays),
            str(output_path),
        ],
    )
    assert result.exit_code == 0, result.output
    assert output_path.exists()


def test_cli_issues_file_option(synthetic_inputs, synthetic_overlays, tmp_path):
    output_path = tmp_path / "cli_out.parquet"
    issues_path = tmp_path / "cli_issues.parquet"
    result = CliRunner().invoke(
        cli,
        [
            "edge-mosaic",
            str(synthetic_inputs),
            str(synthetic_overlays),
            str(output_path),
            "--issues-file",
            str(issues_path),
        ],
    )
    assert result.exit_code == 0, result.output
    assert issues_path.exists()


def test_cli_clip_file_required(synthetic_inputs):
    result = CliRunner().invoke(cli, ["edge-mosaic", str(synthetic_inputs)])
    assert result.exit_code != 0
    assert "Missing argument" in result.output


def test_cli_error_on_existing_output(synthetic_inputs, synthetic_overlays, tmp_path):
    output_path = tmp_path / "exists.parquet"
    output_path.touch()
    result = CliRunner().invoke(
        cli,
        [
            "edge-mosaic",
            str(synthetic_inputs),
            str(synthetic_overlays),
            str(output_path),
            "--overwrite=false",
        ],
    )
    assert result.exit_code != 0
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "output already exists" in result.output


def test_mosaic_steps(synthetic_inputs, synthetic_overlays, tmp_path):
    """Each pipeline stage runs standalone, reusing one tmp_dir's DuckDB file."""
    output_path = tmp_path / "steps_out.parquet"
    work_dir = tmp_path / "work"
    for step in _STEPS:
        mosaic(
            synthetic_inputs,
            synthetic_overlays,
            output_path,
            tmp_dir=work_dir,
            step=step,
            overwrite=True,
        )
    assert output_path.exists()


def test_mosaic_never_invokes_extend_pipeline(
    synthetic_inputs, synthetic_overlays, tmp_path, monkeypatch
):
    """Regression guard: mosaic must never re-run extend's Voronoi pipeline."""

    def _boom(*_args, **_kwargs):
        msg = "mosaic must not invoke extend's Voronoi pipeline"
        raise AssertionError(msg)

    monkeypatch.setattr(attempt_module, "main", _boom)

    output_path = tmp_path / "out.parquet"
    mosaic(synthetic_inputs, synthetic_overlays, output_path, overwrite=True)
    assert output_path.exists()


def test_mosaic_multi_file_api(synthetic_inputs_split, synthetic_overlays, tmp_path):
    output_path = tmp_path / "out.parquet"
    mosaic(synthetic_inputs_split, synthetic_overlays, output_path, overwrite=True)

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        columns = {
            row[0] for row in conn.execute(f"DESCRIBE '{output_path}'").fetchall()
        }
        rows = conn.execute(f"SELECT id FROM '{output_path}' ORDER BY id").fetchall()
    assert "source_file" not in columns
    assert [r[0] for r in rows] == [1, 2]


# Two overlays share a slanted border, file a voting overlay 1 and file b overlay 2;
# their input borders cross it at different heights, leaving a seam the clean closes.
_SLANT_OVERLAYS = [
    (1, "POLYGON((0 0, 3 0, 3.3 3, 0 3, 0 0))"),
    (2, "POLYGON((3 0, 6 0, 6 3, 3.3 3, 3 0))"),
]
_SLANT_INPUTS_A = [
    (1, "POLYGON((-1 -1, 3.9 -1, 3.9 1.7, -1 1.7, -1 -1))"),
    (2, "POLYGON((-1 1.7, 3.9 1.7, 3.9 4, -1 4, -1 1.7))"),
]
_SLANT_INPUTS_B = [
    (3, "POLYGON((2.4 -1, 7 -1, 7 1.2, 5 1.2, 2.4 1.2, 2.4 -1))"),
    (4, "POLYGON((2.4 1.2, 5 1.2, 5 4, 2.4 4, 2.4 1.2))"),
    (5, "POLYGON((5 1.2, 7 1.2, 7 4, 5 4, 5 1.2))"),
]


def test_mosaic_cross_border_inputs_have_no_invalid_edges(tmp_path):
    overlay_path = tmp_path / "overlay.parquet"
    path_a, path_b = tmp_path / "a.parquet", tmp_path / "b.parquet"
    _write_synthetic(overlay_path, _SLANT_OVERLAYS)
    _write_synthetic(path_a, _SLANT_INPUTS_A)
    _write_synthetic(path_b, _SLANT_INPUTS_B)
    output_path = tmp_path / "out.parquet"
    mosaic([path_a, path_b], overlay_path, output_path, overwrite=True)

    issues_path = output_path.with_stem(output_path.stem + "_issues")
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        conn.execute(
            f"CREATE TABLE out AS SELECT geometry AS geom FROM '{output_path}'"
        )
        rows = conn.execute("SELECT count(*) FROM out").fetchone()[0]
        assert rows == len(_SLANT_INPUTS_A) + len(_SLANT_INPUTS_B)
        assert not has_invalid_edges(conn, "out")
        if issues_path.exists():
            kinds = conn.execute(f"SELECT kind FROM '{issues_path}'").fetchall()
            assert ("invalid-edge",) not in kinds


def test_mosaic_no_clean_reports_seams_as_invalid_edges(tmp_path):
    overlay_path = tmp_path / "overlay.parquet"
    path_a, path_b = tmp_path / "a.parquet", tmp_path / "b.parquet"
    _write_synthetic(overlay_path, _SLANT_OVERLAYS)
    _write_synthetic(path_a, _SLANT_INPUTS_A)
    _write_synthetic(path_b, _SLANT_INPUTS_B)
    output_path = tmp_path / "out.parquet"
    mosaic([path_a, path_b], overlay_path, output_path, overwrite=True, clean=False)

    issues_path = output_path.with_stem(output_path.stem + "_issues")
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        kinds = conn.execute(f"SELECT kind FROM '{issues_path}'").fetchall()
    assert ("invalid-edge",) in kinds


_CLEAN_SQUARE = (1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))")


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param(
            [_CLEAN_SQUARE, (2, "POLYGON((2 0, 5 0, 5 3, 2 3, 2 0))")], id="overlap"
        ),
        pytest.param(
            [(1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0),(1 1, 2 1, 2 2, 1 2, 1 1))")],
            id="gap",
        ),
        pytest.param(
            [
                _CLEAN_SQUARE,
                (2, "POLYGON((3 0, 3.000000001 0, 3.000000001 3, 3 3, 3 0))"),
            ],
            id="micro-polygon",
        ),
    ],
)
@pytest.mark.parametrize("multi_file", [False, True])
def test_mosaic_raises_on_unclean_input_naming_the_file(tmp_path, rows, multi_file):
    bad_path = tmp_path / "bad.parquet"
    overlay_path = tmp_path / "overlay.parquet"
    _write_synthetic(bad_path, rows)
    _write_synthetic(overlay_path, [(1, "POLYGON((0 0, 5 0, 5 3, 0 3, 0 0))")])
    paths = bad_path
    if multi_file:
        good_path = tmp_path / "good.parquet"
        _write_synthetic(good_path, [(9, "POLYGON((9 0, 10 0, 10 1, 9 1, 9 0))")])
        paths = [good_path, bad_path]
    with pytest.raises(RuntimeError, match=r"bad\.parquet is not a clean coverage"):
        mosaic(paths, overlay_path, tmp_path / "out.parquet", overwrite=True)


def test_mosaic_multi_file_merge_untagged_inputs_tagged_overlay(
    synthetic_overlays, tmp_path
):
    paths = []
    for fid, wkt in _INPUT_WKT[:2]:
        path = tmp_path / f"child_{fid}.parquet"
        with duckdb.connect() as conn:
            conn.execute("LOAD spatial")
            conn.execute(f"""
                COPY (SELECT {fid} AS input_id, ST_GeomFromText('{wkt}') AS geom)
                TO '{path}' (FORMAT PARQUET, GEOPARQUET_VERSION 'NONE')
            """)
        paths.append(path)
    output_path = tmp_path / "out.parquet"
    mosaic(paths, synthetic_overlays, output_path, merge=True, overwrite=True)

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        count = conn.execute(f"SELECT count(*) FROM '{output_path}'").fetchone()[0]
    assert count == len(paths) + 1


@pytest.mark.parametrize("own_code_field", [False, True])
def test_mosaic_multi_file_detached_keys_are_unique(tmp_path, own_code_field):
    notch = (
        "POLYGON(({x0} 0, {x2} 0, {x2} 0.008, {x1} 0.008, {x1} 0.009, "
        "{x3} 0.009, {x3} 0.0091, {x1} 0.0091, {x1} 0.01, {x0} 0.01, {x0} 0))"
    )
    overlays, paths, originals = [], [], []
    for i, dx in enumerate((0, 1)):
        x0, x1, x2, x3 = dx - 0.005, dx, dx + 0.01, dx + 0.00005
        overlays.append((i + 1, notch.format(x0=x0, x1=x1, x2=x2, x3=x3)))
        rows = [
            (2 * i + 1, f"POLYGON(({x1} 0, {x2} 0, {x2} 0.01, {x1} 0.01, {x1} 0))"),
            (2 * i + 2, f"POLYGON(({x0} 0, {x1} 0, {x1} 0.01, {x0} 0.01, {x0} 0))"),
        ]
        paths.append(tmp_path / f"children_{i}.parquet")
        _write_synthetic(paths[-1], rows, codes=True, ids=own_code_field)
        originals.append(tmp_path / f"original_{i}.parquet")
        _write_synthetic(originals[-1], rows, codes=True, keep_id=False)
    overlays_path = tmp_path / "parents.parquet"
    _write_synthetic(overlays_path, overlays)
    output_path = tmp_path / "out.parquet"
    issues_path = tmp_path / "issues.parquet"
    mosaic(
        paths,
        overlays_path,
        output_path,
        issues_path,
        overwrite=True,
        original_paths=originals,
        fill_schema=own_code_field,
        name_field="adm{n}_name" if own_code_field else None,
        code_field="adm{n}_id" if own_code_field else None,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        rows = conn.execute(
            f"SELECT key, fixed FROM '{issues_path}' WHERE kind = 'detached-part'"
        ).fetchall()
    keys = [k for k, _ in rows]
    assert len(set(keys)) == len(keys) == len(paths)
    assert all(fixed for _, fixed in rows)


def test_mosaic_multi_file_column_order_is_deterministic(synthetic_overlays, tmp_path):
    """UNION ALL BY NAME must not let caller-supplied file order pick the schema."""
    deep_path = tmp_path / "deep.parquet"
    with duckdb.connect() as conn:
        conn.execute("INSTALL spatial; LOAD spatial;")
        conn.execute(f"""--sql
            CREATE TABLE deep AS SELECT * FROM (VALUES
                (1, 'A1', 'B1', ST_GeomFromText('{_INPUT_WKT[0][1]}'))
            ) AS t(id, adm1_name, adm2_name, geom)
        """)
        conn.execute(f"COPY deep TO '{deep_path}'")

    shallow_path = tmp_path / "shallow.parquet"
    with duckdb.connect() as conn:
        conn.execute("INSTALL spatial; LOAD spatial;")
        conn.execute(f"""--sql
            CREATE TABLE shallow AS SELECT * FROM (VALUES
                (2, 'B2', ST_GeomFromText('{_INPUT_WKT[1][1]}'))
            ) AS t(id, adm2_name, geom)
        """)
        conn.execute(f"COPY shallow TO '{shallow_path}'")

    def _columns(paths, tag):
        output_path = tmp_path / f"out_{tag}.parquet"
        mosaic(list(paths), synthetic_overlays, output_path, overwrite=True)
        with duckdb.connect() as conn:
            conn.execute("LOAD spatial")
            return [
                row[0] for row in conn.execute(f"DESCRIBE '{output_path}'").fetchall()
            ]

    forward = _columns([deep_path, shallow_path], "forward")
    reverse = _columns([shallow_path, deep_path], "reverse")
    assert forward == reverse
    assert "adm1_name" in forward


def test_mosaic_multi_file_requires_output_path(
    synthetic_inputs_split, synthetic_overlays
):
    with pytest.raises(ValueError, match="output_path is required"):
        mosaic(synthetic_inputs_split, synthetic_overlays)


def test_mosaic_single_path_still_optional_output(synthetic_inputs, synthetic_overlays):
    """Contrast case: a single (non-list) path still defaults output_path."""
    mosaic(synthetic_inputs, synthetic_overlays, overwrite=True)
    assert synthetic_inputs.with_stem(synthetic_inputs.stem + "_mosaicked").exists()


def test_cli_glob_expansion(
    synthetic_inputs_split,  # noqa: ARG001 (write side effect is the point)
    synthetic_overlays,
    tmp_path,
):
    output_path = tmp_path / "out.parquet"
    pattern = str(tmp_path / "child_*.parquet")
    result = CliRunner().invoke(
        cli,
        ["edge-mosaic", pattern, str(synthetic_overlays), str(output_path)],
    )
    assert result.exit_code == 0, result.output

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        ids = [
            row[0]
            for row in conn.execute(
                f"SELECT id FROM '{output_path}' ORDER BY id"
            ).fetchall()
        ]
    assert ids == [1, 2]


def test_mosaic_file_majority_vote_overrides_input_plurality(
    synthetic_inputs_file_majority, synthetic_overlays, tmp_path
):
    """An input whose plurality favors another overlay follows its file majority."""
    output_path = tmp_path / "out.parquet"
    mosaic(
        synthetic_inputs_file_majority,
        synthetic_overlays,
        output_path,
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        rows = conn.execute(
            f"SELECT id, ST_Area(geometry) FROM '{output_path}' ORDER BY id"
        ).fetchall()
    assert [r[0] for r in rows] == [1, 2, 3]
    straddler_area = dict(rows)[2]
    assert straddler_area == pytest.approx(4.5, abs=1e-6)


def test_cli_extra_input_flag_combines_with_glob(
    synthetic_inputs_file_majority, synthetic_overlays, tmp_path
):
    """A glob-matched file plus a --input-flagged file both feed one combined run."""
    file_a, file_b = synthetic_inputs_file_majority
    output_path = tmp_path / "out.parquet"
    result = CliRunner().invoke(
        cli,
        [
            "edge-mosaic",
            str(file_a),
            str(synthetic_overlays),
            str(output_path),
            "--input",
            str(file_b),
        ],
    )
    assert result.exit_code == 0, result.output

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        ids = [
            row[0]
            for row in conn.execute(
                f"SELECT id FROM '{output_path}' ORDER BY id"
            ).fetchall()
        ]
    assert ids == [1, 2, 3]


def test_cli_glob_no_matches(synthetic_overlays, tmp_path):
    pattern = str(tmp_path / "nomatch_*.parquet")
    result = CliRunner().invoke(
        cli,
        [
            "edge-mosaic",
            pattern,
            str(synthetic_overlays),
            str(tmp_path / "out.parquet"),
        ],
    )
    assert result.exit_code != 0
    assert "no files matched" in result.output


def _write_with_code(path, rows):
    """rows: list of (fid, wkt, pcode)."""
    values = ", ".join(
        f"({fid}, ST_GeomFromText('{wkt}'), '{code}')" for fid, wkt, code in rows
    )
    with duckdb.connect() as conn:
        conn.execute("INSTALL spatial; LOAD spatial;")
        conn.execute(f"""--sql
            CREATE TABLE synth AS
            SELECT * FROM (VALUES {values}) AS t(id, geom, pcode)
        """)
        conn.execute(f"COPY synth TO '{path}'")


def _write_overlay_pcode_only(path, rows):
    """rows: list of (pid, wkt, pcode); no `id` column to collide with an input's."""
    values = ", ".join(
        f"({pid}, ST_GeomFromText('{wkt}'), '{code}')" for pid, wkt, code in rows
    )
    with duckdb.connect() as conn:
        conn.execute("INSTALL spatial; LOAD spatial;")
        conn.execute(f"""--sql
            CREATE TABLE synth AS
            SELECT * FROM (VALUES {values}) AS t(pid, geom, pcode)
        """)
        conn.execute(f"COPY synth TO '{path}'")


def test_match_overrides_spatial_and_reports_mismatch(tmp_path):
    """An input file's spatial vote picks overlay A, but its code says B."""
    overlays_path = tmp_path / "parents.parquet"
    _write_with_code(
        overlays_path,
        [
            (1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1"),
            (2, "POLYGON((10 0, 13 0, 13 3, 10 3, 10 0))", "P2"),
        ],
    )
    input_path = tmp_path / "children.parquet"
    _write_with_code(
        input_path,
        [
            (1, "POLYGON((1 0, 10.5 0, 10.5 1, 3 1, 1 1, 1 0))", "P2"),
            (2, "POLYGON((1 1, 3 1, 3 2, 1 2, 1 1))", "P2"),
        ],
    )

    output_path = tmp_path / "out.parquet"
    issues_path = tmp_path / "issues.parquet"
    mosaic(
        input_path,
        overlays_path,
        output_path,
        issues_path,
        match_column="pcode",
        overwrite=True,
    )

    assert output_path.exists()
    assert issues_path.exists()
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        area = conn.execute(
            f"SELECT ST_Area(geometry) FROM '{output_path}'"
        ).fetchone()[0]
        kinds = [
            row[0]
            for row in conn.execute(f"SELECT kind FROM '{issues_path}'").fetchall()
        ]
    # Clipped to overlay B's sliver (x:10-10.5), not overlay A's larger x:1-3.
    assert area == pytest.approx(0.5, abs=1e-6)
    assert sorted(kinds) == ["clip-empty", "code-mismatch", "code-mismatch", "gap"]


def test_match_falls_back_when_code_unmatched(tmp_path):
    overlays_path = tmp_path / "parents.parquet"
    _write_with_code(
        overlays_path,
        [(1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1")],
    )
    input_path = tmp_path / "children.parquet"
    _write_with_code(
        input_path,
        [(1, "POLYGON((0.5 0.5, 1 0.5, 1 1, 0.5 1, 0.5 0.5))", "NOPE")],
    )

    output_path = tmp_path / "out.parquet"
    issues_path = tmp_path / "issues.parquet"
    mosaic(
        input_path,
        overlays_path,
        output_path,
        issues_path,
        match_column="pcode",
        overwrite=True,
    )

    assert output_path.exists()
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        kinds = [
            row[0]
            for row in conn.execute(f"SELECT kind FROM '{issues_path}'").fetchall()
        ]
    assert sorted(kinds) == ["code-fallback", "gap"]


def test_cli_match_help():
    result = CliRunner().invoke(cli, ["edge-mosaic", "--help"])
    assert result.exit_code == 0
    assert "--match-column" in result.output
    assert "--overlay-match-column" in result.output
    assert "--input-match-column" in result.output


def test_mosaic_merge_columns_populates_output(tmp_path):
    overlays_path = tmp_path / "parents.parquet"
    _write_with_code(overlays_path, [(1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1")])
    input_path = tmp_path / "children.parquet"
    _write_synthetic(input_path, [_INPUT_WKT[0]])

    output_path = tmp_path / "out.parquet"
    mosaic(
        input_path,
        overlays_path,
        output_path,
        merge=True,
        overlay_include=["pcode"],
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        pcode = conn.execute(f"SELECT pcode FROM '{output_path}'").fetchone()[0]
    assert pcode == "P1"


def test_mosaic_merge_bare_carries_every_overlay_column(tmp_path):
    overlays_path = tmp_path / "parents.parquet"
    _write_overlay_pcode_only(
        overlays_path, [(1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1")]
    )
    input_path = tmp_path / "children.parquet"
    _write_synthetic(input_path, [_INPUT_WKT[0]])

    output_path = tmp_path / "out.parquet"
    mosaic(input_path, overlays_path, output_path, merge=True, overwrite=True)

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        row = conn.execute(f"SELECT id, pid, pcode FROM '{output_path}'").fetchone()
    assert row == (1, 1, "P1")


def test_mosaic_gap_fill_keeps_unmatched_overlay(tmp_path):
    """Overlay B (fid 2) gets zero matched inputs, so it carries through unclipped."""
    overlays_path = tmp_path / "parents.parquet"
    _write_with_code(
        overlays_path,
        [
            (1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1"),
            (2, "POLYGON((10 0, 13 0, 13 3, 10 3, 10 0))", "P2"),
        ],
    )
    input_path = tmp_path / "children.parquet"
    _write_synthetic(input_path, _INPUT_WKT)

    output_path = tmp_path / "out.parquet"
    issues_path = tmp_path / "issues.parquet"
    mosaic(
        input_path,
        overlays_path,
        output_path,
        issues_path,
        merge=True,
        overlay_include=["pcode"],
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        rows = conn.execute(
            f"SELECT pcode FROM '{output_path}' WHERE pcode = 'P2'"
        ).fetchall()
        issue_rows = conn.execute(
            f"SELECT kind, overlay_fid FROM '{issues_path}' WHERE kind = 'gap-fill'"
        ).fetchall()
    assert rows == [("P2",)]
    assert issue_rows == [("gap-fill", 2)]


def test_mosaic_gap_fill_still_reports_clip_empty_inputs(tmp_path):
    """Gap-fill rescues Overlay B; inputs 3/4 still clip-empty against Overlay A."""
    overlays_path = tmp_path / "parents.parquet"
    _write_with_code(
        overlays_path,
        [
            (1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1"),
            (2, "POLYGON((10 0, 13 0, 13 3, 10 3, 10 0))", "P2"),
        ],
    )
    input_path = tmp_path / "children.parquet"
    _write_synthetic(input_path, _INPUT_WKT)

    output_path = tmp_path / "out.parquet"
    issues_path = tmp_path / "issues.parquet"
    mosaic(
        input_path,
        overlays_path,
        output_path,
        issues_path,
        merge=True,
        overlay_include=["pcode"],
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        clip_empty_fids = {
            row[0]
            for row in conn.execute(
                f"SELECT unit_a FROM '{issues_path}' WHERE kind = 'clip-empty'"
            ).fetchall()
        }
    assert clip_empty_fids == {3, 4}


def test_mosaic_gap_fill_merged_columns_populated(tmp_path):
    """A gap-filled overlay's carried columns hold its own real value, not NULL."""
    overlays_path = tmp_path / "parents.parquet"
    _write_with_code(
        overlays_path,
        [
            (1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1"),
            (2, "POLYGON((10 0, 13 0, 13 3, 10 3, 10 0))", "P2"),
        ],
    )
    input_path = tmp_path / "children.parquet"
    _write_synthetic(input_path, _INPUT_WKT)

    output_path = tmp_path / "out.parquet"
    mosaic(
        input_path,
        overlays_path,
        output_path,
        merge=True,
        overlay_include=["pcode"],
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        pcodes = conn.execute(
            f"SELECT pcode FROM '{output_path}' ORDER BY pcode"
        ).fetchall()
    assert ("P2",) in pcodes


def test_cli_merge_gap_fill(tmp_path):
    overlays_path = tmp_path / "parents.parquet"
    _write_overlay_pcode_only(
        overlays_path,
        [
            (1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1"),
            (2, "POLYGON((10 0, 13 0, 13 3, 10 3, 10 0))", "P2"),
        ],
    )
    input_path = tmp_path / "children.parquet"
    _write_synthetic(input_path, _INPUT_WKT)
    output_path = tmp_path / "out.parquet"
    result = CliRunner().invoke(
        cli,
        [
            "edge-mosaic",
            str(input_path),
            str(overlays_path),
            str(output_path),
            "--merge",
        ],
    )
    assert result.exit_code == 0, result.output
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        columns = [
            d[0] for d in conn.execute(f"SELECT * FROM '{output_path}'").description
        ]
        pcodes = conn.execute(f"SELECT pcode FROM '{output_path}'").fetchall()
    assert "overlay_fid" not in columns
    assert ("P2",) in pcodes


def test_cli_merge_help():
    result = CliRunner().invoke(cli, ["edge-mosaic", "--help"])
    assert result.exit_code == 0
    assert "--merge" in result.output


def test_mosaic_input_exclude_drops_named_input_column(tmp_path):
    overlays_path = tmp_path / "parents.parquet"
    _write_overlay_pcode_only(
        overlays_path, [(1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1")]
    )
    input_path = tmp_path / "children.parquet"
    _write_synthetic(input_path, [_INPUT_WKT[0]])

    output_path = tmp_path / "out.parquet"
    mosaic(
        input_path,
        overlays_path,
        output_path,
        merge=True,
        input_exclude=["id"],
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        columns = {
            row[0] for row in conn.execute(f"DESCRIBE '{output_path}'").fetchall()
        }
    assert "id" not in columns
    assert "pcode" in columns


def test_mosaic_narrowing_flag_without_merge_raises(tmp_path):
    overlays_path = tmp_path / "parents.parquet"
    _write_with_code(overlays_path, [(1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1")])
    input_path = tmp_path / "children.parquet"
    _write_synthetic(input_path, [_INPUT_WKT[0]])

    with pytest.raises(ValueError, match="require merge"):
        mosaic(
            input_path,
            overlays_path,
            tmp_path / "out.parquet",
            overlay_include=["pcode"],
            overwrite=True,
        )


def test_mosaic_prefer_mutually_exclusive_with_narrowing_flags(tmp_path):
    overlays_path = tmp_path / "parents.parquet"
    _write_with_code(overlays_path, [(1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1")])
    input_path = tmp_path / "children.parquet"
    _write_synthetic(input_path, [_INPUT_WKT[0]])

    with pytest.raises(ValueError, match="mutually exclusive"):
        mosaic(
            input_path,
            overlays_path,
            tmp_path / "out.parquet",
            merge=True,
            prefer="overlay",
            overlay_include=["pcode"],
            overwrite=True,
        )


def test_mosaic_prefer_overlay_resolves_real_collision(tmp_path):
    """id/geom/pcode all overlap between the two layers; pcode is the real collision."""
    overlays_path = tmp_path / "parents.parquet"
    _write_with_code(overlays_path, [(1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1")])
    input_path = tmp_path / "children.parquet"
    _write_with_code(
        input_path,
        [(1, "POLYGON((0.5 0.5, 1 0.5, 1 1, 0.5 1, 0.5 0.5))", "CHILDVAL")],
    )

    output_path = tmp_path / "out.parquet"
    mosaic(
        input_path,
        overlays_path,
        output_path,
        merge=True,
        prefer="overlay",
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        pcode = conn.execute(f"SELECT pcode FROM '{output_path}'").fetchone()[0]
    assert pcode == "P1"


def test_mosaic_prefer_input_resolves_real_collision(tmp_path):
    overlays_path = tmp_path / "parents.parquet"
    _write_with_code(overlays_path, [(1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1")])
    input_path = tmp_path / "children.parquet"
    _write_with_code(
        input_path,
        [(1, "POLYGON((0.5 0.5, 1 0.5, 1 1, 0.5 1, 0.5 0.5))", "CHILDVAL")],
    )

    output_path = tmp_path / "out.parquet"
    mosaic(
        input_path,
        overlays_path,
        output_path,
        merge=True,
        prefer="input",
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        pcode = conn.execute(f"SELECT pcode FROM '{output_path}'").fetchone()[0]
    assert pcode == "CHILDVAL"


def test_mosaic_multi_file_zero_overlap_file_does_not_abort_batch(tmp_path):
    """A zero-overlap file in a 3+ file default-drop batch must not abort the run."""
    overlays_path = tmp_path / "parents.parquet"
    _write_synthetic(overlays_path, _OVERLAY_WKT)
    file_a = tmp_path / "file_a.parquet"
    file_b = tmp_path / "file_b.parquet"
    file_c = tmp_path / "file_c.parquet"
    _write_synthetic(file_a, [(1, "POLYGON((0.5 0.5, 1 0.5, 1 1, 0.5 1, 0.5 0.5))")])
    _write_synthetic(
        file_b, [(2, "POLYGON((10.5 0.5, 11 0.5, 11 1, 10.5 1, 10.5 0.5))")]
    )
    _write_synthetic(file_c, [(3, "POLYGON((100 80, 101 80, 101 81, 100 81, 100 80))")])

    output_path = tmp_path / "out.parquet"
    issues_path = tmp_path / "issues.parquet"
    mosaic(
        [file_a, file_b, file_c],
        overlays_path,
        output_path,
        issues_path,
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        ids = [
            row[0]
            for row in conn.execute(
                f"SELECT id FROM '{output_path}' ORDER BY id"
            ).fetchall()
        ]
        kinds = [
            row[0]
            for row in conn.execute(f"SELECT kind FROM '{issues_path}'").fetchall()
        ]
    assert ids == [1, 2]
    assert sorted(kinds) == ["gap", "gap", "unassigned"]


def test_mosaic_multi_file_code_join_fid_stays_unique(tmp_path):
    """Per-file fid_offset keeps input_fid globally unique across a 3+ file batch."""
    overlays_path = tmp_path / "parents.parquet"
    _write_with_code(
        overlays_path,
        [
            (1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1"),
            (2, "POLYGON((10 0, 13 0, 13 3, 10 3, 10 0))", "P2"),
            (3, "POLYGON((20 0, 23 0, 23 3, 20 3, 20 0))", "P3"),
        ],
    )
    file_a = tmp_path / "file_a.parquet"
    file_b = tmp_path / "file_b.parquet"
    file_c = tmp_path / "file_c.parquet"
    _write_with_code(
        file_a, [(1, "POLYGON((0.5 0.5, 1 0.5, 1 1, 0.5 1, 0.5 0.5))", "P1")]
    )
    _write_with_code(
        file_b, [(2, "POLYGON((10.5 0.5, 11 0.5, 11 1, 10.5 1, 10.5 0.5))", "P2")]
    )
    _write_with_code(
        file_c, [(3, "POLYGON((20.5 0.5, 21 0.5, 21 1, 20.5 1, 20.5 0.5))", "P3")]
    )

    output_path = tmp_path / "out.parquet"
    mosaic(
        [file_a, file_b, file_c],
        overlays_path,
        output_path,
        match_column="pcode",
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        columns = {
            row[0] for row in conn.execute(f"DESCRIBE '{output_path}'").fetchall()
        }
        rows = conn.execute(f"SELECT id FROM '{output_path}' ORDER BY id").fetchall()
    assert "source_file" not in columns
    assert [r[0] for r in rows] == [1, 2, 3]


def test_mosaic_multi_file_step_rejected(
    synthetic_inputs_split, synthetic_overlays, tmp_path
):
    with pytest.raises(ValueError, match="step is not supported"):
        mosaic(
            synthetic_inputs_split,
            synthetic_overlays,
            tmp_path / "out.parquet",
            step="assign",
            overwrite=True,
        )


def test_match_and_mosaic_merge_give_identical_results(tmp_path):
    """edge-match on raw input features == edge-mosaic on their edge-extend()ed version.

    Same --merge overlay-column carry and overlay gap-fill outcome either way,
    proving the two tools' --merge behavior is a true superset relationship.
    """
    overlays_path = tmp_path / "parents.parquet"
    _write_with_code(
        overlays_path,
        [
            (1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1"),
            (2, "POLYGON((10 0, 13 0, 13 3, 10 3, 10 0))", "P2"),
        ],
    )
    raw_inputs_path = tmp_path / "children.parquet"
    _write_synthetic(raw_inputs_path, [_INPUT_WKT[0]])  # only overlaps Overlay A

    extended_inputs_path = tmp_path / "children_extended.parquet"
    extend(raw_inputs_path, extended_inputs_path, overwrite=True)

    match_out = tmp_path / "match_out.parquet"
    match(
        raw_inputs_path,
        overlays_path,
        match_out,
        merge=True,
        overlay_include=["pcode"],
        overwrite=True,
    )
    mosaic_out = tmp_path / "mosaic_out.parquet"
    mosaic(
        extended_inputs_path,
        overlays_path,
        mosaic_out,
        merge=True,
        overlay_include=["pcode"],
        overwrite=True,
    )

    # A normally-clipped row's overlay_fid is dropped by the shared clip
    # engine (only a gap-fill row sets it explicitly), so compare on pcode.
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        match_pcodes = {
            row[0]
            for row in conn.execute(f"SELECT pcode FROM '{match_out}'").fetchall()
        }
        mosaic_pcodes = {
            row[0]
            for row in conn.execute(f"SELECT pcode FROM '{mosaic_out}'").fetchall()
        }
    assert match_pcodes == mosaic_pcodes == {"P1", "P2"}


def _write_admin_synthetic(path, rows: list[dict]) -> None:
    cols = [k for k in rows[0] if k != "wkt"]
    col_list = ", ".join([*cols, "geom"])
    values = ", ".join(
        "("
        + ", ".join(
            "NULL"
            if r[c] is None
            else f"'{r[c]}'"
            if isinstance(r[c], str)
            else str(r[c])
            for c in cols
        )
        + f", ST_GeomFromText('{r['wkt']}'))"
        for r in rows
    )
    with duckdb.connect() as conn:
        conn.execute("INSTALL spatial; LOAD spatial;")
        conn.execute(
            f"CREATE TABLE synth AS SELECT * FROM (VALUES {values}) AS t({col_list})"
        )
        conn.execute(f"COPY synth TO '{path}'")


_ADMIN_INPUT_ROWS = [
    {
        "adm1_code": "AA",
        "adm1_name": "Country A",
        "adm2_code": "AA01",
        "adm2_name": "Prov1",
        "wkt": _INPUT_WKT[0][1],
    },
    {
        "adm1_code": "AA",
        "adm1_name": "Country A",
        "adm2_code": None,
        "adm2_name": None,
        "wkt": _INPUT_WKT[1][1],
    },
]


@pytest.fixture
def admin_inputs(tmp_path):
    path = tmp_path / "admin_children.parquet"
    _write_admin_synthetic(path, _ADMIN_INPUT_ROWS)
    return path


def _columns_and_rows(path):
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        cols = [row[0] for row in conn.execute(f"DESCRIBE '{path}'").fetchall()]
        rows = conn.execute(f"SELECT * FROM '{path}'").fetchall()
    return cols, rows


def test_fill_schema_off_by_default_leaves_output_unchanged(
    admin_inputs, synthetic_overlays, tmp_path
):
    output_path = tmp_path / "out.parquet"
    mosaic(admin_inputs, synthetic_overlays, output_path, overwrite=True)
    cols, _ = _columns_and_rows(output_path)
    assert "level" not in cols


def test_fill_schema_stamps_depth_and_fills(admin_inputs, synthetic_overlays, tmp_path):
    output_path = tmp_path / "out.parquet"
    mosaic(
        admin_inputs, synthetic_overlays, output_path, overwrite=True, fill_schema=True
    )
    cols, rows = _columns_and_rows(output_path)
    assert "level" in cols
    lvl = cols.index("level")
    name2 = cols.index("adm2_name")

    by_level = {r[lvl]: r for r in rows}
    assert by_level[_LEVEL_2][name2] == "Prov1"
    assert by_level[_LEVEL_1][name2] == "Country A"


def test_cli_fill_schema_flag(admin_inputs, synthetic_overlays, tmp_path):
    output_path = tmp_path / "out.parquet"
    result = CliRunner().invoke(
        cli,
        [
            "edge-mosaic",
            str(admin_inputs),
            str(synthetic_overlays),
            str(output_path),
            "--fill-schema",
        ],
    )
    assert result.exit_code == 0, result.output
    cols, _ = _columns_and_rows(output_path)
    assert "level" in cols


def test_fill_schema_without_admin_columns_raises(
    synthetic_inputs, synthetic_overlays, tmp_path
):
    with pytest.raises(ValueError, match="no admin hierarchy level detected"):
        mosaic(
            synthetic_inputs,
            synthetic_overlays,
            tmp_path / "out.parquet",
            overwrite=True,
            fill_schema=True,
        )


def test_fill_depth_column_flag(admin_inputs, synthetic_overlays, tmp_path):
    output_path = tmp_path / "out.parquet"
    mosaic(
        admin_inputs,
        synthetic_overlays,
        output_path,
        overwrite=True,
        fill_schema=True,
        depth_column="adm_depth",
    )
    cols, _ = _columns_and_rows(output_path)
    assert "adm_depth" in cols
    assert "level" not in cols


def test_existing_depth_column_replaced(synthetic_overlays, tmp_path):
    stale = 99
    rows = [{**row, "level": stale} for row in _ADMIN_INPUT_ROWS]
    path = tmp_path / "stale.parquet"
    _write_admin_synthetic(path, rows)
    output_path = tmp_path / "out.parquet"
    mosaic(path, synthetic_overlays, output_path, overwrite=True, fill_schema=True)
    cols, rows = _columns_and_rows(output_path)
    assert cols.count("level") == 1
    assert stale not in {row[cols.index("level")] for row in rows}


def test_name_field_code_field_require_fill_schema(
    admin_inputs, synthetic_overlays, tmp_path
):
    with pytest.raises(ValueError, match="require fill_schema"):
        mosaic(
            admin_inputs,
            synthetic_overlays,
            tmp_path / "out.parquet",
            overwrite=True,
            name_field="adm{n}_name",
            code_field="adm{n}_code",
        )


def test_fill_schema_multi_file(synthetic_overlays, tmp_path):
    """Second insertion point: _mosaic_multi_file()'s own outputs branch."""
    path_a = tmp_path / "child_a.parquet"
    path_b = tmp_path / "child_b.parquet"
    _write_admin_synthetic(path_a, [_ADMIN_INPUT_ROWS[0]])
    _write_admin_synthetic(path_b, [_ADMIN_INPUT_ROWS[1]])
    output_path = tmp_path / "out.parquet"
    mosaic(
        [path_a, path_b],
        synthetic_overlays,
        output_path,
        overwrite=True,
        fill_schema=True,
    )
    cols, rows = _columns_and_rows(output_path)
    assert "level" in cols
    lvl = cols.index("level")
    assert {r[lvl] for r in rows} == {_LEVEL_1, _LEVEL_2}


def test_mosaic_raises_on_overlapping_overlay(synthetic_inputs, tmp_path):
    overlay_path = tmp_path / "overlay.parquet"
    _write_synthetic(
        overlay_path,
        [
            (1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))"),
            (2, "POLYGON((0 0, 1 0, 1 1, 0 1, 0 0))"),
        ],
    )
    with pytest.raises(ValueError, match=r"pair\(s\) overlap"):
        mosaic(synthetic_inputs, overlay_path, tmp_path / "out.parquet")


def test_mosaic_raises_on_overlapping_files_with_one_overlay_polygon(tmp_path):
    overlay_path = tmp_path / "overlay.parquet"
    path_a, path_b = tmp_path / "a.parquet", tmp_path / "b.parquet"
    _write_synthetic(overlay_path, [(1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))")])
    _write_synthetic(path_a, [(1, "POLYGON((-1 -1, 4 -1, 4 4, -1 4, -1 -1))")])
    _write_synthetic(path_b, [(2, "POLYGON((0 0, 2 0, 2 2, 0 2, 0 0))")])
    with pytest.raises(ValueError, match="assigned to overlay fid 1 overlap"):
        mosaic([path_a, path_b], overlay_path, tmp_path / "out.parquet")


def test_mosaic_merge_keeps_overlapping_passthrough_files_whole(tmp_path):
    """Two unmatched files that overlap each other both stay unclipped and uncleaned."""
    overlays_path = tmp_path / "parents.parquet"
    _write_overlay_pcode_only(
        overlays_path, [(1, "POLYGON((0 0, 4 0, 4 4, 0 4, 0 0))", "P1")]
    )
    paths = []
    for fid, wkt in [
        (1, "POLYGON((0 0, 4 0, 4 4, 0 4, 0 0))"),
        (2, "POLYGON((10 0, 14 0, 14 4, 10 4, 10 0))"),
        (3, "POLYGON((12 0, 16 0, 16 4, 12 4, 12 0))"),
    ]:
        paths.append(tmp_path / f"in{fid}.parquet")
        _write_synthetic(paths[-1], [(fid, wkt)])
    output_path = tmp_path / "out.parquet"
    mosaic(paths, overlays_path, output_path, merge=True, overwrite=True)

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        areas = conn.execute(
            f"SELECT id, ST_Area(geometry) FROM '{output_path}' ORDER BY id"
        ).fetchall()
    assert areas == [(1, 16.0), (2, 16.0), (3, 16.0)]


def _write_columns(path, columns, values):
    """Write one row of `values` (WKT last) under `columns` (geom last) to path."""
    sql = ", ".join(
        [*(repr(v) for v in values[:-1]), f"ST_GeomFromText('{values[-1]}')"]
    )
    with duckdb.connect() as conn:
        conn.execute("INSTALL spatial; LOAD spatial;")
        conn.execute(f"""--sql
            CREATE TABLE t AS SELECT * FROM (VALUES ({sql})) AS t({", ".join(columns)})
        """)
        conn.execute(f"COPY t TO '{path}'")


@pytest.mark.parametrize("input_exclude", [None, ["id"]])
def test_mosaic_merge_multi_file_columns_follow_every_file(tmp_path, input_exclude):
    overlays_path = tmp_path / "parents.parquet"
    _write_overlay_pcode_only(
        overlays_path, [(1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1")]
    )
    deep, shallow = tmp_path / "deep.parquet", tmp_path / "shallow.parquet"
    _write_columns(
        deep, ["id", "adm1_name", "adm2_name", "geom"], [1, "A", "A1", _INPUT_WKT[0][1]]
    )
    _write_columns(
        shallow, ["id", "adm1_name", "note", "geom"], [2, "B", "x", _INPUT_WKT[1][1]]
    )

    output_path = tmp_path / "out.parquet"
    mosaic(
        [deep, shallow],
        overlays_path,
        output_path,
        merge=True,
        input_exclude=input_exclude,
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        rows = conn.execute(f"""--sql
            SELECT adm1_name, adm2_name, note FROM '{output_path}'
            WHERE adm1_name IS NOT NULL ORDER BY 1
        """).fetchall()
    assert rows == [("A", "A1", None), ("B", None, "x")]


def test_mosaic_multi_file_issue_rows_share_one_fid_space(synthetic_overlays, tmp_path):
    path_a, path_b = tmp_path / "a.parquet", tmp_path / "b.parquet"
    _write_synthetic(path_a, [(1, "POLYGON((-1 -1, 4 -1, 4 1.5, -1 1.5, -1 -1))")])
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        # The extra column sorts b first, so its fids come before a's.
        conn.execute(f"""
            COPY (SELECT * FROM (VALUES
                (2, 'x', ST_GeomFromText(
                    'POLYGON((-1 1.5, 1 1.5, 4 1.5, 4 4, -1 4, -1 1.5))'
                )),
                (3, 'x', ST_GeomFromText('POLYGON((20 20, 21 20, 21 21, 20 20))'))
            ) AS t(id, extra, geom)) TO '{path_b}'
        """)
    output_path = tmp_path / "out.parquet"
    issues_path = tmp_path / "issues.parquet"
    mosaic([path_a, path_b], synthetic_overlays, output_path, issues_path, clean=False)

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        rows = dict(
            conn.execute(f"""
                SELECT kind, list(DISTINCT u ORDER BY u) FROM (
                    SELECT kind, unnest([unit_a, unit_b]) AS u FROM '{issues_path}'
                ) WHERE u IS NOT NULL GROUP BY kind
            """).fetchall()
        )
    assert rows == {"invalid-edge": [1, 3], "clip-empty": [2]}


def test_mosaic_leaves_passthrough_rows_out_of_the_invalid_edge_check(
    synthetic_overlays, tmp_path
):
    matched = tmp_path / "matched.parquet"
    far_a, far_b = tmp_path / "far_a.parquet", tmp_path / "far_b.parquet"
    _write_synthetic(matched, [(1, "POLYGON((-1 -1, 4 -1, 4 4, -1 4, -1 -1))")])
    _write_synthetic(far_a, [(2, "POLYGON((100 80, 102 80, 102 82, 100 82, 100 80))")])
    _write_synthetic(far_b, [(3, "POLYGON((101 80, 103 80, 103 82, 101 82, 101 80))")])
    output_path = tmp_path / "out.parquet"
    issues_path = tmp_path / "issues.parquet"
    mosaic(
        [matched, far_a, far_b],
        synthetic_overlays,
        output_path,
        issues_path,
        merge=True,
        prefer="input",
        clean=False,
        overwrite=True,
    )

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        conn.execute(f"""
            CREATE TABLE far AS SELECT geometry AS geom FROM '{output_path}'
            WHERE id IN (2, 3)
        """)
        kinds = conn.execute(
            f"SELECT kind, count(*) FROM '{issues_path}' GROUP BY 1 ORDER BY 1"
        ).fetchall()
        assert has_invalid_edges(conn, "far")
    assert kinds == [("gap-fill", 1), ("passthrough", 2)]


@pytest.mark.parametrize("clean", [True, False])
def test_mosaic_reports_overlay_area_no_input_covers(tmp_path, clean):
    overlays_path = tmp_path / "parents.parquet"
    _write_synthetic(
        overlays_path,
        [
            (
                1,
                "MULTIPOLYGON(((0 0, 3 0, 3 3, 0 3, 0 0)), ((5 0, 6 0, 6 1, 5 0)))",
            ),
            (2, "POLYGON((3 0, 4 0, 4 3, 3 3, 3 0))"),
        ],
    )
    input_path = tmp_path / "children.parquet"
    _write_synthetic(
        input_path,
        [
            (1, "POLYGON((-1 -1, 1.5 -1, 1.5 4, -1 4, -1 -1))"),
            (2, "POLYGON((1.5 -1, 4.5 -1, 4.5 4, 1.5 4, 1.5 -1))"),
        ],
    )
    output_path = tmp_path / "out.parquet"
    issues_path = tmp_path / "issues.parquet"
    mosaic(input_path, overlays_path, output_path, issues_path, clean=clean)

    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        rows = conn.execute(f"""
            SELECT overlay_fid, ST_Area(geometry), reason FROM '{issues_path}'
            WHERE kind = 'gap'
        """).fetchall()
    assert rows == [(1, pytest.approx(0.5), "overlay area no output row covers")]


def _write_fill_layers(tmp_path):
    overlays_path = tmp_path / "parents.parquet"
    _write_overlay_pcode_only(
        overlays_path,
        [
            (1, "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))", "P1"),
            (2, "POLYGON((10 0, 13 0, 13 3, 10 3, 10 0))", "P2"),
        ],
    )
    input_path = tmp_path / "children.parquet"
    _write_with_code(input_path, [(fid, wkt, f"C{fid}") for fid, wkt in _INPUT_WKT[:2]])
    return input_path, overlays_path


@pytest.mark.parametrize("multi_file", [False, True])
def test_mosaic_fill_sets_input_columns_on_unmatched_overlay(tmp_path, multi_file):
    input_path, overlays_path = _write_fill_layers(tmp_path)
    output_path = tmp_path / "out.parquet"
    mosaic(
        [input_path] if multi_file else input_path,
        overlays_path,
        output_path,
        merge=True,
        overlay_include=["pid"],
        fill={"pcode": "pcode", "id": "pid"},
        overwrite=True,
    )
    with duckdb.connect() as conn:
        rows = conn.execute(
            f"SELECT pid, id, pcode FROM '{output_path}' ORDER BY pcode"
        ).fetchall()
    assert rows == [(1, 1, "C1"), (1, 2, "C2"), (2, 2, "P2")]


def test_cli_fill(tmp_path):
    input_path, overlays_path = _write_fill_layers(tmp_path)
    output_path = tmp_path / "out.parquet"
    result = CliRunner().invoke(
        cli,
        [
            "edge-mosaic",
            str(input_path),
            str(overlays_path),
            str(output_path),
            "--merge",
            "--overlay-include",
            "pid",
            "--fill",
            "pcode=pcode",
        ],
    )
    assert result.exit_code == 0, result.output
    with duckdb.connect() as conn:
        rows = conn.execute(
            f"SELECT pcode FROM '{output_path}' WHERE pid = 2"
        ).fetchall()
    assert rows == [("P2",)]


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"fill": {"pcode": "pcode"}}, "require merge"),
        ({"merge": True, "fill": {"nope": "pcode"}}, "not a kept input column"),
        (
            {"merge": True, "overlay_include": ["pid"], "fill": {"pcode": "nope"}},
            "not an overlay column",
        ),
        (
            {"merge": True, "overlay_include": ["pid"], "fill": {"pcode": "fid"}},
            "not an overlay column",
        ),
        (
            {"merge": True, "fill": {"pcode": "pid"}},
            "also a copied overlay column",
        ),
        (
            {"merge": True, "overlay_include": ["pid"], "fill": {"id": "pcode"}},
            "can't convert",
        ),
    ],
)
def test_mosaic_fill_errors(tmp_path, kwargs, match):
    input_path, overlays_path = _write_fill_layers(tmp_path)
    with pytest.raises(ValueError, match=match):
        mosaic(input_path, overlays_path, tmp_path / "out.parquet", **kwargs)


@pytest.mark.parametrize("original_rows", [None, [(9, _INPUT_WKT[0][1])]])
def test_mosaic_runs_without_unpaired_originals(tmp_path, caplog, original_rows):
    inputs, originals = tmp_path / "in.parquet", tmp_path / "orig.parquet"
    _write_synthetic(inputs, _INPUT_WKT[:2], codes=True)
    _write_synthetic(
        originals, original_rows or _INPUT_WKT[:2], codes=original_rows is not None
    )
    overlays = tmp_path / "overlays.parquet"
    _write_synthetic(overlays, _OVERLAY_WKT)
    output_path = tmp_path / "out.parquet"
    with caplog.at_level(logging.WARNING):
        mosaic(
            inputs,
            overlays,
            output_path,
            original_paths=originals,
        )
    assert output_path.exists()
    assert "runs without originals" in caplog.text
    if original_rows:
        assert f"no detectable code column, so pairs nothing in {inputs}" in caplog.text


@pytest.mark.parametrize("multi", [False, True], ids=["single", "multi"])
def test_one_feature_input_pairs_no_original_quietly(tmp_path, caplog, multi):
    inputs, originals = tmp_path / "in.parquet", tmp_path / "orig.parquet"
    _write_synthetic(inputs, _INPUT_WKT[:1], codes=True)
    _write_synthetic(originals, [(9, _INPUT_WKT[0][1])], codes=True)
    overlays = tmp_path / "overlays.parquet"
    _write_synthetic(overlays, _OVERLAY_WKT)
    with caplog.at_level(logging.WARNING):
        mosaic(
            [inputs] if multi else inputs,
            overlays,
            tmp_path / "out.parquet",
            original_paths=originals,
        )
    assert "original" not in caplog.text


def test_far_unkeyed_original_skips_code_warning(tmp_path, caplog):
    inputs = tmp_path / "in.parquet"
    _write_synthetic(inputs, _INPUT_WKT[:2], codes=True)
    far = tmp_path / "missing.parquet"
    keyless = {}
    with duckdb.connect() as conn, caplog.at_level(logging.WARNING):
        conn.execute("INSTALL spatial; LOAD spatial;")
        load_input(conn, "t", [inputs])
        _load_nearby_originals(
            conn, "t", [(far, (100, 60, 101, 61))], {far: None}, inputs, keyless=keyless
        )
    assert "none is near it" in caplog.text
    assert keyless == {}


def test_unkeyed_original_warns_once_naming_every_input(tmp_path, caplog):
    first, second = tmp_path / "a.parquet", tmp_path / "b.parquet"
    _write_synthetic(first, _INPUT_WKT[:2], codes=True)
    _write_synthetic(second, _INPUT_WKT[1:3], codes=True)
    unkeyed = tmp_path / "unkeyed.parquet"
    keyless = {}
    with duckdb.connect() as conn, caplog.at_level(logging.WARNING):
        conn.execute("INSTALL spatial; LOAD spatial;")
        for path in (first, second):
            load_input(conn, "t", [path])
            _load_nearby_originals(
                conn,
                "t",
                [(unkeyed, (-5, -5, 20, 20))],
                {unkeyed: None},
                path,
                keyless=keyless,
            )
        _warn_keyless(keyless)
    warned = [r for r in caplog.records if "no detectable code column" in r.message]
    assert len(warned) == 1
    assert f"{first}, {second}" in warned[0].message


def test_one_feature_input_drops_previous_original_view(tmp_path):
    pair, single = tmp_path / "pair.parquet", tmp_path / "single.parquet"
    _write_synthetic(pair, _INPUT_WKT[:2], codes=True)
    _write_synthetic(single, _INPUT_WKT[2:3], codes=True)
    with duckdb.connect() as conn:
        conn.execute("INSTALL spatial; LOAD spatial;")
        load_input(conn, "t", [pair])
        load_original(conn, "t", {pair: "adm1_pcode"})
        assert _paired_original(conn, "t") is not None
        load_input(conn, "t", [single])
        assert not _needs_originals(conn, "t", single)
        assert _paired_original(conn, "t") is None


def test_multi_file_unkeyed_original_warns_once(tmp_path, caplog):
    first, second, single = (tmp_path / f"{n}.parquet" for n in "abc")
    _write_synthetic(first, _INPUT_WKT[:2], codes=True)
    _write_synthetic(
        second,
        [
            (1, "POLYGON((9 -1, 11.5 -1, 11.5 4, 9 4, 9 -1))"),
            (2, "POLYGON((11.5 -1, 14 -1, 14 4, 11.5 4, 11.5 -1))"),
        ],
        codes=True,
    )
    _write_synthetic(single, [(1, "POLYGON((19 -1, 24 -1, 24 4, 19 4, 19 -1))")])
    overlays, original = tmp_path / "overlays.parquet", tmp_path / "orig.parquet"
    _write_synthetic(
        overlays, [*_OVERLAY_WKT, (3, "POLYGON((20 0, 23 0, 23 3, 20 3, 20 0))")]
    )
    _write_synthetic(original, [(1, "POLYGON((-5 -5, 24 -5, 24 5, -5 5, -5 -5))")])
    with caplog.at_level(logging.WARNING):
        mosaic(
            [first, second, single],
            overlays,
            tmp_path / "out.parquet",
            original_paths=original,
        )
    warned = [r for r in caplog.records if "no detectable code column" in r.message]
    assert len(warned) == 1
    assert str(first) in warned[0].message
    assert str(second) in warned[0].message
    assert str(single) not in warned[0].message


@pytest.mark.parametrize("second_id", ["NULL", 9], ids=["null", "unmatched"])
def test_unkeyed_originals_pair_by_file(tmp_path, second_id):
    inputs, originals = tmp_path / "in.parquet", tmp_path / "orig.parquet"
    _write_synthetic(inputs, _INPUT_WKT[:2], codes=True)
    _write_synthetic(
        originals, [(1, _INPUT_WKT[0][1]), (second_id, _INPUT_WKT[1][1])], codes=True
    )
    with duckdb.connect() as conn:
        conn.execute("INSTALL spatial; LOAD spatial;")
        load_input(conn, "t", [inputs])
        load_original(conn, "t", {originals: "adm1_pcode"})
        rows = conn.execute(
            "SELECT input_fid, source_file FROM t_original_01 ORDER BY 1"
        ).fetchall()
    assert rows == [(1, None), (None, str(inputs))]


def test_mosaic_warns_on_unmatched_original_codes(tmp_path, caplog):
    inputs, originals = tmp_path / "in.parquet", tmp_path / "orig.parquet"
    _write_synthetic(inputs, _INPUT_WKT[:2], codes=True)
    rows = [(1, _INPUT_WKT[0][1]), (9, _INPUT_WKT[1][1])]
    _write_synthetic(originals, rows, codes=True, keep_id=False)
    overlays = tmp_path / "overlays.parquet"
    _write_synthetic(overlays, _OVERLAY_WKT)
    with caplog.at_level(logging.WARNING):
        mosaic(inputs, overlays, tmp_path / "out.parquet", original_paths=originals)
    assert "runs without originals" not in caplog.text
    assert "1 adm1_pcode codes match no input feature" in caplog.text


@pytest.mark.parametrize("odd_id", [1, "NULL", 9], ids=["keyed", "null", "unmatched"])
def test_unkeyed_original_keeps_detached_piece(tmp_path, odd_id):
    notch = (
        "POLYGON((-0.01 0, 0.01 0, 0.01 0.008, 0 0.008, 0 0.009, 0.00005 0.009, "
        "0.00005 0.0091, 0 0.0091, 0 0.01, -0.01 0.01, -0.01 0))"
    )
    odd = "POLYGON((0 0, 0.01 0, 0.01 0.01, 0 0.01, 0 0))"
    even = "POLYGON((-0.005 0, 0 0, 0 0.01, -0.005 0.01, -0.005 0))"
    third = "POLYGON((-0.01 0, -0.005 0, -0.005 0.01, -0.01 0.01, -0.01 0))"
    inputs, originals = tmp_path / "in.parquet", tmp_path / "orig.parquet"
    _write_synthetic(inputs, [(1, odd), (2, even), (3, third)], codes=True)
    odd_original = (
        "MULTIPOLYGON(((0 0, 0.01 0, 0.01 0.008, 0 0.008, 0 0)), "
        "((0 0.009, 0.00005 0.009, 0.00005 0.0091, 0 0.0091, 0 0.009)))"
    )
    rows = [(odd_id, odd_original), (2, even), (3, third)]
    _write_synthetic(originals, rows, codes=True, keep_id=False)
    overlays, issues = tmp_path / "overlays.parquet", tmp_path / "issues.parquet"
    _write_synthetic(overlays, [(1, notch)])
    mosaic(inputs, overlays, tmp_path / "out.parquet", issues, original_paths=originals)
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        rows = conn.execute(
            f"SELECT fixed, reason FROM '{issues}' WHERE kind = 'detached-part'"
        ).fetchall()
    assert rows == [(False, "kept: matches original shape")]


def test_no_nearby_original_loads_none(tmp_path):
    inputs = tmp_path / "in.parquet"
    _write_synthetic(inputs, _INPUT_WKT[:2], codes=True)
    far = tmp_path / "missing.parquet"
    with duckdb.connect() as conn:
        conn.execute("INSTALL spatial; LOAD spatial;")
        load_input(conn, "t", [inputs])
        _load_nearby_originals(
            conn,
            "t",
            [(far, (100, 60, 101, 61))],
            {far: "adm1_pcode"},
            inputs,
            keyless={},
        )
        assert _paired_original(conn, "t") is None


def test_original_bboxes_warns_on_world_clip(tmp_path, caplog):
    path = tmp_path / "orig.parquet"
    _write_synthetic(path, [(1, "POLYGON((179 0, 180.5 0, 180.5 1, 179 1, 179 0))")])
    with caplog.at_level(logging.WARNING), duckdb.connect() as conn:
        conn.execute("INSTALL spatial; LOAD spatial;")
        ((_, bbox),) = _original_bboxes(conn, [path])
    assert f"{path}: fitted 1 feature(s)" in caplog.text
    assert bbox == (-180, 0, 180, 1)


def test_mosaic_restore_dropped_keeps_unit_outside_every_overlay(
    synthetic_inputs, synthetic_overlays, tmp_path
):
    """Input 4 touches no overlay polygon, so it's restored; input 3 crosses B."""
    output_path, issues_path = tmp_path / "out.parquet", tmp_path / "issues.parquet"
    mosaic(
        synthetic_inputs,
        synthetic_overlays,
        output_path,
        issues_path,
        restore_dropped=True,
    )
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        kinds = conn.execute(
            f"SELECT unit_a, kind FROM '{issues_path}' ORDER BY ALL"
        ).fetchall()
        kept = conn.execute(
            "SELECT ST_Equals(geometry, ST_GeomFromText("
            "'POLYGON((100 80, 101 80, 101 81, 100 81, 100 80))')) "
            f"FROM '{output_path}' WHERE id = 4"
        ).fetchall()
    assert kinds == [(3, "clip-empty"), (4, "restored")]
    assert kept == [(True,)]


def test_mosaic_multi_file_restores_an_island_file(synthetic_overlays, tmp_path):
    """A second file holding only a far island has no winner and is restored."""
    main_path, island_path = tmp_path / "main.parquet", tmp_path / "island.parquet"
    _write_synthetic(main_path, _INPUT_WKT[:2])
    _write_synthetic(island_path, _INPUT_WKT[3:])
    output_path, issues_path = tmp_path / "out.parquet", tmp_path / "issues.parquet"
    mosaic(
        [main_path, island_path],
        synthetic_overlays,
        output_path,
        issues_path,
        restore_dropped=True,
    )
    with duckdb.connect() as conn:
        conn.execute("LOAD spatial")
        kinds = conn.execute(f"SELECT kind FROM '{issues_path}'").fetchall()
        kept = conn.execute(f"SELECT count(*) FROM '{output_path}' WHERE id = 4")
        kept = kept.fetchall()
    assert ("restored",) in kinds
    assert kept == [(1,)]
