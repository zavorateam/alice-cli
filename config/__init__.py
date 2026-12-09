#!/usr/bin/env python3
"""Пакет конфигурации: единый TOML ConfigLoader + ConfigModel + validator.

Контракт: docs/config-agent-architecture.md.

Публичный API::

    from config import ConfigLoader, ConfigModel, AgentOverride, parse_toml
    from config import (
        ConfigError, ConfigParseError, ConfigIncludeError,
        ConfigCycleError, ConfigValidationError,
    )

    model = ConfigLoader().load(Path("alice.toml"))

Единственные источники истины:
  * ``parse_toml``    — TOML parsing (tomllib/tomli);
  * ``ConfigLoader``  — рекурсивный include (текстовая подстановка);
  * ``validate_config`` — валидация и merge-семантика;
  * ``ConfigModel``   — нормализованное состояние.
"""

from __future__ import annotations

from config.errors import (
    ConfigCycleError,
    ConfigError,
    ConfigIncludeError,
    ConfigParseError,
    ConfigValidationError,
)
from config.loader import TOML_BACKEND, ConfigLoader, parse_toml
from config.model import AgentOverride, ConfigModel
from config.schema import (
    AGENT_OVERRIDE_FIELDS,
    SUPPORTED_TOP_LEVEL_KEYS,
    merge_configs,
    validate_config,
)

__all__ = [
    # loader
    "ConfigLoader",
    "parse_toml",
    "TOML_BACKEND",
    # model
    "AgentOverride",
    "ConfigModel",
    # schema
    "validate_config",
    "merge_configs",
    "AGENT_OVERRIDE_FIELDS",
    "SUPPORTED_TOP_LEVEL_KEYS",
    # errors
    "ConfigError",
    "ConfigParseError",
    "ConfigIncludeError",
    "ConfigCycleError",
    "ConfigValidationError",
]
