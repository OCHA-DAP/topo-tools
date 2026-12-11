"""Public API: dissolve a polygon layer into every detected coarser admin level."""

from logging import getLogger
from pathlib import Path

from duckdb import DuckDBPyConnection

from topo_tools.core.admin_columns import check_output_columns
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
from topo_tools.core.package_polygons import _01_inputs as inputs
from topo_tools.core.package_polygons import _02_dissolve as dissolve_stage
from topo_tools.core.package_polygons import _03_outputs as outputs
from topo_tools.core.package_polygons._03_outputs import LevelOutput
from topo_tools.core.schema_map._level_columns import detect_levels_with_root
from topo_tools.core.schema_map._levels import detect_levels
from topo_tools.core.schema_map._target_schema import (
    TargetSchema,
    resolve_explicit_target_schema,
)

logger = getLogger(__name__)

_STEP_ORDER = ["inputs", "dissolve", "outputs"]

_STEP_TABLES = {
    "inputs": ["{n}_01"],
    # "dissolve" is absent: per-level table names are dynamic ("{n}_02_{level}").
    "outputs": [],
}


def _resolve_level_dest(
    output_path: str | Path | None, input_path: Path | str, n: int
) -> Path:
    """Resolve one level's output path: {n}-templated, or the "_admin{n}" default."""
    if output_path is None:
        return default_output_path(input_path, f"_admin{n}")
    text = str(output_path)
    if "{n}" not in text:
        msg = f"output_path given without a literal '{{n}}' placeholder: {output_path}"
        raise ValueError(msg)
    return Path(text.format(n=n))


def _resolve_level_issues(issues_path: str | Path | None, dest: Path, n: int) -> Path:
    """Resolve one level's issues path: {n}-templated, or dest + "_issues"."""
    if issues_path is None:
        return dest.with_stem(dest.stem + "_issues")
    text = str(issues_path)
    if "{n}" not in text:
        msg = f"issues_path given without a literal '{{n}}' placeholder: {issues_path}"
        raise ValueError(msg)
    return Path(text.format(n=n))


def _load_plan(  # noqa: PLR0913, PLR0917
    conn: DuckDBPyConnection,
    name: str,
    input_path: Path | str,
    output_path: str | Path | None,
    issues_path: str | Path | None,
    schema: TargetSchema | None,
    *,
    overwrite: bool,
    min_level: int | None = None,
) -> tuple[TargetSchema | None, list[int], list[LevelOutput]]:
    """Detect levels (explicit schema, or structural auto-detect) and resolve plan."""
    table = f"{name}_01"
    if schema is not None:
        levels = detect_levels(conn, table, schema)
        keys = {n: (schema.code_field.format(n=n),) for n in levels}
    else:
        level_columns = detect_levels_with_root(conn, table)
        levels = sorted(level_columns)
        keys = {n: tuple(level_columns[n].group_by) for n in levels}
    if min_level is not None:
        levels = [n for n in levels if n >= min_level]
        if not levels:
            msg = f"no admin level at or above min_level {min_level}"
            raise ValueError(msg)
        keys = {n: keys[n] for n in levels}
    plan = _plan_levels(
        name, input_path, output_path, issues_path, keys, overwrite=overwrite
    )
    return schema, levels, plan


def _plan_levels(  # noqa: PLR0913
    name: str,
    input_path: Path | str,
    output_path: str | Path | None,
    issues_path: str | Path | None,
    keys: dict[int, tuple[str, ...]],
    *,
    overwrite: bool,
) -> list[LevelOutput]:
    """Resolve every level's output/issues paths, checking overwrite up front."""
    finest = max(keys)
    items = []
    for n in sorted(keys):
        dest = _resolve_level_dest(output_path, input_path, n)
        if n == finest and isinstance(input_path, Path) and dest == input_path:
            items.append(
                LevelOutput(level=n, table=f"{name}_01", dest=None, issues_dest=None)
            )
            continue

        issues_dest = _resolve_level_issues(issues_path, dest, n)
        check_overwrite(dest, overwrite=overwrite)
        check_overwrite(issues_dest, overwrite=overwrite)
        table = f"{name}_01" if n == finest else f"{name}_02_{n}"
        items.append(
            LevelOutput(
                level=n,
                table=table,
                dest=dest,
                issues_dest=issues_dest,
                key_columns=keys[n],
            )
        )
    return items


def package_polygons(  # noqa: PLR0913
    input_path: str | Path,
    output_path: str | Path | None = None,
    issues_path: str | Path | None = None,
    name_field: str | None = None,
    code_field: str | None = None,
    *,
    output_columns: dict[str, str] | None = None,
    aggregations: dict[str, str] | None = None,
    depth_column: str = "level",
    min_level: int | None = None,
    threads: int | None = None,
    tmp_dir: str | Path | None = None,
    overwrite: bool = True,
    debug: bool = False,
    step: str | None = None,
    check_topology: bool = True,
    original_path: str | Path | None = None,
) -> None:
    """Dissolve a polygon layer into every detected coarser admin level.

    With no name_field/code_field, levels and their columns are
    auto-detected structurally from the input's own data. output_columns maps
    {n}-templated or literal column names to their names in every written level.
    Each level-n output gets depth_column as each unit's own depth capped at n.
    """
    if step is not None and step not in _STEP_ORDER:
        msg = f"step must be one of {_STEP_ORDER}, got {step!r}"
        raise ValueError(msg)

    input_path = resolve_input_path(input_path)
    # Output paths follow the caller's original file when input_path is a copy.
    plan_path = resolve_input_path(original_path or input_path)
    schema = resolve_explicit_target_schema(name_field, code_field)
    check_output_columns(output_columns or {})

    name = input_basename(input_path).replace(".", "_") + "_package_polygons"

    with (
        resolve_tmp_dir(tmp_dir, debug=debug) as tmp_dir_path,
        pipeline_connection(
            name, tmp_dir_path, threads=threads, debug=debug, step=step
        ) as conn,
    ):
        logger.info("starting: %s", name)
        plan: list[LevelOutput] | None = None
        for s in _STEP_ORDER:
            if step and step != s:
                continue
            if debug:
                logger.info("=== %s ===", s)
            if s == "inputs":
                inputs.main(conn, name, input_path, check_topology=check_topology)
            elif s == "dissolve":
                schema, levels, plan = _load_plan(
                    conn,
                    name,
                    plan_path,
                    output_path,
                    issues_path,
                    schema,
                    overwrite=overwrite,
                    min_level=min_level,
                )
                columns = conn.execute(f'DESCRIBE "{name}_01"').fetchall()
                if depth_column in {c[0] for c in columns}:
                    logger.warning(
                        "replacing input column %r with each unit's own depth",
                        depth_column,
                    )
                    conn.execute(f"""--sql
                        ALTER TABLE "{name}_01" ALTER "{depth_column}"
                        TYPE INTEGER USING TRY_CAST("{depth_column}" AS INTEGER)
                    """)
                # A coarser unit's own depth is its rows' shallowest.
                depth_agg = {depth_column: "min"} | (aggregations or {})
                dissolve_stage.main(conn, name, levels, schema, aggregations=depth_agg)
            elif s == "outputs":
                if plan is None:
                    _schema, _levels, plan = _load_plan(
                        conn,
                        name,
                        plan_path,
                        output_path,
                        issues_path,
                        schema,
                        overwrite=overwrite,
                        min_level=min_level,
                    )
                outputs.main(
                    conn,
                    name,
                    plan,
                    renames=output_columns,
                    depth_column=depth_column,
                    check_topology=check_topology,
                    debug=debug,
                )
        maybe_export_debug_tables(
            conn, tmp_dir_path, name, step, _STEP_TABLES, debug=debug
        )
        logger.info("done: %s", name)
