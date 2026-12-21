#!/usr/bin/env python3
"""WXVX-specific setup helpers."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from setup_common import CommonSetup


class WXVXSetup:
    """WXVX-specific setup helpers."""

    TASK_VARIABLE_GROUPS = {
        "prewxvx": "var_common",
        "postwxvx_grid": "var_common",
        "postwxvx_obs": "var_common",
        "postwxvx_prcp": "var_prcp",
    }

    @classmethod
    def supports_task(cls, task_name: str) -> bool:
        return task_name in cls.TASK_VARIABLE_GROUPS

    @classmethod
    def build_task_config(cls, generator, task_name: str, task_definition,
                          hpc_params=None, merge_groups=None) -> dict:
        """Build WXVX-specific task parameters."""
        if isinstance(task_definition, dict):
            group_names = task_definition.get("groups", [])
        else:
            group_names = task_definition
        if merge_groups is None:
            def merge_groups(names, target, visited=None):
                if visited is None:
                    visited = set()
                for group_name in names:
                    if not isinstance(group_name, str):
                        raise ValueError(f"Invalid WXVX group name: {group_name!r}")
                    if group_name not in generator.config:
                        raise ValueError(
                            f"Task '{task_name}' references the undefined "
                            f"parameter group '{group_name}'."
                        )
                    group_config = generator.config[group_name]
                    if isinstance(group_config, list):
                        if group_name in visited:
                            raise ValueError(
                                f"Circular configuration reference detected "
                                f"for group '{group_name}' in task '{task_name}'."
                            )
                        merge_groups(group_config, target, visited | {group_name})
                    elif isinstance(group_config, dict):
                        CommonSetup.deep_merge(target, group_config)
        variable_group = cls.TASK_VARIABLE_GROUPS[task_name]
        source_groups = {"common", variable_group}
        group_names = [name for name in group_names if name not in source_groups]

        task_config = {}
        merge_groups(group_names, task_config)
        common = generator.config.get("common", {})
        cycles = common.get("cycles", {})
        leadtimes = {}
        variables = generator.config.get(variable_group, {}).get("variables", {})

        leadtime_groups = {
            "prewxvx": ("vx_grid2grid", "prewxvx"),
            "postwxvx_grid": ("vx_grid2grid",),
            "postwxvx_obs": ("vx_grid2obs",),
            "postwxvx_prcp": ("vx_grid2prcp",),
        }
        for group_name in leadtime_groups[task_name]:
            if group_name not in generator.config:
                continue
            group_config = {}
            merge_groups([group_name], group_config)
            if "leadtimes" not in group_config:
                continue
            group_leadtimes = group_config["leadtimes"]
            if not isinstance(group_leadtimes, dict):
                raise ValueError(f"'{group_name}.leadtimes' must be a mapping.")
            CommonSetup.deep_merge(leadtimes, group_leadtimes)

        leadtime_step = leadtimes.get("step")
        start = cycles.get("start")
        stop = cycles.get("stop")
        if leadtime_step is not None:
            task_config["freq"] = cls.leadtime_to_freq(leadtime_step)

        if task_name == "prewxvx":
            task_config.pop("leadtimes", None)
            leadtime_stop = leadtimes.get("stop")
            if leadtime_stop is not None:
                task_config["lead_time"] = int(leadtime_stop)
            if start is not None:
                task_config["start_date"] = cls.format_datetime(start)
            if stop is not None:
                task_config["end_date"] = cls.format_datetime(stop)
            vars_of_interest = list(variables)
            if "vx_grid2prcp" in generator.validate_task_list():
                vars_of_interest.extend(
                    generator.config.get("var_prcp", {}).get("variables", {})
                )
            task_config["vars_of_interest"] = vars_of_interest
        else:
            if start is not None:
                task_config["start_date"] = cls.format_iso_datetime(start)
            if stop is not None:
                task_config["end_date"] = cls.format_iso_datetime(stop)
            task_config["leadtimes"] = {
                "start": cls.time_to_hours(leadtimes["start"]),
                "end": cls.time_to_hours(leadtimes["stop"]),
                "step": cls.time_to_hours(leadtimes["step"]),
            }
            prefixes = []
            for variable in variables.values():
                name = variable["name"]
                level_type = variable["level_type"]
                levels = variable.get("levels", [])
                if level_type == "surface":
                    prefixes.append(f"{name}_{level_type}")
                else:
                    for level in levels:
                        prefixes.append(f"{name}_{level_type}_{int(level):04d}")
            task_config["variable_prefixes"] = sorted(prefixes)

        resolution_context = {
            **generator.config,
            "truth_data": generator.platform_config.get("truth_data", {}),
        }
        task_config = CommonSetup.resolve_config_references(
            task_config,
            resolution_context,
        )
        return task_config

    @staticmethod
    def format_datetime(value):
        """Format a date as YYYY-MM-DD HH:MM:SS."""
        if isinstance(value, datetime):
            return value.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(value, str):
            return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M:%S")
        raise TypeError(f"Expected datetime or string, got {type(value).__name__}")

    @staticmethod
    def format_iso_datetime(value: Any) -> str:
        """Format a date keeping the T separator (YYYY-MM-DDTHH:MM:SS)."""
        if isinstance(value, datetime):
            return value.isoformat(timespec="seconds")
        return str(value)

    @staticmethod
    def leadtime_to_freq(step: Any) -> Any:
        """Convert lead-time steps to the hour format expected by freq."""
        if isinstance(step, str) and ":" in step:
            return f"{int(step.split(':')[0])}h"
        if isinstance(step, (int, float)):
            return f"{step}h"
        return step

    @staticmethod
    def time_to_hours(value: Any) -> int:
        """Convert 'H:M:S' (or a number) to whole hours."""
        if isinstance(value, str) and ":" in value:
            hours, minutes, seconds = map(int, value.split(":"))
            return (hours * 3600 + minutes * 60 + seconds) // 3600
        return int(value)


format_datetime = WXVXSetup.format_datetime
format_iso_datetime = WXVXSetup.format_iso_datetime
leadtime_to_freq = WXVXSetup.leadtime_to_freq
time_to_hours = WXVXSetup.time_to_hours
SetupHandler = WXVXSetup


