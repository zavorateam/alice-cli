#!/usr/bin/env python3
"""Иерархия ошибок конфигурации (docs/config-agent-architecture.md, §2).

    ConfigError
    ├── ConfigParseError        # невалидный TOML
    ├── ConfigIncludeError      # include не найден / не читается
    ├── ConfigCycleError        # цикл include
    └── ConfigValidationError   # структура/значения после парсинга

Все ошибки несут путь файла-источника (``path``), а для циклов — полную
цепочку (``chain``). Частично загруженной конфигурации не существует:
``ConfigLoader.load()`` либо возвращает полный ``ConfigModel``, либо бросает
одно из этих исключений.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Sequence


class ConfigError(Exception):
    """Базовая ошибка конфигурации.

    Attributes:
        message: человекочитаемое описание.
        path: файл, к которому относится ошибка (если применим).
    """

    def __init__(self, message: str, path: Optional[Path] = None):
        self.message = message
        self.path = Path(path) if path is not None else None
        super().__init__(self._format())

    def _format(self) -> str:
        if self.path is not None:
            return f"{self.message} (файл: {self.path})"
        return self.message

    def __str__(self) -> str:
        return self._format()


class ConfigParseError(ConfigError):
    """Невалидный TOML (после подстановки include)."""


class ConfigIncludeError(ConfigError):
    """include-файл не найден, не читается или задан некорректно."""

    def __init__(self, message: str, path: Optional[Path] = None,
                 *, include_path: Optional[str] = None,
                 declared_in: Optional[Path] = None):
        self.include_path = include_path
        self.declared_in = Path(declared_in) if declared_in is not None else None
        if self.include_path is not None:
            message = f"{message}: {self.include_path!r}"
        if self.declared_in is not None:
            message = f"{message} (объявлен в: {self.declared_in})"
        super().__init__(message, path)


class ConfigCycleError(ConfigIncludeError):
    """Цикл include. Сообщение содержит полную цепочку путей.

    Attributes:
        chain: кортеж нормализованных путей от корня загрузки до повторно
            встреченного файла (последний элемент повторяет один из
            предыдущих — точку замыкания цикла).
    """

    def __init__(self, chain: Sequence[Path], *, declared_in: Optional[Path] = None):
        self.chain = tuple(Path(p) for p in chain)
        rendered = " -> ".join(str(p) for p in self.chain)
        repeated = self.chain[-1] if self.chain else None
        super().__init__(
            f"Цикл include: {rendered}",
            repeated,
            include_path=str(repeated) if repeated is not None else None,
            declared_in=declared_in,
        )


class ConfigValidationError(ConfigError):
    """Структура или значения конфигурации некорректны после парсинга.

    Attributes:
        key: dotted-ключ, на котором сработала валидация (если известен).
    """

    def __init__(self, message: str, path: Optional[Path] = None,
                 *, key: Optional[str] = None):
        self.key = key
        if key:
            message = f"ключ {key!r}: {message}"
        super().__init__(message, path)


__all__ = [
    "ConfigError",
    "ConfigParseError",
    "ConfigIncludeError",
    "ConfigCycleError",
    "ConfigValidationError",
]
