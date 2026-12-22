"""Shared settings for independent Windows services."""

from collections.abc import Mapping
from typing import Any


class ConfigError(ValueError):
    """Only field names, never rejected input values, belong in configuration errors."""


def text(row: Mapping[str, Any], key: str) -> str:
    value = row[key]
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"invalid text field: {key}")
    return value


def integer(row: Mapping[str, Any], key: str, minimum: int = 1) -> int:
    value = row[key]
    if type(value) is not int or value < minimum:
        raise ConfigError(f"invalid integer field: {key}")
    return value
