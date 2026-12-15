"""Public API: supplied capitals re-keyed to the new codes of their units."""

from logging import getLogger
from pathlib import Path

from topo_tools.core.duckdb_utils import (
    maybe_export_debug_tables,
    pipeline_connection,
    resolve_tmp_dir,
)
from topo_tools.core.io import (
    check_overwrite,
    default_output_path,
    export_issues_table,
    input_basename,
    resolve_input_path,
)
from topo_tools.core.package_capitals import _03_capitals as capitals_stage
from topo_tools.core.package_points import _01_inputs as inputs
from topo_tools.core.package_points import _02_points as points_stage
from topo_tools.core.package_points import _04_outputs as outputs
from topo_tools.core.schema_map._level_columns import detect_levels_with_root
from topo_tools.core.schema_map._levels import detect_levels
from topo_tools.core.schema_map._target_schema import resolve_explicit_target_schema

logger = getLogger(__name__)

_STEP_ORDER = ["inputs", "units", "capitals", "outputs"]

_STEP_TABLES = {
    "inputs": ["{n}_01"],
    "units": ["{n}_02", "{n}_02_units"],
    "capitals": ["{n}_03", "{n}_03_issues"],
    "outputs": [],
}


def package_capitals(  # noqa: C901, PLR0913
    input_path: str | Path,
    capitals_path: str | Path,
    output_path: str | Path | None = None,
    name_field: str | None = None,
    code_field: str | None = None,
    *,
    depth_column: str = "level",
    issues_path: str | Path | None = None,
    block: bool = True,
    min_level: int | None = None,
    threads: int | None = None,
    tmp_dir: str | Path | None = None,
    overwrite: bool = True,
    debug: bool = False,
    step: str | None = None,
    check_topology: bool = True,
) -> None:
    """Re-key each supplied capital to the unit it represents, never moving it.

    With no name_field/code_field, levels are auto-detected.
    """
    if step is not None and step not in _STEP_ORDER:
        msg = f"step must be one of {_STEP_ORDER}, got {step!r}"
        raise ValueError(msg)

    input_path = resolve_input_path(input_path)
    output_path = (
        Path(output_path)
        if output_path is not None
        else default_output_path(input_path, "_capitals")
    )
    issues_path = (
        Path(issues_path)
        if issues_path is not None
        else output_path.with_name(f"{output_path.stem}_issues.parquet")
    )
    for path in (output_path, issues_path):
        check_overwrite(path, overwrite=overwrite)
    schema = resolve_explicit_target_schema(name_field, code_field)

    name = input_basename(input_path).replace(".", "_") + "_package_capitals"

    with (
        resolve_tmp_dir(tmp_dir, debug=debug) as tmp_dir_path,
        pipeline_connection(
            name, tmp_dir_path, threads=threads, debug=debug, step=step
        ) as conn,
    ):
        logger.info("starting: %s", name)
        for s in _STEP_ORDER:
            if step and step != s:
                continue
            if debug:
                logger.info("=== %s ===", s)
            if s == "inputs":
                inputs.main(conn, name, input_path, check_topology=check_topology)
            elif s == "units":
                if schema is not None:
                    levels = detect_levels(conn, f"{name}_01", schema)
                else:
                    levels = sorted(detect_levels_with_root(conn, f"{name}_01"))
                points_stage.main(
                    conn,
                    name,
                    levels,
                    schema,
                    depth_column,
                    min_level=min_level,
                    keep_units=True,
                )
            elif s == "capitals":
                errors = capitals_stage.main(
                    conn, name, resolve_input_path(capitals_path), depth_column
                )
                export_issues_table(conn, f"{name}_03_issues", issues_path)
                if errors and block:
                    msg = f"{errors} capital error(s), see {issues_path}"
                    raise ValueError(msg)
            elif s == "outputs":
                outputs.main(conn, name, f"{name}_03", output_path, debug=debug)
        maybe_export_debug_tables(
            conn, tmp_dir_path, name, step, _STEP_TABLES, debug=debug
        )
        logger.info("done: %s", name)
