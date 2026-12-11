"""Public API: a deduplicated shared+exterior admin boundary line network."""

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
    input_basename,
    resolve_input_path,
)
from topo_tools.core.package_lines import _01_inputs as inputs
from topo_tools.core.package_lines import _02_boundaries as boundaries_stage
from topo_tools.core.package_lines import _03_reference as reference_stage
from topo_tools.core.package_lines import _04_outputs as outputs
from topo_tools.core.schema_map._level_columns import detect_levels_with_root
from topo_tools.core.schema_map._levels import detect_levels
from topo_tools.core.schema_map._target_schema import resolve_explicit_target_schema

logger = getLogger(__name__)

_STEP_ORDER = ["inputs", "boundaries", "reference", "outputs"]

_STEP_TABLES = {
    "inputs": ["{n}_01"],
    "boundaries": ["{n}_02"],
    "reference": ["{n}_03"],
    "outputs": [],
}


def package_lines(  # noqa: PLR0913
    input_path: str | Path,
    output_path: str | Path | None = None,
    name_field: str | None = None,
    code_field: str | None = None,
    *,
    depth_column: str = "level",
    reference_lines: str | Path | None = None,
    min_level: int | None = None,
    threads: int | None = None,
    tmp_dir: str | Path | None = None,
    overwrite: bool = True,
    debug: bool = False,
    step: str | None = None,
    check_topology: bool = True,
) -> None:
    """Deduplicated shared+exterior boundary lines, classified by admin level.

    With no name_field/code_field, levels are auto-detected. reference_lines
    cuts the outline where that layer's lines break and adds their columns.
    """
    if step is not None and step not in _STEP_ORDER:
        msg = f"step must be one of {_STEP_ORDER}, got {step!r}"
        raise ValueError(msg)

    input_path = resolve_input_path(input_path)
    output_path = (
        Path(output_path)
        if output_path is not None
        else default_output_path(input_path, "_lines")
    )
    check_overwrite(output_path, overwrite=overwrite)
    schema = resolve_explicit_target_schema(name_field, code_field)

    name = input_basename(input_path).replace(".", "_") + "_package_lines"
    final = f"{name}_03" if reference_lines is not None else f"{name}_02"
    code: str | None = None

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
            elif s == "boundaries":
                if schema is not None:
                    levels = detect_levels(conn, f"{name}_01", schema)
                else:
                    levels = sorted(detect_levels_with_root(conn, f"{name}_01"))
                code = boundaries_stage.main(
                    conn, name, levels, schema, depth_column, min_level=min_level
                )
            elif s == "reference" and reference_lines is not None:
                reference_stage.main(
                    conn,
                    name,
                    resolve_input_path(reference_lines),
                    depth_column,
                    code,
                )
            elif s == "outputs":
                outputs.main(conn, name, final, output_path, debug=debug)
        maybe_export_debug_tables(
            conn, tmp_dir_path, name, step, _STEP_TABLES, debug=debug
        )
        logger.info("done: %s", name)
