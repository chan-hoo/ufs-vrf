#!/usr/bin/env python3
"""
Generate experiment configuration and workflow files for WXVX.

Read and validate the base and platform YAML configuration, resolve
configuration-group references, and write reusable and task-specific
flattened YAML files. Special task configurations include derived
date, lead-time, and variable settings.

Render scheduler job cards for the selected tasks and create links to
the experiment's NCO log, temporary, and COM directories. When ecFlow
is selected as the workflow manager, also generate its suite definition
and supporting scripts and include files.

Expected input structure:

    parm/
    ├── config_base.yaml
    ├── config_mdt.yaml
    ├── config_platform.yaml
    ├── templates/
    │   └── template.jobcard_task
    └── setup.py

    ecf/
    ├── defs/
    ├── include/
    └── template_*.sh

Usage:
    python setup.py
    python setup.py --config config_base.yaml
    python setup.py -c config_base.yaml
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
import shutil
from pathlib import Path
from typing import Any
from copy import deepcopy
from datetime import datetime, timedelta
from jinja2 import Environment, FileSystemLoader, StrictUndefined, meta

import yaml


# ---------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s::L%(lineno)d::%(message)s",
)

logger = logging.getLogger(__name__)

# monet-plots returns zero for unsupported radar metrics.
RADAR_METRICS = frozenset({"R", "NMB", "NME", "RMSE", "MAE", "E1", "D1", "KGE", "CCC"})

# ---------------------------------------------------------------------
# datetime format
# ---------------------------------------------------------------------

def format_datetime(value):
    """Format a date as YYYY-MM-DD HH:MM:SS."""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")

    if isinstance(value, str):
        # Accept both T and space separators.
        return datetime.fromisoformat(value).strftime(
            "%Y-%m-%d %H:%M:%S"
        )

    raise TypeError(
        f"Expected datetime or string, got {type(value).__name__}"
    )


def format_iso_datetime(value: Any) -> str:
    """Format a date keeping the T separator (YYYY-MM-DDTHH:MM:SS)."""
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")

    return str(value)


def mdt_cycle_dates(cycles: dict) -> list[str]:
    """Return cycle dates using the same day-step convention as ecFlow."""
    start = cycles.get("start")
    stop = cycles.get("stop")
    if start is None or stop is None:
        raise ValueError("Both common.cycles.start and common.cycles.stop are required for MDT dates.")

    start_date = datetime.fromisoformat(str(start)).date()
    stop_date = datetime.fromisoformat(str(stop)).date()
    if stop_date < start_date:
        raise ValueError("common.cycles.stop must not precede common.cycles.start.")

    step = cycles.get("step", 0)
    if isinstance(step, bool) or not isinstance(step, int):
        raise TypeError("common.cycles.step must be an integer number of days.")
    if step < 0:
        raise ValueError("common.cycles.step cannot be negative.")
    step = max(step, 1)
    return [
        (start_date + timedelta(days=offset)).isoformat()
        for offset in range(0, (stop_date - start_date).days + 1, step)
    ]


def populate_mdt_date_fields(task_config: dict, cycles: dict) -> None:
    """Populate unset date lists and ranges in selected MDT data entries."""
    data = task_config.get("data")
    if not isinstance(data, dict):
        return

    date_lists = [
        item[field]
        for item in data.values()
        if isinstance(item, dict)
        for field in ("options", "kwargs")
        if isinstance(item.get(field), dict)
        and "dates" in item[field]
        and (item[field]["dates"] is None or item[field]["dates"] == [])
    ]
    date_ranges = [
        item[field]
        for item in data.values()
        if isinstance(item, dict)
        for field in ("options", "kwargs")
        if isinstance(item.get(field), dict)
        and any(key in item[field] and item[field][key] is None for key in ("start_date", "end_date"))
    ]
    if not date_lists and not date_ranges:
        return

    dates = mdt_cycle_dates(cycles)
    for fields in date_lists:
        fields["dates"] = dates.copy()
    for fields in date_ranges:
        if "start_date" in fields and fields["start_date"] is None:
            fields["start_date"] = dates[0]
        if "end_date" in fields and fields["end_date"] is None:
            stop_date = cycles.get("stop")
            fields["end_date"] = datetime.fromisoformat(str(stop_date)).date().isoformat()


def resolve_mdt_prep_pairing(
    task_config: dict,
    group_names: dict,
    mdt_config: dict,
    task_name: str,
) -> str:
    """Resolve the pairing name used by pairing-aware prep fields."""
    explicit = group_names.get("pairing")
    if isinstance(explicit, list) and explicit:
        if len(explicit) == 1 and isinstance(explicit[0], str):
            return explicit[0]
        raise ValueError(
            f"Task '{task_name}': prep fields using pair_name/pair_first/pair_second "
            "require exactly one selected pairing."
        )

    data_names = set(task_config.get("data", {}))
    candidates = {}
    for name, pairing in mdt_config.get("pairing", {}).items():
        if not isinstance(pairing, dict):
            continue
        related = set(pairing.get("sources", []) if isinstance(pairing.get("sources"), list) else [])
        for key in ("source", "target"):
            value = pairing.get(key)
            if isinstance(value, str):
                related.add(value)
        target = pairing.get("target")
        if isinstance(target, str) and target in data_names:
            candidates[name] = 2
        elif related & data_names:
            candidates[name] = 1

    if not candidates:
        raise ValueError(
            f"Task '{task_name}': prep fields using pair_name/pair_first/pair_second "
            "could not infer a pairing from the selected data."
        )
    candidates = [name for name, score in candidates.items() if score == max(candidates.values())]
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise ValueError(
            f"Task '{task_name}': prep fields using pair_name/pair_first/pair_second "
            "could not infer a pairing from the selected data."
        )
    raise ValueError(
        f"Task '{task_name}': prep fields using pair_name/pair_first/pair_second "
        "are ambiguous; select exactly one pairing."
    )


def expand_mdt_file_leads(files: Any, selection: Any, task_name: str, data_name: str) -> Any:
    """Expand lead-time placeholders in MDT file patterns."""
    placeholder = re.compile(r"{{\s*lead_time\s*}}")
    patterns = [files] if isinstance(files, str) else files
    if not isinstance(patterns, list) or not any(
        isinstance(pattern, str) and placeholder.search(pattern)
        for pattern in patterns
    ):
        return files

    leads = selection.get("lead_time") if isinstance(selection, dict) else None
    if (
        not isinstance(leads, list)
        or not leads
        or not all(type(lead) is int and 0 <= lead <= 999 for lead in leads)
        or len(set(leads)) != len(leads)
    ):
        raise ValueError(
            f"Task '{task_name}': data entry {data_name!r} requires a nonempty "
            "sel.lead_time list of unique integer hours from 0 to 999 for file expansion."
        )
    expanded = []
    for pattern in patterns:
        if isinstance(pattern, str) and placeholder.search(pattern):
            expanded.extend(placeholder.sub(f"{lead:03d}", pattern) for lead in leads)
        else:
            expanded.append(pattern)
    return expanded


def expand_mdt_file_dates(files: Any, cycles: dict) -> Any:
    """Expand cycle-date placeholders in MDT file patterns."""
    placeholder = re.compile(r"{{\s*yyyymmdd\s*}}")
    patterns = [files] if isinstance(files, str) else files
    if not isinstance(patterns, list) or not any(
        isinstance(pattern, str) and placeholder.search(pattern)
        for pattern in patterns
    ):
        return files

    dates = [value.replace("-", "") for value in mdt_cycle_dates(cycles)]
    groups: dict[str, list[str]] = {}
    for value in dates:
        groups.setdefault(value[:-1], []).append(value[-1])

    date_patterns = []
    for prefix, digits in groups.items():
        if len(digits) == 1:
            suffix = digits[0]
        elif len(digits) > 2 and int(digits[-1]) - int(digits[0]) + 1 == len(digits):
            suffix = f"[{digits[0]}-{digits[-1]}]"
        else:
            suffix = f"[{''.join(digits)}]"
        date_patterns.append(prefix + suffix)

    expanded = []
    for pattern in patterns:
        if not isinstance(pattern, str) or not placeholder.search(pattern):
            expanded.append(pattern)
            continue
        # Repeated placeholders must refer to the same date, not independent globs.
        replacements = dates if len(placeholder.findall(pattern)) > 1 else date_patterns
        expanded.extend(placeholder.sub(value, pattern) for value in replacements)
    return expanded


def leadtime_to_freq(step: Any) -> Any:
    """Convert lead-time steps to the hour format expected by freq."""
    if isinstance(step, str) and ":" in step:
        return f"{int(step.split(':')[0])}h"

    if isinstance(step, (int, float)):
        return f"{step}h"

    return step


def time_to_hours(value: Any) -> int:
    """Convert 'H:M:S' (or a number) to whole hours."""
    if isinstance(value, str) and ":" in value:
        hours, minutes, seconds = map(int, value.split(":"))
        return (hours * 3600 + minutes * 60 + seconds) // 3600

    return int(value)


def deep_merge(target: dict, source: dict) -> dict:
    """
    Recursively merge source into target without modifying source.

    Values from source take precedence; nested dictionaries are merged
    and assigned values are deep-copied to avoid shared references.
    """
    for key, value in source.items():
        if (
            key in target
            and isinstance(target[key], dict)
            and isinstance(value, dict)
        ):
            deep_merge(target[key], value)
        else:
            target[key] = deepcopy(value)

    return target


def make_env(template_dir: Path, **options: Any) -> Environment:
    """Create a strict Jinja2 environment for a template directory."""
    return Environment(
        loader=FileSystemLoader(str(template_dir)),
        undefined=StrictUndefined,
        **options,
    )


def resolve_config_references(value: Any, context: dict[str, Any]) -> Any:
    """Resolve configuration-group expressions, preserving runtime templates."""
    env = Environment(undefined=StrictUndefined)

    def render_expression(match: re.Match) -> str:
        expression = match.group()
        names = meta.find_undeclared_variables(env.parse(expression))
        if names and names <= context.keys():
            return env.from_string(expression).render(**context)
        return expression

    def resolve(item: Any) -> Any:
        if isinstance(item, dict):
            return {key: resolve(child) for key, child in item.items()}
        if isinstance(item, list):
            return [resolve(child) for child in item]
        if isinstance(item, str):
            return re.sub(r"{{.*?}}", render_expression, item, flags=re.DOTALL)
        return item

    return resolve(value)


def config_reference_names(value: Any) -> set[str]:
    """Find template variables in configuration values, including nested values."""
    if isinstance(value, dict):
        children = value.values()
    elif isinstance(value, list):
        children = value
    elif isinstance(value, str) and "{{" in value:
        return meta.find_undeclared_variables(Environment().parse(value))
    else:
        return set()

    names: set[str] = set()
    for child in children:
        names.update(config_reference_names(child))
    return names


def expand_mdt_variable_lookups(
    task_config: dict, lookups: Any, section: str, task_name: str, group_names: dict[str, str],
    shared_roles: dict,
) -> set[str]:
    """Create entries per lookup and return names already containing the variable."""
    if not isinstance(lookups, dict) or section not in lookups:
        return set()
    entries = lookups[section]
    if not isinstance(entries, dict):
        return set()  # resolve_mdt_variables reports the invalid section.
    selected_entries = task_config.get(section, {})
    if not isinstance(selected_entries, dict):
        raise ValueError(f"Task '{task_name}': {section} must be a mapping.")
    for name in entries:
        if name not in selected_entries:
            raise ValueError(f"Task '{task_name}': {section} entry {name!r}: variable lookup refers to an unselected entry.")

    expanded_entries = {}
    expanded_lookups = {}
    expanded_names = set()
    for name, entry in selected_entries.items():
        if name not in entries:
            expanded_entries[name] = entry
            continue
        configured = entries[name]
        multiple = isinstance(configured, list)
        items = configured if multiple else [configured]
        if not items:
            raise ValueError(f"Task '{task_name}': {section} entry {name!r} requires at least one variable lookup.")
        for lookup in items:
            context = f"Task '{task_name}': {section} entry {name!r}"
            if not isinstance(lookup, dict):
                raise ValueError(f"{context}: variable lookup must be a mapping.")
            input_name = entry.get("input") if isinstance(entry, dict) else None
            defaults = shared_roles.get(input_name, {}) if isinstance(input_name, str) else {}
            lookup = {**defaults, **deepcopy(lookup)}
            overrides = lookup.pop("kwargs", {})
            if not isinstance(overrides, dict):
                raise ValueError(f"{context}: variable lookup kwargs must be a mapping.")
            variable = lookup.get("variable")
            shared_statistics = (
                section == "statistics"
                and group_names.get(name, name) == "stats"
                and isinstance(input_name, str)
                and bool(input_name)
            )
            if multiple or shared_statistics:
                if not isinstance(variable, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", variable):
                    name_type = "plot" if section == "plots" else "statistics"
                    raise ValueError(f"{context}: each variable must be a valid {name_type}-name component.")
                output_name = (
                    f"{input_name}_stats_{variable}"
                    if shared_statistics else f"{name}_{variable}"
                )
                expanded_names.add(output_name)
                group_names[output_name] = f"{group_names.get(name, name)}_{variable}"
            else:
                output_name = name
            if output_name in expanded_entries or (output_name != name and output_name in selected_entries):
                name_type = "plot" if section == "plots" else "statistics"
                raise ValueError(f"{context}: duplicate generated {name_type} name {output_name!r}.")
            item = deepcopy(entry)
            if overrides:
                if not isinstance(item, dict) or not isinstance(item.get("kwargs"), dict):
                    raise ValueError(f"{context}: kwargs must be a mapping.")
                deep_merge(item["kwargs"], overrides)
            expanded_entries[output_name] = item
            expanded_lookups[output_name] = lookup
    if section in task_config:
        task_config[section] = expanded_entries
    lookups[section] = expanded_lookups
    return expanded_names


def normalize_mdt_input_lookups(
    lookups: Any, section: str, assignments: dict[tuple[str, str], str],
    selected_names: set[str], task_name: str,
) -> None:
    """Convert input-nested lookups to the selected output entry names."""
    if not isinstance(lookups, dict) or not isinstance(lookups.get(section), dict):
        return
    entries = lookups[section]
    input_names = {input_name for input_name, _ in assignments}
    nested = any(
        name in input_names
        and (name not in selected_names or (
            isinstance(value, dict)
            and not ({"variable", "observation", "model", "kwargs"} & value.keys())
        ))
        for name, value in entries.items()
    )
    if not nested:
        nested = any(
            name not in selected_names
            and isinstance(value, dict)
            and not ({"variable", "observation", "model", "kwargs"} & value.keys())
            and any(isinstance(child, (dict, list)) for child in value.values())
            for name, value in entries.items()
        )
    if not nested:
        for name in entries:
            if sum(selected == name for _, selected in assignments) > 1:
                raise ValueError(
                    f"Task '{task_name}': {section} entry {name!r} is assigned to multiple inputs; "
                    "use input-nested variable_lookups."
                )
        if section == "plots" and assignments:
            flattened = {}
            for name, lookup in entries.items():
                output_name = next(
                    (output for (_, selected), output in assignments.items() if selected == name), name
                )
                if output_name in flattened:
                    raise ValueError(
                        f"Task '{task_name}': duplicate {section} lookup for {output_name!r}."
                    )
                flattened[output_name] = lookup
            lookups[section] = flattened
        return

    flattened = {}
    for input_name, input_lookups in entries.items():
        if input_name not in input_names:
            raise ValueError(f"Task '{task_name}': {section} lookup input {input_name!r} is not selected.")
        if not isinstance(input_lookups, dict):
            raise ValueError(f"Task '{task_name}': {section} lookups for input {input_name!r} must be a mapping.")
        for name, lookup in input_lookups.items():
            key = (input_name, name)
            if key not in assignments:
                raise ValueError(
                    f"Task '{task_name}': {section} entry {name!r} "
                    f"is not selected for input {input_name!r}."
                )
            flattened[assignments[key]] = lookup
    lookups[section] = flattened


def expand_mdt_statistics_selections(
    assignments: list[tuple[str, str]], lookups: Any, source: dict, task_name: str,
    shared_roles: dict,
) -> list[tuple[str, str]]:
    """Translate per-input variable selections to shared statistics lookups."""
    variables = [name for _, name in assignments if name not in source]
    if not variables:
        return assignments
    if any(name in source for _, name in assignments):
        raise ValueError(f"Task '{task_name}': cannot mix statistics entries and variable selections.")
    for variable in variables:
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", variable):
            raise ValueError(
                f"Task '{task_name}': statistics variable {variable!r} must be a valid name component."
            )
    if not isinstance(lookups, dict) or (
        "statistics" in lookups and not isinstance(lookups["statistics"], dict)
    ):
        raise ValueError(
            f"Task '{task_name}': unknown statistics entries: {variables}; "
            "variable selections require per-input observation and model lookups."
        )
    input_lookups = lookups.get("statistics", {})
    input_names = list(dict.fromkeys(input_name for input_name, _ in assignments))
    if not any(input_name in input_lookups or input_name in shared_roles for input_name in input_names):
        raise ValueError(
            f"Task '{task_name}': unknown statistics entries: {variables}; "
            "variable selections require per-input observation and model lookups."
        )
    for input_name in input_lookups:
        if input_name not in input_names:
            raise ValueError(f"Task '{task_name}': statistics lookup input {input_name!r} is not selected.")
    expanded = {}
    for input_name in input_names:
        section_roles = input_lookups.get(input_name, {})
        roles = {**shared_roles.get(input_name, {}), **section_roles} if isinstance(section_roles, dict) else section_roles
        if (
            not isinstance(roles, dict)
            or not {"observation", "model"} <= roles.keys()
            or set(roles) - {"observation", "model", "kwargs", "variable_kwargs"}
            or not all(isinstance(roles[key], str) and roles[key].strip() for key in ("observation", "model"))
        ):
            raise ValueError(
                f"Task '{task_name}': statistics input {input_name!r} requires "
                "observation and model names in variable_lookups."
            )
        overrides = roles.get("kwargs", {})
        if not isinstance(overrides, dict):
            raise ValueError(f"Task '{task_name}': statistics input {input_name!r} kwargs must be a mapping.")
        variable_overrides = roles.get("variable_kwargs", {})
        if not isinstance(variable_overrides, dict):
            raise ValueError(f"Task '{task_name}': statistics input {input_name!r} variable_kwargs must be a mapping.")
        selected_variables = [variable for selected_input, variable in assignments if selected_input == input_name]
        for variable, kwargs in variable_overrides.items():
            if variable not in selected_variables:
                raise ValueError(
                    f"Task '{task_name}': statistics variable {variable!r} is not selected for input {input_name!r}."
                )
            if not isinstance(kwargs, dict):
                raise ValueError(f"Task '{task_name}': statistics variable {variable!r} kwargs must be a mapping.")
        entries = [
            {
                "variable": variable,
                "observation": roles["observation"],
                "model": roles["model"],
                "kwargs": deep_merge(deepcopy(overrides), variable_overrides.get(variable, {})),
            }
            for variable in selected_variables
        ]
        expanded[input_name] = {"stats": entries[0] if len(entries) == 1 else entries}
    lookups["statistics"] = expanded
    return [(input_name, "stats") for input_name in input_names]


def expand_mdt_plot_selections(
    selections: dict[str, dict[str, list[str]]], lookups: Any, task_name: str,
    scorecards: set[str], shared_roles: dict,
) -> dict[tuple[str, str], dict]:
    """Translate per-input, per-plot variable selections to plot lookups."""
    if not isinstance(lookups, dict):
        raise ValueError(f"Task '{task_name}': variable_lookups must be a mapping.")
    if "plots" in lookups and not isinstance(lookups["plots"], dict):
        raise ValueError(f"Task '{task_name}': plot variable selections require per-input variable_lookups.")
    if "plots" not in lookups:
        if any(
            plot not in scorecards and input_name not in shared_roles
            for input_name, plots in selections.items() for plot in plots
        ):
            raise ValueError(f"Task '{task_name}': plot variable selections require per-input variable_lookups.")
        lookups["plots"] = {}
    input_lookups = lookups["plots"]
    for input_name in input_lookups:
        if input_name not in selections:
            raise ValueError(f"Task '{task_name}': plots lookup input {input_name!r} is not selected.")
    expanded = {}
    scorecard_overrides = {}
    for input_name, plots in selections.items():
        section_roles = input_lookups.get(input_name, {})
        roles = {**shared_roles.get(input_name, {}), **section_roles} if isinstance(section_roles, dict) else section_roles
        if (
            not isinstance(roles, dict)
            or (
                any(plot not in scorecards for plot in plots)
                and not {"observation", "model"} <= roles.keys()
            )
            or set(roles) - {"observation", "model", "kwargs", "variable_kwargs"}
            or any(
                key in roles and (not isinstance(roles[key], str) or not roles[key].strip())
                for key in ("observation", "model")
            )
        ):
            raise ValueError(
                f"Task '{task_name}': plots input {input_name!r} requires "
                "observation and model names in variable_lookups."
            )
        overrides = roles.get("kwargs", {})
        if not isinstance(overrides, dict):
            raise ValueError(f"Task '{task_name}': plots input {input_name!r} kwargs must be a mapping.")
        for plot, kwargs in overrides.items():
            if plot not in plots:
                raise ValueError(f"Task '{task_name}': plot {plot!r} is not selected for input {input_name!r}.")
            if not isinstance(kwargs, dict):
                raise ValueError(f"Task '{task_name}': plot {plot!r} kwargs must be a mapping.")
        variable_overrides = roles.get("variable_kwargs", {})
        if not isinstance(variable_overrides, dict):
            raise ValueError(f"Task '{task_name}': plots input {input_name!r} variable_kwargs must be a mapping.")
        for plot, variables in variable_overrides.items():
            if plot not in plots:
                raise ValueError(f"Task '{task_name}': plot {plot!r} is not selected for input {input_name!r}.")
            if plot in scorecards:
                raise ValueError(f"Task '{task_name}': scorecard {plot!r} does not support variable_kwargs.")
            if not isinstance(variables, dict):
                raise ValueError(f"Task '{task_name}': plot {plot!r} variable_kwargs must be a mapping.")
            for variable, kwargs in variables.items():
                if variable not in plots[plot]:
                    raise ValueError(f"Task '{task_name}': variable {variable!r} is not selected for plot {plot!r}.")
                if not isinstance(kwargs, dict):
                    raise ValueError(f"Task '{task_name}': plot {plot!r} variable {variable!r} kwargs must be a mapping.")
        expanded[input_name] = {}
        for plot, variables in plots.items():
            if plot in scorecards:
                scorecard_overrides[(input_name, plot)] = overrides.get(plot, {})
                continue
            entries = [
                {
                    "variable": variable, "observation": roles["observation"], "model": roles["model"],
                    "kwargs": deep_merge(
                        deepcopy(overrides.get(plot, {})),
                        variable_overrides.get(plot, {}).get(variable, {}),
                    ),
                }
                for variable in variables
            ]
            expanded[input_name][plot] = entries[0] if len(entries) == 1 else entries
    lookups["plots"] = expanded
    return scorecard_overrides


def resolve_mdt_variables(
    task_config: dict, lookups: Any, variable_path: Path, task_name: str,
) -> None:
    """Resolve explicitly configured statistics and plot variable names."""
    if not isinstance(lookups, dict):
        raise ValueError(f"Task '{task_name}': variable_lookups must be a mapping.")
    variables = None
    for section, entries in lookups.items():
        if section not in ("statistics", "plots") or not isinstance(entries, dict):
            raise ValueError(
                f"Task '{task_name}': variable_lookups must map statistics or plots to entries."
            )
        for name, lookup in entries.items():
            context = f"Task '{task_name}': {section} entry {name!r}"
            item = task_config.get(section, {}).get(name)
            if not isinstance(item, dict):
                raise ValueError(f"{context}: variable lookup refers to an unselected entry.")
            if (
                not isinstance(lookup, dict)
                or set(lookup) != {"variable", "observation", "model"}
                or not all(isinstance(value, str) and value.strip() for value in lookup.values())
            ):
                raise ValueError(f"{context}: variable_lookup requires variable, observation, and model names.")

            if section == "plots" and item.get("type") == "statsmap":
                continue

            if variables is None:
                with variable_path.open("r", encoding="utf-8") as stream:
                    variables = yaml.safe_load(stream)
                if not isinstance(variables, dict):
                    raise ValueError(f"{variable_path} must contain a mapping.")

            variable_name = lookup["variable"]
            mapping = variables.get(variable_name)
            if not isinstance(mapping, dict):
                raise ValueError(f"{context}: unknown variable mapping {variable_name!r} in {variable_path}.")
            if "region_mask" in item and item["region_mask"] is None:
                mask = mapping.get("region_mask")
                if (section == "plots" and mask is None) or (
                    mask is not None and (not isinstance(mask, str) or not mask.strip())
                ):
                    raise ValueError(f"{context}: variable {variable_name!r} has an invalid region_mask in {variable_path}.")
                item["region_mask"] = mask
            kwargs = item.get("kwargs")
            if not isinstance(kwargs, dict):
                raise ValueError(f"{context}: variable_lookup requires a kwargs mapping.")
            has_region_mask = "region_mask" in item or "region_mask" in kwargs
            should_resolve_regions = section != "plots" or item.get("type") != "radar" or has_region_mask
            if "regions" in item and item["regions"] is None and should_resolve_regions:
                regions = kwargs.get("regions")
                if regions is None:
                    regions = mapping.get("regions")
                    regions_source = f"variable {variable_name!r} in {variable_path}"
                else:
                    regions_source = "kwargs.regions"
                if regions != "all" and not (
                    isinstance(regions, list) and regions
                    and all(isinstance(region, str) and region.strip() for region in regions)
                ):
                    raise ValueError(
                        f"{context}: invalid or missing regions from {regions_source}; "
                        "expected 'all' or a non-empty list of region names."
                    )
                item["regions"] = deepcopy(regions)
                if section == "plots":
                    kwargs.pop("regions", None)
            metrics_target = item if section == "statistics" else kwargs
            if (
                (section == "statistics" or item.get("type") == "radar")
                and "metrics" in metrics_target and metrics_target["metrics"] is None
            ):
                metrics = mapping.get("metrics")
                if not isinstance(metrics, list) or not metrics or not all(
                    isinstance(metric, str) and metric.strip() for metric in metrics
                ):
                    raise ValueError(
                        f"{context}: variable {variable_name!r} has no valid metrics list in {variable_path}."
                    )
                if section == "plots":
                    unsupported = [metric for metric in metrics if metric.upper() not in RADAR_METRICS]
                    metrics = [metric for metric in metrics if metric.upper() in RADAR_METRICS]
                    if unsupported:
                        logger.warning("%s: skipping unsupported radar metrics %s.", context, unsupported)
                    if not metrics:
                        raise ValueError(f"{context}: variable {variable_name!r} has no supported radar metrics.")
                metrics_target["metrics"] = deepcopy(metrics)
            values = []
            for role in ("observation", "model"):
                source = lookup[role]
                value = mapping.get(source)
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(
                        f"{context}: variable {variable_name!r} has no valid "
                        f"{role} mapping for {source!r} in {variable_path}."
                    )
                values.append(value)

            pairs = (("obs_var", "mod_var"),) if section == "statistics" else (
                ("var1", "var2"), ("col1", "col2"),
                ("obs_var", "mod_var"),
                ("obs_col", "mod_col"), ("obs_col", "mod_cols"),
                ("x", "y"),
            )
            selected = [pair for pair in pairs if all(field in kwargs for field in pair)]
            columns = kwargs.get("columns")
            has_columns = section == "plots" and isinstance(columns, dict)
            if not selected and not has_columns:
                raise ValueError(f"{context}: variable_lookup requires complete variable field pairs in kwargs.")
            if any(not all(field in kwargs for field in pair) for pair in selected):
                raise ValueError(f"{context}: variable_lookup requires complete variable field pairs in kwargs.")
            for first, second in selected:
                if second == "mod_cols":
                    kwargs[first] = values[0]
                    kwargs[second] = [values[1]]
                elif section == "plots" and (first, second) in (
                    ("var1", "var2"), ("col1", "col2"), ("obs_var", "mod_var"),
                ):
                    if kwargs[first] is None:
                        kwargs[first] = values[0]
                    if kwargs[second] is None:
                        kwargs[second] = values[1]
                else:
                    kwargs[first], kwargs[second] = values
            if has_columns:
                if len(columns) != 2:
                    raise ValueError(
                        f"{context}: variable_lookup requires a columns mapping with "
                        "exactly one observation and one model entry."
                    )
                column_entries = list(columns.values())
                kwargs["columns"] = {
                    values[0]: column_entries[0],
                    values[1]: column_entries[1],
                }

    for item in task_config.get("plots", {}).values():
        if not isinstance(item, dict) or item.get("type") != "radar":
            continue
        kwargs = item.get("kwargs")
        has_region_mask = "region_mask" in item or (
            isinstance(kwargs, dict) and "region_mask" in kwargs
        )
        if has_region_mask:
            continue
        regions = item.get("regions")
        if regions is None:
            item.pop("regions", None)
        if isinstance(kwargs, dict):
            kwargs_regions = kwargs.get("regions")
            if kwargs_regions is None:
                kwargs.pop("regions", None)
        else:
            kwargs_regions = None
        if regions is None and kwargs_regions is None and isinstance(kwargs, dict):
            savename = kwargs.get("savename")
            if isinstance(savename, str):
                kwargs["savename"] = savename.replace("_{region}", "").replace("{region}", "")

    for section, fields in (
        ("statistics", ("obs_var", "mod_var")),
        ("plots", ("var1", "var2", "col1", "col2")),
    ):
        for name, item in task_config.get(section, {}).items():
            if not isinstance(item, dict) or not isinstance(item.get("kwargs"), dict):
                continue
            missing = [field for field in fields if field in item["kwargs"] and item["kwargs"][field] is None]
            if missing:
                raise ValueError(
                    f"Task '{task_name}': {section} entry {name!r} has unresolved "
                    f"variable fields {missing}; specify variable_lookups in config_base.yaml."
                )
            if section == "statistics" and "metrics" in item and item["metrics"] is None:
                raise ValueError(
                    f"Task '{task_name}': statistics entry {name!r} has unresolved metrics; "
                    "specify variable_lookups in config_base.yaml."
                )
            if "regions" in item and item["regions"] is None:
                raise ValueError(
                    f"Task '{task_name}': {section} entry {name!r} has unresolved regions; "
                    "specify variable_lookups in config_base.yaml."
                )


def configure_mdt_statistics_regions(task_config: dict, task_name: str) -> None:
    """Apply statistics masks to upstream pairings and name regional outputs."""
    pairings = task_config.get("pairing", {})
    combinations = task_config.get("combine", {})
    reductions = task_config.get("reductions", {})

    def apply_mask(name: str, mask: str, visited: set[str]) -> None:
        if name in visited:
            raise ValueError(f"Task '{task_name}': cyclic statistics input {name!r}.")
        visited = visited | {name}
        if name in pairings:
            pairing = pairings[name]
            existing = pairing.get("mask")
            if existing is not None and existing != mask:
                raise ValueError(
                    f"Task '{task_name}': pairing {name!r} has conflicting region masks "
                    f"{existing!r} and {mask!r}."
                )
            pairing["mask"] = mask
        elif name in combinations:
            sources = combinations[name].get("sources")
            if not isinstance(sources, list) or not sources or not all(isinstance(source, str) for source in sources):
                raise ValueError(f"Task '{task_name}': combine entry {name!r} requires source inputs.")
            for source in sources:
                apply_mask(source, mask, visited)
        elif name in reductions:
            raise ValueError(
                f"Task '{task_name}': regional statistics cannot use reduction {name!r}; "
                "reductions may discard region labels."
            )
        else:
            raise ValueError(f"Task '{task_name}': regional statistics input {name!r} has no upstream pairing.")

    for name, item in task_config.get("statistics", {}).items():
        kwargs = item.get("kwargs", {})
        mask = kwargs.get("region_mask", item.get("region_mask"))
        if mask is None:
            if kwargs.get("regions", item.get("regions")) == "all":
                raise ValueError(f"Task '{task_name}': statistics entry {name!r} requires a region_mask for regions: all.")
            continue
        if not isinstance(mask, str) or not mask.strip():
            raise ValueError(f"Task '{task_name}': statistics entry {name!r} has an invalid region_mask.")
        source = item.get("input")
        if not isinstance(source, str) or not source:
            raise ValueError(f"Task '{task_name}': statistics entry {name!r} requires an input.")
        apply_mask(source, mask, set())
        savename = kwargs.get("savename")
        if not isinstance(savename, str) or not savename:
            raise ValueError(f"Task '{task_name}': regional statistics entry {name!r} requires a savename.")
        if "{region}" not in savename:
            path = Path(savename)
            kwargs["savename"] = str(path.with_name(f"{path.stem}_{{region}}{path.suffix}"))


REQUIRED_NCO_VARS = (
    "envir", "KEEPDATA", "model_ver", "NET", "RUN", "OPS_PATH",
)

# ---------------------------------------------------------------------
# Configuration generator
# ---------------------------------------------------------------------

class ConfigGenerator:
    """Generate flattened YAML configuration files for WXVX tasks."""

    # -----------------------------------------------------------------
    # Initialize
    # -----------------------------------------------------------------

    def __init__(self, config_file):
        """
        Initialize the configuration generator.
    
        Parameters
        ----------
        config_file : str or pathlib.Path
            Path to config_base.yaml. Relative paths are resolved
            relative to the directory containing this script.
        """
        self.script_dir = Path(__file__).resolve().parent
    
        config_file = Path(config_file).expanduser()
    
        if not config_file.is_absolute():
            config_file = self.script_dir / config_file
    
        self.config_file = config_file.resolve()
    
        # The ufs-vrf repository root is the parent of parm/.
        self.repo_dir = self.script_dir.parent
    
        # Experiment cases directory under the parm directory.
        self.exp_cases_dir = self.script_dir / "exp_cases"
    
        self.config: dict[str, Any] = {}
        self.platform_config: dict[str, Any] = {}
        self.platform_params: dict[str, Any] = {}

    # -----------------------------------------------------------------
    # Read the base configuration
    # -----------------------------------------------------------------

    def load_config(self) -> dict[str, Any]:
        """Load and validate config_base.yaml."""
        if not self.config_file.is_file():
            raise FileNotFoundError(
                f"Configuration file not found: {self.config_file}"
            )

        logger.info("Reading configuration: %s", self.config_file)

        with self.config_file.open("r", encoding="utf-8") as stream:
            config = yaml.safe_load(stream)

        if not isinstance(config, dict):
            raise ValueError(
                "config_base.yaml must contain a YAML mapping at "
                "the top level."
            )

        if "tasks" not in config:
            raise ValueError(
                "Missing required 'tasks' group in config_base.yaml."
            )

        if not isinstance(config["tasks"], dict):
            raise ValueError(
                "The 'tasks' group must be a mapping of task names "
                "to lists of parameter group names."
            )

        common = config.get("common", {})
        if isinstance(common, dict) and "leadtimes" in common:
            raise ValueError(
                "'common.leadtimes' is not supported; set leadtimes "
                "in the verification task groups instead."
            )

        self.config = config

        task_list = self.config.get("task_list", [])
        
        logger.info(
            "Found %d selected task(s) out of %d defined task(s).",
            len(task_list),
            len(self.config["tasks"]),
        )

        return self.config

    # -----------------------------------------------------------------
    # Validate selected tasks
    # -----------------------------------------------------------------

    def validate_task_list(self) -> list[str]:
        """Validate and return the tasks selected for this experiment."""

        task_list = self.config.get("task_list")

        if not isinstance(task_list, list) or not task_list:
            raise ValueError(
                "'task_list' must be a non-empty list of task names."
            )

        tasks = self.config["tasks"]

        for task_name in task_list:
            if not isinstance(task_name, str) or not task_name.strip():
                raise ValueError(
                    f"Invalid task name in 'task_list': {task_name!r}"
                )

            if task_name not in tasks:
                raise ValueError(
                    f"Task '{task_name}' is listed in 'task_list' "
                    "but is not defined in 'tasks'."
                )

        if len(task_list) != len(set(task_list)):
            raise ValueError(
                "'task_list' contains duplicate task names."
            )

        return task_list

    # -----------------------------------------------------------------
    # Read plotform-specific configuration
    # -----------------------------------------------------------------

    def load_config_platform(self):
        """Load platform-specific parameters from config_platform.yaml."""
    
        platform_config_path = self.script_dir / "config_platform.yaml"
    
        if not platform_config_path.is_file():
            raise FileNotFoundError(
                f"Platform configuration not found: {platform_config_path}"
            )
    
        with platform_config_path.open("r", encoding="utf-8") as f:
            self.platform_config = yaml.safe_load(f) or {}
    
        platform = self.config.get("app", {}).get("platform")
    
        if not isinstance(platform, str) or not platform.strip():
            raise ValueError(
                "Missing or invalid 'platform' in the 'app' group "
                "of config_base.yaml."
            )
    
        platform = platform.strip().lower()
        platforms = self.platform_config.get("platforms", {})
    
        if platform not in platforms:
            supported = ", ".join(sorted(platforms))
            raise ValueError(
                f"Unsupported platform '{platform}'. "
                f"Supported platforms: {supported}"
            )
    
        self.platform_params = platforms[platform]

        return self.platform_params

    # -----------------------------------------------------------------
    # Determine the output directory
    # -----------------------------------------------------------------

    def get_output_dir(self) -> Path:
        """
        Determine the output directory using app.exp_case_name.

        Expected path:
            ufs-vrf/parm/exp_cases/<exp_case_name>/configs/
        """
        if "app" not in self.config:
            raise ValueError(
                "Missing required 'app' parameter group."
            )

        app_config = self.config["app"]

        if not isinstance(app_config, dict):
            raise ValueError(
                "The 'app' group must be a mapping."
            )

        exp_case_name = app_config.get("exp_case_name")

        if not isinstance(exp_case_name, str) or not exp_case_name.strip():
            raise ValueError(
                "'exp_case_name' must be a non-empty string "
                "in the 'app' group."
            )

        exp_case_name = exp_case_name.strip()

        # Prevent absolute paths and directory traversal.
        case_name_path = Path(exp_case_name)

        if (
            case_name_path.is_absolute()
            or len(case_name_path.parts) != 1
            or exp_case_name in {".", ".."}
        ):
            raise ValueError(
                f"Invalid exp_case_name: {exp_case_name!r}"
            )

        output_dir = (
            self.exp_cases_dir
            / exp_case_name
            / "configs"
        )

        output_dir.mkdir(parents=True, exist_ok=True)

        logger.info("Output directory: %s", output_dir)

        return output_dir

    # -----------------------------------------------------------------
    # Build a flattened configuration for one task
    # -----------------------------------------------------------------

    def build_task_config(
        self,
        task_name: str,
        group_names: list[str],
        hpc_params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Build a flattened configuration for a task.
    
        Special handling:
          - common: add metadata.
          - prewxvx: generate frequency, lead time, dates, and variables.
          - postwxvx_grid / postwxvx_obs: transform common and var_common.
          - postwxvx_prcp: transform common and var_prcp.
        """
        if not isinstance(group_names, list):
            raise ValueError(
                f"Task '{task_name}' must specify a list of "
                "parameter group names."
            )

        task_config: dict[str, Any] = {}

        def merge_groups(
            names: list[str],
            target: dict[str, Any],
            visited: set[str] | None = None,
        ) -> None:
            """Recursively expand and merge configuration groups."""
    
            if visited is None:
                visited = set()
    
            for group_name in names:
                if not isinstance(group_name, str):
                    raise ValueError(
                        f"Task '{task_name}' contains an invalid "
                        f"group name: {group_name!r}"
                    )
    
                if group_name == "tasks":
                    raise ValueError(
                        f"Task '{task_name}' must not include "
                        "'tasks' as a parameter group."
                    )
    
                if group_name not in self.config:
                    raise ValueError(
                        f"Task '{task_name}' references the undefined "
                        f"parameter group '{group_name}'."
                    )
    
                group_config = self.config[group_name]
    
                if isinstance(group_config, list):
                    if group_name in visited:
                        raise ValueError(
                            "Circular configuration reference detected "
                            f"for group '{group_name}' in task "
                            f"'{task_name}'."
                        )
    
                    merge_groups(
                        group_config,
                        target,
                        visited | {group_name},
                    )
    
                elif isinstance(group_config, dict):
                    deep_merge(target, group_config)
    
                else:
                    raise ValueError(
                        f"Configuration group '{group_name}' must be "
                        "a dictionary or a list of group names."
                    )
    
        # -------------------------------------------------------------
        # Exclude source groups for tasks that require transformed parameters.
        # -------------------------------------------------------------
        variable_groups = {
            "prewxvx": "var_common",
            "postwxvx_grid": "var_common",
            "postwxvx_obs": "var_common",
            "postwxvx_prcp": "var_prcp",
        }
        special_tasks = set(variable_groups)
    
        if task_name in special_tasks:
            source_groups = {"common", variable_groups[task_name]}
            group_names = [
                group for group in group_names
                if group not in source_groups
            ]

        # Merge the remaining task configuration groups.
        merge_groups(group_names, task_config)
        resolution_context = {
            **self.config,
            "truth_data": self.platform_config.get("truth_data", {}),
        }
        task_config = resolve_config_references(
            task_config,
            resolution_context,
        )

        # -------------------------------------------------------------
        # Add task metadata to config_common.yaml.
        # -------------------------------------------------------------
        if task_name == "common":
            run_cmd = self.platform_params.get("run_cmd")
            if not isinstance(run_cmd, str) or not run_cmd.strip() or "\n" in run_cmd:
                raise ValueError("Platform 'run_cmd' must be a non-empty single-line string.")
            task_config["run_cmd"] = run_cmd

            # Add selected task metadata.
            task_list = self.validate_task_list()
            task_config["task_mdt_prep"] = "mdt_prep" in task_list
            for name in task_list:
                definition = self.config["tasks"][name]
                task_config[f"external_data_{name}"] = definition.get(
                    "external_data", False
                )
                if name == "mdt_analysis":
                    hpc = definition.get("hpc", {})
                    if not isinstance(hpc, dict):
                        raise ValueError("Task 'mdt_analysis': 'hpc' must be a dictionary.")
                    nprocs = int(hpc.get("nprocs", 1))
                    if nprocs < 1:
                        raise ValueError("Task 'mdt_analysis': 'nprocs' must be positive.")
                    task_config["nprocs_mdt_analysis"] = nprocs
    
        # -------------------------------------------------------------
        # Generate transformed parameters for special tasks.
        # -------------------------------------------------------------
        if task_name in special_tasks:
            common = self.config.get("common", {})
    
            cycles = common.get("cycles", {})
            leadtimes: dict[str, Any] = {}
            variables = self.config.get(
                variable_groups[task_name], {}
            ).get("variables", {})

            leadtime_groups = {
                "prewxvx": ("vx_grid2grid", "prewxvx"),
                "postwxvx_grid": ("vx_grid2grid",),
                "postwxvx_obs": ("vx_grid2obs",),
                "postwxvx_prcp": ("vx_grid2prcp",),
            }
            for group_name in leadtime_groups[task_name]:
                if group_name not in self.config:
                    continue

                group_config: dict[str, Any] = {}
                merge_groups([group_name], group_config)
                if "leadtimes" not in group_config:
                    continue

                group_leadtimes = group_config["leadtimes"]
                if not isinstance(group_leadtimes, dict):
                    raise ValueError(
                        f"'{group_name}.leadtimes' must be a mapping."
                    )

                deep_merge(leadtimes, group_leadtimes)

            leadtime_step = leadtimes.get("step")
            start = cycles.get("start")
            stop = cycles.get("stop")

            if leadtime_step is not None:
                task_config["freq"] = leadtime_to_freq(leadtime_step)

            # prewxvx
            if task_name == "prewxvx":
                # This setting only feeds derived parameters below.
                task_config.pop("leadtimes", None)
    
                # Maximum forecast lead time: '24' -> 24.
                leadtime_stop = leadtimes.get("stop")
    
                if leadtime_stop is not None:
                    task_config["lead_time"] = int(leadtime_stop)
    
                # Dates use a space separator.
                if start is not None:
                    task_config["start_date"] = format_datetime(start)
    
                if stop is not None:
                    task_config["end_date"] = format_datetime(stop)
    
                # Preserve the order of variables in var_common.
                vars_of_interest = list(variables)
                if "vx_grid2prcp" in self.validate_task_list():
                    vars_of_interest.extend(
                        self.config.get("var_prcp", {})
                        .get("variables", {})
                    )
                task_config["vars_of_interest"] = vars_of_interest
    
            # postwxvx_grid, postwxvx_obs, and postwxvx_prcp
            elif task_name in {
                "postwxvx_grid",
                "postwxvx_obs",
                "postwxvx_prcp",
            }:
    
                # Dates retain the T separator.
                if start is not None:
                    task_config["start_date"] = format_iso_datetime(start)
    
                if stop is not None:
                    task_config["end_date"] = format_iso_datetime(stop)
    
                # Convert lead times to integer hours.
                task_config["leadtimes"] = {
                    "start": time_to_hours(leadtimes["start"]),
                    "end": time_to_hours(leadtimes["stop"]),
                    "step": time_to_hours(leadtimes["step"]),
                }
    
                # Build variable prefixes from variable definitions.
                prefixes = []
    
                for variable in variables.values():
                    name = variable["name"]
                    level_type = variable["level_type"]
                    levels = variable.get("levels", [])
    
                    if level_type == "surface":
                        prefixes.append(f"{name}_{level_type}")
                    else:
                        for level in levels:
                            prefixes.append(
                                f"{name}_{level_type}_{int(level):04d}"
                            )
    
                task_config["variable_prefixes"] = sorted(prefixes)
    
        logger.info(
            "Task '%s': generated %d top-level parameters.",
            task_name,
            len(task_config),
        )
    
        return task_config

    # -----------------------------------------------------------------
    # Write a task configuration
    # -----------------------------------------------------------------

    @staticmethod
    def write_task_config(
        task_name: str,
        task_config: dict[str, Any],
        output_dir: Path,
    ) -> Path:
        """Write one flattened task configuration to a YAML file."""
        output_file = output_dir / f"config_{task_name}.yaml"

        with output_file.open("w", encoding="utf-8") as stream:
            yaml.safe_dump(
                task_config,
                stream,
                default_flow_style=False,
                sort_keys=False,
                allow_unicode=True,
                width=float("inf"),
            )

        logger.info("Generated: %s", output_file)

        return output_file

    # -----------------------------------------------------------------
    # Generate job cards / ecf scripts
    # -----------------------------------------------------------------

    def get_job_card_output_dir(self) -> tuple[Path, str]:
        """Return the job-card output directory and file suffix."""
    
        app_config = self.config.get("app", {})
        workflow_manager = app_config.get("workflow_manager")
    
        exp_case_name = app_config.get("exp_case_name")
        if not isinstance(exp_case_name, str) or not exp_case_name.strip():
            raise ValueError("'exp_case_name' must be a non-empty string.")
    
        exp_case_name = exp_case_name.strip()
        case_path = Path(exp_case_name)
    
        if (
            case_path.is_absolute()
            or len(case_path.parts) != 1
            or exp_case_name in {".", ".."}
        ):
            raise ValueError(f"Invalid exp_case_name: {exp_case_name!r}")
    
        exp_case_path = self.exp_cases_dir / exp_case_name
    
        if workflow_manager == "ecflow":
            ecf_suite_family_name = "ecf_scripts"
            job_card_dir = (
                exp_case_path / "ecf" / ecf_suite_family_name
            )
            job_card_suffix = ".ecf"
        else:
            job_card_dir = exp_case_path / "job_cards"
            job_card_suffix = ""
    
        job_card_dir.mkdir(parents=True, exist_ok=True)
    
        logger.info("Job-card output directory: %s", job_card_dir)
    
        return job_card_dir, job_card_suffix, exp_case_path
    
    
    def generate_job_cards(self) -> list[Path]:
        """Generate job cards for all tasks in config_base.yaml."""
    
        # Determine the destination directory and suffix.
        job_card_dir, job_card_suffix, exp_case_path = (
            self.get_job_card_output_dir()
        )
    
        # Load the job-card template.
        template_dir = self.script_dir / "templates"
    
        env = make_env(template_dir, keep_trailing_newline=True)
    
        template = env.get_template("template.jobcard_task")
    
        # Platform configuration was loaded by load_config_platform().
        platform_config = self.platform_config

        # Get app configuration from config_base.yaml
        app_config = self.config.get("app", {})
        platform_name = app_config.get("platform")
        workflow_manager = app_config.get("workflow_manager")

        # Get NCO variables from config_base.yaml.
        nco_vars = self.config.get("nco_vars", {})
        missing = [k for k in REQUIRED_NCO_VARS if not nco_vars.get(k)]
        if missing:
            raise ValueError(
                "Missing required nco_vars: " + ", ".join(missing)
            )
        envir = nco_vars["envir"]
        keepdata = nco_vars["KEEPDATA"]
        model_ver = nco_vars["model_ver"]
        net = nco_vars["NET"]
        run = nco_vars["RUN"]
        ops_path = Path(nco_vars["OPS_PATH"])

        platforms = platform_config.get("platforms", {}) 
        if platform_name not in platforms:
            raise ValueError(
                f"Unknown platform: {platform_name!r}"
            ) 
        platform = platforms[platform_name]
        sched = platform.get("sched")
    
        # Determine the cycle date.
        cycles = self.config.get("common", {}).get("cycles", {})
        start_date = cycles.get("start")
    
        if start_date is None:
            raise ValueError("Missing common.cycles.start.")
    
        if isinstance(start_date, datetime):
            cycle_date = start_date
        else:
            cycle_date = datetime.fromisoformat(str(start_date))
    
        pdy_cdate = cycle_date.strftime("%Y%m%d")
        cyc_cdate = cycle_date.strftime("%H")

        # Create symlinks to NCO directories
        log_dir = ops_path / envir / "com" / "output" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir = ops_path / envir / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        com_dir = ops_path / envir / "com" / net / model_ver
        com_dir.mkdir(parents=True, exist_ok=True)

        exp_case_path.mkdir(parents=True, exist_ok=True)
        self.create_symlinks_dirs(
            exp_case_path,
            log_dir=log_dir,
            tmp_dir=tmp_dir,
            com_dir=com_dir,
        )

        # Generate job cards only for selected tasks.
        generated_files = []
        tasks = self.config["tasks"]
        task_list = self.validate_task_list()

        for task_name in task_list:
            task_definition = tasks[task_name]
   
            if not isinstance(task_definition, dict):
                raise ValueError(
                    f"Task '{task_name}' must be a mapping."
                )
    
            hpc = task_definition.get("hpc", {})
 
            nprocs = int(hpc.get("nprocs", 1))
            max_cores = int(platform["max_cores_per_node"])
            if nprocs < 1 or max_cores < 1:
                raise ValueError(
                    f"Invalid process configuration for '{task_name}'."
                )
    
            nnodes = (nprocs + max_cores - 1) // max_cores
            nprocs_per_node = (nprocs + nnodes -1) // nnodes

            external_data = bool(task_definition.get("external_data"))

            if workflow_manager == "ecflow":
                output_fn = (
                    f"{run}_{task_name}_%ECF_DATE%%CYC%_%ECF_TRYNO%.log"
                )
            else:
                if sched == "slurm":
                    output_fn = f"{run}_{task_name}.%j.log"
                else:
                    output_fn = f"{run}_{task_name}.log"

            output_name = str(log_dir / output_fn)

            context = {
                "account": app_config.get("account"),
                "cluster": platform.get("cluster"),
                "cluster_data": platform.get("cluster_data"),
                "constraint_data": platform.get("constraint_data"),
                "cyc_cdate": cyc_cdate,
                "envir": envir,
                "exp_case_path": str(exp_case_path),
                "external_data": external_data,
                "forecast_type": app_config.get("forecast_type"),
                "HOMEufsvrf": str(self.repo_dir),
                "KEEPDATA": keepdata,
                "memory_flag": bool(hpc.get("memory_per_node")),
                "memory_per_node": hpc.get("memory_per_node"),
                "model_ver": model_ver,
                "native": platform.get("native"),
                "native_data": platform.get("native_data"),
                "NET": net,
                "nnodes": nnodes,
                "nprocs_per_node": nprocs_per_node,
                "OPS_PATH": ops_path,
                "output_name": output_name,
                "partition_queue": platform.get("partition_queue"),
                "partition_queue_data": platform.get("partition_queue_data"),
                "pdy_cdate": pdy_cdate,
                "platform": platform_name,
                "qos": platform.get("qos"),
                "qos_data": platform.get("qos_data"),
                "RUN": run,
                "sched": platform.get("sched"),
                "task_name": task_name,
                "task_name_upper": task_name.upper(),
                "walltime": hpc.get("walltime", "00:30:00"),
                "workflow_manager": app_config.get("workflow_manager"),
            }

            context.update({
                name: nco_vars.get(name)
                for name in (
                    "COMINhrrrcast", "COMINeagle", "COMINgcafs",
                    "COMINgefs", "COMINgfs", "COMINglobal_workflow",
                )
            })

            forecast_type = app_config.get("forecast_type")
            if forecast_type in ("gcafs", "gcafs_gefs", "gefs"):
                comin_names = ["COMINgcafs"] if forecast_type != "gefs" else []
                if forecast_type in ("gcafs_gefs", "gefs"):
                    comin_names.append("COMINgefs")
                for name in comin_names:
                    value = context[name]
                    if value is not None and (not isinstance(value, str) or not value.strip()):
                        raise ValueError(f"nco_vars.{name} must be a non-empty path or null.")

            # Render the template.
            rendered = template.render(**context)
    
            # Use the directory and suffix returned by the helper.
            output_file = (
                job_card_dir
                / f"jufsvrf_{task_name}{job_card_suffix}"
            )
    
            with output_file.open("w", encoding="utf-8") as stream:
                stream.write(rendered)
    
            # Set executable permissions.
            output_file.chmod(0o755)
            logger.info("Generated job card: %s", output_file)
            generated_files.append(output_file)
    
        return generated_files

    # -----------------------------------------------------------------
    # Generate ecFlow files
    # -----------------------------------------------------------------

    def generate_ecflow_files(self) -> list[Path]:
        """Generate the ecFlow definition and supporting scripts."""
    
        app_config = self.config.get("app", {})
    
        # Generate ecFlow files only when ecFlow is selected.
        if app_config.get("workflow_manager") != "ecflow":
            logger.info("Skipping ecFlow file generation.")
            return []
    
        exp_case_name = app_config.get("exp_case_name")
        if not exp_case_name:
            raise ValueError(
                "The 'app.exp_case_name' parameter must be set "
                "to generate ecFlow files."
            )
    
        # Resolve template and output directories.
        ecf_template_dir = self.repo_dir / "ecf"
        defs_template_dir = ecf_template_dir / "defs"
    
        exp_case_path = self.exp_cases_dir / exp_case_name
        exp_ecf_path = exp_case_path / "ecf"
    
        exp_ecf_path.mkdir(parents=True, exist_ok=True)
    
        # Locate the definition template.
        if not defs_template_dir.is_dir():
            raise FileNotFoundError(
                f"ecFlow definition template directory not found: "
                f"{defs_template_dir}"
            )
    
        definition_templates = sorted(
            path
            for path in defs_template_dir.iterdir()
            if path.is_file()
        )
    
        if len(definition_templates) != 1:
            raise ValueError(
                f"Expected exactly one definition template in "
                f"{defs_template_dir}, but found "
                f"{len(definition_templates)}."
            )
    
        definition_template_name = definition_templates[0].name
    
        # Use a separate Jinja2 environment for the definition template.
        defs_env = make_env(
            defs_template_dir, trim_blocks=True, lstrip_blocks=True
        )

        # Read cycle configuration.
        cycles = self.config.get("common", {}).get("cycles", {})
    
        start_value = cycles.get("start")
        stop_value = cycles.get("stop")
        step_days = cycles.get("step", 0)
    
        if start_value is None or stop_value is None:
            raise ValueError(
                "The 'common.cycles.start' and 'common.cycles.stop' "
                "parameters must be set to generate the ecFlow definition."
            )
    
        def parse_cycle_datetime(value: str | datetime) -> datetime:
            """Convert a cycle value to datetime."""
            if isinstance(value, datetime):
                return value
    
            if not isinstance(value, str):
                raise TypeError(
                    "Cycle start/stop values must be strings or datetime "
                    f"objects; got {type(value).__name__}."
                )
    
            return datetime.fromisoformat(value)
    
        start_datetime = parse_cycle_datetime(start_value)
        stop_datetime = parse_cycle_datetime(stop_value)
    
        if stop_datetime < start_datetime:
            raise ValueError(
                "'common.cycles.stop' must be greater than or equal to "
                "'common.cycles.start'."
            )
    
        if isinstance(step_days, bool) or not isinstance(step_days, int):
            raise TypeError(
                "'common.cycles.step' must be an integer number of days."
            )
    
        if step_days < 0:
            raise ValueError(
                "'common.cycles.step' cannot be negative."
            )
    
        # Format cycle values for the ecFlow definition template.
        yyyymmdd_first = start_datetime.strftime("%Y%m%d")
        yyyymmdd_last = stop_datetime.strftime("%Y%m%d")
        hh_first = start_datetime.strftime("%H")
        
        # Set the date cycle frequency.
        date_cycle_freq_day = step_days if step_days > 0 else 1

        # Read platform scheduler configuration.
        sched = self.platform_params.get("sched")
    
        if not sched:
            raise ValueError(
                "The platform configuration must define 'sched' "
                "to generate the ecFlow definition."
            )

        configured_tasks = self.config.get("tasks", {})
        task_list = self.validate_task_list()
    
        if not configured_tasks:
            raise ValueError(
                "The 'tasks' group in config_base.yaml is empty or missing."
            )
    
        # Ensure all selected tasks are defined in the configuration.
        unknown_tasks = set(task_list) - set(configured_tasks)
    
        if unknown_tasks:
            raise ValueError(
                f"Unknown task(s) in task_list: {sorted(unknown_tasks)}"
            )
    
        # Build the Jinja2 rendering context.
        context = {
            "exp_case_name": exp_case_name,
            "exp_case_path": str(exp_case_path),
            "exp_ecf_path": str(exp_ecf_path),
            "yyyymmdd_first": yyyymmdd_first,
            "yyyymmdd_last": yyyymmdd_last,
            "date_cycle_freq_day": date_cycle_freq_day,
            "hh_first": hh_first,
            "sched": sched,
            "task_list": task_list,
        }
    
        # Render the ecFlow definition file.
        definition_template = defs_env.get_template(
            definition_template_name
        )
    
        definition_content = definition_template.render(**context)
    
        definition_path = exp_ecf_path / f"{exp_case_name}.def"
        definition_path.write_text(
            definition_content.rstrip() + "\n",
            encoding="utf-8",
        )
    
        generated_files = [definition_path]

        # Render supporting shell scripts.
        scripts_env = make_env(
            ecf_template_dir, trim_blocks=True, lstrip_blocks=True
        )
    
        script_templates = {
            "template.begin_suite.sh": exp_ecf_path / "begin_suite.sh",
            "template.control_suite.sh": exp_ecf_path / "control_suite.sh",
            "template.start_server.sh": exp_ecf_path / "start_server.sh",
        }
    
        for template_name, output_path in script_templates.items():
            template = scripts_env.get_template(template_name)
            content = template.render(**context)
    
            output_path.write_text(
                content.rstrip() + "\n",
                encoding="utf-8",
            )
    
            output_path.chmod(0o755)
            generated_files.append(output_path)
    
        # Copy the static stop_server.sh script.
        stop_server_template = ecf_template_dir / "stop_server.sh"
        stop_server_path = exp_ecf_path / "stop_server.sh"
    
        if not stop_server_template.is_file():
            raise FileNotFoundError(
                f"ecFlow stop-server script not found: "
                f"{stop_server_template}"
            )
    
        shutil.copy2(stop_server_template, stop_server_path)
        stop_server_path.chmod(0o755)
    
        generated_files.append(stop_server_path)

        # Copy all files from the ecFlow include directory.
        include_dir = ecf_template_dir / "include"

        if not include_dir.is_dir():
            raise FileNotFoundError(
                f"ecFlow include directory not found: {include_dir}"
            )

        for source_file in include_dir.iterdir():
            if not source_file.is_file():
                continue

            destination_file = exp_ecf_path / source_file.name
            shutil.copy2(source_file, destination_file)
            generated_files.append(destination_file)

            logger.info(
                "Copied ecFlow include file: %s -> %s",
                source_file,
                destination_file,
            )

        logger.info(
            "Generated %d ecFlow file(s) in %s.",
            len(generated_files),
            exp_case_path,
        )

        return generated_files

    # -----------------------------------------------------------------
    # Create symlinks to NCO directories
    # -----------------------------------------------------------------

    def create_symlinks_dirs(
        self,
        exp_case_path: Path,
        log_dir: Path,
        tmp_dir: Path,
        com_dir: Path,
    ) -> None:
        """Create symlinks to log, tmp, and com directories."""
        
        symlink_dirs = {
            "log_dir": log_dir,
            "tmp_dir": tmp_dir,
            "com_dir": com_dir,
        }
 
        for link_name, source_dir in symlink_dirs.items():
            link_path = exp_case_path / link_name

            # Create the source directory if it doesn't exist.
            source_dir.mkdir(parents=True, exist_ok=True)

            # Handle an existing symlink.
            if link_path.is_symlink():
                if link_path.resolve() == source_dir.resolve():
                    logger.debug("Symlink already exists: %s", link_path)
                    continue
    
                raise FileExistsError(
                    f"Symlink already exists and points elsewhere: {link_path}"
                )
    
            if link_path.exists():
                raise FileExistsError(
                    f"Cannot create symlink; destination already exists: {link_path}"
                )

            # Create the symlinks
            link_path.symlink_to(source_dir, target_is_directory=True)
    
            logger.info("Created symlink: %s -> %s", link_path, source_dir)

    # -----------------------------------------------------------------
    # Generate configurations and job cards for all tasks
    # -----------------------------------------------------------------

    def generate(self) -> list[Path]:
        """Generate reusable configuration groups and task configurations."""
    
        self.load_config()
        self.load_config_platform()

        self.config["nco_vars"] = resolve_config_references(
            self.config["nco_vars"],
            {"HOMEufsvrf": str(self.repo_dir), "app": self.config["app"]},
        )

        output_dir = self.get_output_dir()
        generated_files: list[Path] = []
    
        # Generate reusable configuration files, such as config_common.yaml.
        for group_name, group_definition in self.config.items():
    
            if not group_name.startswith("config_"):
                continue
    
            if not isinstance(group_definition, list):
                raise ValueError(
                    f"Reusable group '{group_name}' must be a list "
                    "of parameter group names."
                )
    
            config_name = group_name.removeprefix("config_")
    
            group_config = self.build_task_config(
                task_name=config_name,
                group_names=[group_name],
            )

            if config_name == "common":
                for key in self.config.get("app", {}):
                    value = group_config.get(key)
                    if isinstance(value, str):
                        group_config[key] = value.lower()
    
            output_file = self.write_task_config(
                task_name=config_name,
                task_config=group_config,
                output_dir=output_dir,
            )
    
            generated_files.append(output_file)
    
        # Generate task-specific configuration files.
        tasks = self.config["tasks"]
        task_list = self.validate_task_list()

        mdt_config: dict[str, Any] = {}
        if any(name.startswith("mdt_") for name in task_list):
            mdt_path = self.script_dir / "config_mdt.yaml"
            with mdt_path.open("r", encoding="utf-8") as stream:
                loaded_mdt_config = yaml.safe_load(stream)
            if not isinstance(loaded_mdt_config, dict):
                raise ValueError(f"{mdt_path} must contain a mapping.")
            mdt_config = loaded_mdt_config

        for task_name in task_list:
            task_definition = tasks[task_name]

            if not isinstance(task_definition, dict):
                raise ValueError(
                    f"Task '{task_name}' must be a dictionary."
                )

            group_names = task_definition.get("groups", [])
            hpc_params = task_definition.get("hpc", {})

            if not isinstance(hpc_params, dict):
                raise ValueError(
                    f"Task '{task_name}': 'hpc' must be a dictionary."
                )

            if task_name.startswith("mdt_"):
                if not isinstance(group_names, dict):
                    raise ValueError(
                        f"Task '{task_name}': 'groups' must be a mapping."
                    )

                task_config = {}
                configured_lookups = deepcopy(task_definition.get("variable_lookups", {}))
                shared_roles = {}
                if isinstance(configured_lookups, dict):
                    shared_roles = configured_lookups.pop("inputs", {})
                    if not isinstance(shared_roles, dict):
                        raise ValueError(f"Task '{task_name}': variable_lookups.inputs must be a mapping.")
                    for input_name, roles in shared_roles.items():
                        if not any(
                            isinstance(group_names.get(section), list)
                            and input_name in group_names[section]
                            for section in ("pairing", "reductions", "combine")
                        ):
                            raise ValueError(
                                f"Task '{task_name}': shared lookup input {input_name!r} is not selected."
                            )
                        if (
                            not isinstance(roles, dict)
                            or set(roles) != {"observation", "model"}
                            or not all(isinstance(value, str) and value.strip() for value in roles.values())
                        ):
                            raise ValueError(
                                f"Task '{task_name}': shared lookup input {input_name!r} "
                                "requires observation and model names."
                            )
                assignment_keys: dict[str, dict[tuple[str, str], str]] = {}
                display_names: dict[str, dict[str, str]] = {}
                selected_names: dict[str, set[str]] = {}
                scorecard_selections: dict[tuple[str, str], list[str]] = {}
                scorecard_overrides: dict[tuple[str, str], dict] = {}
                statsmap_selections: dict[tuple[str, str], list[str]] = {}
                for section, names in group_names.items():
                    if not isinstance(section, str):
                        raise ValueError(
                            f"Task '{task_name}': invalid MDT section {section!r}."
                        )
                    assignments = None
                    if section in ("statistics", "plots"):
                        plot_selections: dict[str, dict[str, list[str]]] = {}
                        plot_variable_mode = None
                        entries = [names] if isinstance(names, (dict, str)) else names
                        if isinstance(entries, list) and any(
                            isinstance(entry, dict)
                            or (isinstance(entry, str) and ":" in entry)
                            for entry in entries
                        ):
                            assignments = []
                            seen_assignments = set()
                            for entry in entries:
                                if isinstance(entry, str):
                                    input_name, separator, value = entry.partition(":")
                                    if not separator:
                                        raise ValueError(
                                            f"Task '{task_name}': invalid {section} assignment {entry!r}."
                                        )
                                    try:
                                        entry = {input_name.strip(): yaml.safe_load(value)}
                                    except yaml.YAMLError as exc:
                                        raise ValueError(
                                            f"Task '{task_name}': invalid {section} assignment {entry!r}."
                                        ) from exc
                                if not isinstance(entry, dict):
                                    raise ValueError(
                                        f"Task '{task_name}': invalid {section} assignment {entry!r}."
                                    )
                                for input_name, selected in entry.items():
                                    if (
                                        not isinstance(input_name, str)
                                        or not (
                                            isinstance(selected, list)
                                            and all(isinstance(name, str) for name in selected)
                                            or section == "plots" and isinstance(selected, dict)
                                        )
                                    ):
                                        raise ValueError(
                                            f"Task '{task_name}': invalid {section} assignment {entry!r}."
                                        )
                                    input_sections = [
                                        input_section
                                        for input_section in ("pairing", "reductions", "combine")
                                        if isinstance(group_names.get(input_section), list)
                                        and input_name in group_names[input_section]
                                    ]
                                    if not input_sections:
                                        raise ValueError(
                                            f"Task '{task_name}': {section} input {input_name!r} "
                                            "is not selected in pairing, reductions, or combine."
                                        )
                                    if len(input_sections) > 1:
                                        raise ValueError(
                                            f"Task '{task_name}': {section} input {input_name!r} "
                                            f"is ambiguous across sections {input_sections}."
                                        )
                                    if section == "plots":
                                        variable_mode = isinstance(selected, dict)
                                        if plot_variable_mode is not None and variable_mode != plot_variable_mode:
                                            raise ValueError(
                                                f"Task '{task_name}': cannot mix plot entries and variable selections."
                                            )
                                        plot_variable_mode = variable_mode
                                        if variable_mode:
                                            if not selected:
                                                raise ValueError(
                                                    f"Task '{task_name}': plots input {input_name!r} "
                                                    "requires at least one plot."
                                                )
                                            input_plots = plot_selections.setdefault(input_name, {})
                                            for plot, variables in selected.items():
                                                if (
                                                    not isinstance(plot, str)
                                                    or not isinstance(variables, list)
                                                    or not variables
                                                    or not all(isinstance(variable, str) for variable in variables)
                                                ):
                                                    raise ValueError(
                                                        f"Task '{task_name}': invalid plots assignment {entry!r}."
                                                    )
                                                if any(
                                                    not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", variable)
                                                    for variable in variables
                                                ):
                                                    raise ValueError(
                                                        f"Task '{task_name}': plot {plot!r} variables must be valid name components."
                                                    )
                                                if len(variables) != len(set(variables)):
                                                    raise ValueError(
                                                        f"Task '{task_name}': plot {plot!r} has duplicate variables."
                                                    )
                                                if plot in input_plots:
                                                    raise ValueError(
                                                        f"Task '{task_name}': duplicate plots entry {plot!r}."
                                                    )
                                                input_plots[plot] = variables
                                            selected = list(selected)
                                    for name in selected:
                                        assignment = (input_name, name)
                                        if assignment in seen_assignments:
                                            raise ValueError(
                                                f"Task '{task_name}': duplicate {section} entry {name!r}."
                                            )
                                        assignments.append(assignment)
                                        seen_assignments.add(assignment)
                            if section == "plots" and plot_variable_mode:
                                plot_templates = mdt_config.get("plots", {})
                                scorecards = {
                                    name for name, item in plot_templates.items()
                                    if isinstance(item, dict) and item.get("type") == "scorecard"
                                } if isinstance(plot_templates, dict) else set()
                                scorecard_selections = {
                                    (input_name, plot): variables
                                    for input_name, plots in plot_selections.items()
                                    for plot, variables in plots.items() if plot in scorecards
                                }
                                statsmaps = {
                                    name for name, item in plot_templates.items()
                                    if isinstance(item, dict) and item.get("type") == "statsmap"
                                } if isinstance(plot_templates, dict) else set()
                                statsmap_selections = {
                                    (input_name, plot): variables
                                    for input_name, plots in plot_selections.items()
                                    for plot, variables in plots.items() if plot in statsmaps
                                }
                                scorecard_overrides = expand_mdt_plot_selections(
                                    plot_selections, configured_lookups, task_name, scorecards, shared_roles,
                                )
                            names = list(dict.fromkeys(name for _, name in assignments))
                    if not isinstance(names, list) or not all(
                        isinstance(name, str) for name in names
                    ):
                        raise ValueError(
                            f"Task '{task_name}': invalid names for {section!r}."
                        )
                    source = mdt_config.get(section)
                    if not isinstance(source, dict):
                        raise ValueError(
                            f"Task '{task_name}': unknown MDT section {section!r}."
                        )
                    if section == "statistics" and assignments is not None:
                        assignments = expand_mdt_statistics_selections(
                            assignments, configured_lookups, source, task_name, shared_roles,
                        )
                        names = list(dict.fromkeys(name for _, name in assignments))
                    missing = [name for name in names if name not in source]
                    if missing:
                        raise ValueError(
                            f"Task '{task_name}': unknown {section} entries: {missing}"
                        )
                    if assignments is not None:
                        assignment_keys[section] = {}
                        display_names[section] = {}
                        selected_names[section] = set(names)
                        repeated = {
                            name for name in names
                            if sum(selected == name for _, selected in assignments) > 1
                        }
                        task_config[section] = {}
                        for input_name, name in assignments:
                            if section == "plots":
                                output_name = f"{name}_{input_name.removeprefix('pair_')}"
                            else:
                                output_name = f"{input_name}_{name}" if name in repeated else name
                            if output_name in task_config[section] or (
                                output_name != name and output_name in names
                            ):
                                raise ValueError(
                                    f"Task '{task_name}': duplicate generated {section} entry {output_name!r}."
                                )
                            item = deepcopy(source[name])
                            if not isinstance(item, dict):
                                raise ValueError(
                                    f"Task '{task_name}': {section} entry {name!r} must be a mapping."
                                )
                            item["input"] = input_name
                            task_config[section][output_name] = item
                            assignment_keys[section][(input_name, name)] = output_name
                            display_names[section][output_name] = name
                    else:
                        task_config[section] = {
                            name: deepcopy(source[name]) for name in names
                        }

                resolution_context: dict[str, Any] = {
                    **self.config["nco_vars"],
                    "HOMEufsvrf": str(self.repo_dir),
                    "app": self.config["app"],
                }

                # For 'data' section, populate dates from common/cycles
                if "data" in task_config:
                    cycles = self.config.get("common", {}).get("cycles", {})
                    start_date_str = cycles.get("start")
                    populate_mdt_date_fields(task_config, cycles)

                    for data_name, item in task_config["data"].items():
                        if isinstance(item, dict) and isinstance(item.get("kwargs"), dict):
                            kwargs = item["kwargs"]
                            if "files" in kwargs:
                                files = expand_mdt_file_leads(
                                    kwargs["files"], kwargs.get("sel"), task_name, data_name,
                                )
                                kwargs["files"] = expand_mdt_file_dates(files, cycles)
                    
                    if start_date_str:
                        # Parse to datetime and format as YYYY-MM-DD
                        if isinstance(start_date_str, str):
                            start_dt = datetime.fromisoformat(str(start_date_str))
                        else:
                            start_dt = start_date_str
                        resolution_context["hh"] = start_dt.strftime("%H")

                shared_roles = resolve_config_references(shared_roles, resolution_context)
                variable_lookups = resolve_config_references(
                    configured_lookups,
                    resolution_context,
                )
                for section in ("statistics", "plots"):
                    normalize_mdt_input_lookups(
                        variable_lookups, section, assignment_keys.get(section, {}),
                        selected_names.get(section, set(task_config.get(section, {}))), task_name,
                    )
                expanded_names = {
                    section: expand_mdt_variable_lookups(
                        task_config, variable_lookups, section, task_name,
                        display_names.setdefault(section, {}), shared_roles,
                    )
                    for section in ("statistics", "plots")
                }
                for assignment, overrides in scorecard_overrides.items():
                    plot_name = assignment_keys["plots"][assignment]
                    kwargs = task_config["plots"][plot_name].get("kwargs")
                    if not isinstance(kwargs, dict):
                        raise ValueError(f"Task '{task_name}': scorecard {plot_name!r} requires a kwargs mapping.")
                    deep_merge(kwargs, overrides)
                resolve_mdt_variables(
                    task_config, variable_lookups,
                    self.script_dir / "config_mdt_var.yaml", task_name,
                )
                configure_mdt_statistics_regions(task_config, task_name)
                scorecard_variables = {
                    assignment_keys["plots"][assignment]: selected[0]
                    for assignment, selected in scorecard_selections.items()
                    if len(selected) == 1
                }
                for section in ("statistics", "plots"):
                    savenames: dict[str, str] = {}
                    for group_key, item in task_config.get(section, {}).items():
                        if not isinstance(item, dict) or not isinstance(item.get("kwargs"), dict):
                            continue
                        kwargs = item["kwargs"]
                        fields = tuple(kwargs) if section == "plots" else ("savename",)
                        for field in fields:
                            if field not in kwargs:
                                continue
                            value = kwargs[field]
                            variables = config_reference_names(value)
                            if not variables:
                                continue
                            pairing = item.get("input")
                            pair_variables = {"pair_name", "pair_first", "pair_second"}
                            if variables & pair_variables and (
                                not isinstance(pairing, str)
                                or not pairing.removeprefix("pair_")
                            ):
                                raise ValueError(
                                    f"Task '{task_name}': {section} entry {group_key!r} "
                                    f"requires a pairing input for its {field}."
                                )
                            name_context = {
                                **resolution_context,
                                "group_key": display_names[section].get(group_key, group_key),
                            }
                            name_context["variable_suffix"] = ""
                            section_lookups = variable_lookups.get(section, {})
                            lookup = section_lookups.get(group_key, {})
                            if isinstance(lookup, dict) and isinstance(lookup.get("variable"), str):
                                name_context["variable"] = lookup["variable"]
                                if group_key not in expanded_names[section]:
                                    name_context["variable_suffix"] = f"_{lookup['variable']}"
                            elif section == "plots" and group_key in scorecard_variables:
                                name_context["variable"] = scorecard_variables[group_key]
                                name_context["variable_suffix"] = f"_{scorecard_variables[group_key]}"
                            elif "variable" in variables:
                                raise ValueError(
                                    f"Task '{task_name}': {section} entry {group_key!r} "
                                    "requires a variable lookup for its template."
                                )
                            if isinstance(lookup, dict) and isinstance(lookup.get("observation"), str):
                                name_context["observation"] = lookup["observation"]
                            if isinstance(pairing, str):
                                pair_name = pairing.removeprefix("pair_")
                                name_context["pair_name"] = pair_name
                                if variables & {"pair_first", "pair_second"}:
                                    parts = pair_name.split("_", 2)
                                    if len(parts) < 2 or not all(parts[:2]):
                                        raise ValueError(
                                            f"Task '{task_name}': {section} entry {group_key!r} "
                                            f"requires a pairing name with two parts for its {field}."
                                        )
                                    name_context["pair_first"], name_context["pair_second"] = parts[:2]
                            kwargs[field] = resolve_config_references(value, name_context)
                        savename = kwargs.get("savename")
                        if isinstance(savename, str) and "{{" not in savename:
                            previous = savenames.get(savename)
                            if previous is not None and (
                                display_names[section].get(group_key, group_key) != group_key
                                or display_names[section].get(previous, previous) != previous
                            ):
                                raise ValueError(
                                    f"Task '{task_name}': {section} entries {previous!r} and "
                                    f"{group_key!r} have the same savename {savename!r}."
                                )
                            savenames[savename] = group_key

                def statistics_input(input_name: str, plot_name: str, variable: str) -> str:
                    stats_lookups = variable_lookups.get("statistics", {})
                    matches = [
                        name for name, lookup in stats_lookups.items()
                        if lookup.get("variable") == variable
                        and task_config["statistics"][name].get("input") == input_name
                    ]
                    if len(matches) != 1:
                        raise ValueError(
                            f"Task '{task_name}': plot {plot_name!r} variable {variable!r} "
                            f"requires exactly one selected statistics entry for input {input_name!r}."
                        )
                    return matches[0]

                for (input_name, plot), variables in scorecard_selections.items():
                    plot_name = assignment_keys["plots"][(input_name, plot)]
                    item = task_config["plots"][plot_name]
                    selected_stats = [statistics_input(input_name, plot_name, variable) for variable in variables]
                    item["input"] = selected_stats[0] if len(selected_stats) == 1 else selected_stats
                    labels = item["kwargs"].get("labels")
                    if labels is not None:
                        if not isinstance(labels, dict):
                            raise ValueError(f"Task '{task_name}': scorecard {plot_name!r} labels must be a mapping.")
                        item["kwargs"]["labels"] = {
                            name: labels[variable] if variable in labels else labels[name]
                            for variable, name in zip(variables, selected_stats)
                            if variable in labels or name in labels
                        }

                for (input_name, plot), variables in statsmap_selections.items():
                    plot_name = assignment_keys["plots"][(input_name, plot)]
                    for variable in variables:
                        name = f"{plot_name}_{variable}" if len(variables) > 1 else plot_name
                        task_config["plots"][name]["input"] = statistics_input(input_name, name, variable)

                if "prep" in task_config:
                    variables = meta.find_undeclared_variables(
                        Environment().parse(yaml.safe_dump(task_config["prep"]))
                    )
                    if variables & {"pair_name", "pair_first", "pair_second"}:
                        pairing = resolve_mdt_prep_pairing(
                            task_config, group_names, mdt_config, task_name,
                        )
                        pair_name = pairing.removeprefix("pair_")
                        parts = pair_name.split("_", 2)
                        if len(parts) < 2 or not all(parts[:2]):
                            raise ValueError(
                                f"Task '{task_name}': prep pairing {pairing!r} "
                                "requires a pairing name with two parts."
                            )
                        resolution_context.update({
                            "pair_name": pair_name,
                            "pair_first": parts[0],
                            "pair_second": parts[1],
                        })

                task_config = resolve_config_references(
                    task_config, resolution_context,
                )
            else:
                if not isinstance(group_names, list):
                    raise ValueError(
                        f"Task '{task_name}': 'groups' must be a list."
                    )
                task_config = self.build_task_config(
                    task_name=task_name,
                    group_names=group_names,
                    hpc_params=hpc_params,
                )

            output_file = self.write_task_config(
                task_name=task_name,
                task_config=task_config,
                output_dir=output_dir,
            )

            generated_files.append(output_file)
    
        logger.info(
            "Successfully generated %d configuration file(s).",
            len(generated_files),
        )

        # Generate job cards (ecf scripts)
        job_cards = self.generate_job_cards()

        # Generate ecFlow definition and supporting scripts.
        ecflow_files = self.generate_ecflow_files()

        return generated_files + job_cards + ecflow_files

# ---------------------------------------------------------------------
# Command-line interface
# ---------------------------------------------------------------------

def main() -> int:
    """Parse command-line arguments and generate configurations."""
    parser = argparse.ArgumentParser(
        description=(
            "Generate flattened WXVX task configuration files "
            "from config_base.yaml."
        )
    )

    parser.add_argument(
        "-c",
        "--config",
        default="config_base.yaml",
        help=(
            "Input YAML configuration file. Relative paths are "
            "resolved relative to the parm directory."
        ),
    )

    args = parser.parse_args()

    try:
        generator = ConfigGenerator(config_file=args.config)
        generator.generate()

    except (OSError, ValueError, yaml.YAMLError) as exc:
        logger.error("%s", exc)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
