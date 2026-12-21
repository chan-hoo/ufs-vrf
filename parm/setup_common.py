#!/usr/bin/env python3
"""Shared helpers for the WXVX and MDT setup modules."""

from __future__ import annotations

import logging
import re
from copy import deepcopy
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined, meta


class CommonSetup:
    """Shared setup helpers."""

    RADAR_METRICS = frozenset({"R", "NMB", "NME", "RMSE", "MAE", "E1", "D1", "KGE", "CCC"})
    logger = logging.getLogger("setup")

    @staticmethod
    def deep_merge(target: dict, source: dict) -> dict:
        """Recursively merge source into target without modifying source."""
        for key, value in source.items():
            if key in target and isinstance(target[key], dict) and isinstance(value, dict):
                CommonSetup.deep_merge(target[key], value)
            else:
                target[key] = deepcopy(value)
        return target

    @staticmethod
    def make_env(template_dir: Path, **options: Any) -> Environment:
        """Create a strict Jinja2 environment for a template directory."""
        return Environment(
            loader=FileSystemLoader(str(template_dir)),
            undefined=StrictUndefined,
            **options,
        )

    @staticmethod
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

    @staticmethod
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
            names.update(CommonSetup.config_reference_names(child))
        return names


logging.basicConfig(level=logging.INFO, format="%(levelname)s::L%(lineno)d::%(message)s")
logger = CommonSetup.logger
RADAR_METRICS = CommonSetup.RADAR_METRICS
deep_merge = CommonSetup.deep_merge
make_env = CommonSetup.make_env
resolve_config_references = CommonSetup.resolve_config_references
config_reference_names = CommonSetup.config_reference_names


