"""Конфигурация adb-mcp: параметры CLI/env и guardrails.

Приоритет значений: флаги CLI > переменные окружения ``ADB_MCP_*`` > дефолты.
"""

from __future__ import annotations

import argparse
import os
import re
import tempfile
from collections.abc import Sequence
from fnmatch import fnmatch
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

# --- дефолты -----------------------------------------------------------------
DEFAULT_TIMEOUT = 10.0
DEFAULT_UI_TIMEOUT = 20.0
DEFAULT_MAX_OUTPUT_BYTES = 12_000
DEFAULT_UI_MAX_BYTES = 1_500_000
DEFAULT_BINARY_MAX_BYTES = 48_000_000
DEFAULT_LOGCAT_MAX_LINES = 50
DEFAULT_UI_MAX_NODES = 120
DEFAULT_SCREENSHOT_MAX_HEIGHT = 720
DEFAULT_SCREENSHOT_QUALITY = 75

#: Границы скриншота: нижняя — чтобы кадр остался читаемым, верхняя — чтобы не сжирать память.
MIN_SCREENSHOT_HEIGHT = 120
MAX_SCREENSHOT_HEIGHT = 4096
MIN_SCREENSHOT_QUALITY = 30
MAX_SCREENSHOT_QUALITY = 95

# --- переменные окружения ----------------------------------------------------
ENV_ADB_PATH = "ADB_MCP_ADB_PATH"
ENV_ALLOWED_PACKAGES = "ADB_MCP_ALLOWED_PACKAGES"
ENV_TIMEOUT = "ADB_MCP_TIMEOUT"
ENV_UI_TIMEOUT = "ADB_MCP_UI_TIMEOUT"
ENV_MAX_OUTPUT_BYTES = "ADB_MCP_MAX_OUTPUT_BYTES"
ENV_UI_MAX_BYTES = "ADB_MCP_UI_MAX_BYTES"
ENV_LOGCAT_MAX_LINES = "ADB_MCP_LOGCAT_MAX_LINES"
ENV_UI_MAX_NODES = "ADB_MCP_UI_MAX_NODES"
ENV_SCREENSHOT_MAX_HEIGHT = "ADB_MCP_SCREENSHOT_MAX_HEIGHT"
ENV_SCREENSHOT_QUALITY = "ADB_MCP_SCREENSHOT_QUALITY"
ENV_SAVE_SCREENSHOTS = "ADB_MCP_SAVE_SCREENSHOTS"
ENV_WORK_DIR = "ADB_MCP_WORK_DIR"
ENV_TRANSPORT = "ADB_MCP_TRANSPORT"
ENV_HOST = "ADB_MCP_HOST"
ENV_PORT = "ADB_MCP_PORT"
ENV_LOG_LEVEL = "ADB_MCP_LOG_LEVEL"

_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+$")


class PackageNotAllowedError(Exception):
    """Пакет вне белого списка (guardrail ``--allowed-packages``)."""

    def __init__(self, package: str, allowed: Sequence[str]) -> None:
        self.package = package
        self.allowed = list(allowed)
        super().__init__(
            f"package '{package}' не входит в белый список; "
            f"разрешено: {', '.join(self.allowed)}"
        )


def validate_package_name(package: str) -> str:
    """Возвращает нормализованное имя пакета либо raises ValueError."""
    if not isinstance(package, str):
        raise ValueError("package_name должен быть строкой")
    cleaned = package.strip()
    if not cleaned:
        raise ValueError("package_name пустой")
    if not _PACKAGE_RE.match(cleaned):
        raise ValueError(
            f"некорректное имя пакета: '{package}'; ожидается вид com.example.app"
        )
    return cleaned


def _split_packages(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def _env(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return None
    return value.strip()


def _as_bool(raw: str) -> bool:
    return raw.strip().lower() in {"1", "true", "yes", "on"}


class Settings(BaseModel):
    """Настройки сервера и guardrails."""

    # adb
    adb_path: Path | None = None

    # таймауты и лимиты
    default_timeout: float = DEFAULT_TIMEOUT
    ui_timeout: float = DEFAULT_UI_TIMEOUT
    logcat_timeout: float = 15.0
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    ui_max_bytes: int = DEFAULT_UI_MAX_BYTES
    binary_max_bytes: int = DEFAULT_BINARY_MAX_BYTES

    # guardrails
    allowed_packages: list[str] = Field(default_factory=list)

    # UI
    ui_max_nodes: int = DEFAULT_UI_MAX_NODES

    # скриншоты
    screenshot_max_height: int = DEFAULT_SCREENSHOT_MAX_HEIGHT
    screenshot_quality: int = DEFAULT_SCREENSHOT_QUALITY
    save_screenshots: bool = False
    work_dir: Path = Field(default_factory=lambda: Path(tempfile.gettempdir()) / "adb-mcp")

    # логcat
    logcat_max_lines: int = DEFAULT_LOGCAT_MAX_LINES

    # транспорт
    transport: Literal["stdio", "sse"] = "stdio"
    host: str = "127.0.0.1"
    port: int = 8000
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # --- guardrails -----------------------------------------------------------
    def is_package_allowed(self, package: str) -> bool:
        """Пустой список = разрешено всё. Иначе точное совпадение или wildcard ``*``."""
        if not self.allowed_packages:
            return True
        target = package.strip().lower()
        for pattern in self.allowed_packages:
            candidate = pattern.strip().lower()
            if candidate == target or fnmatch(target, candidate):
                return True
        return False

    def check_package(self, package: str) -> str:
        """Проверяет имя пакета и принадлежность белому списку.

        Возвращает нормализованное имя пакета.
        Raises:
            ValueError: имя пакета некорректное.
            PackageNotAllowedError: пакет вне белого списка.
        """
        cleaned = validate_package_name(package)
        if not self.is_package_allowed(cleaned):
            raise PackageNotAllowedError(cleaned, self.allowed_packages)
        return cleaned

    # --- производные значения -------------------------------------------------
    def resolved_adb(self) -> Path:
        """Путь к adb: явный параметр, либо поиск в PATH."""
        if self.adb_path is not None:
            return Path(self.adb_path)
        from shutil import which

        found = which("adb")
        if found:
            return Path(found)
        raise FileNotFoundError("adb не найден в PATH")

    def clamp_logcat_lines(self, lines: int) -> int:
        return max(1, min(int(lines), self.logcat_max_lines))

    def clamp_screenshot_height(self, max_height: int | None = None) -> int:
        """Высота: ``None`` → серверный дефолт (``--screenshot-max-height``), иначе аргумент тулза.

        Клиентский аргумент всегда остаётся в guardrail-границах ``120…4096``.
        """
        value = self.screenshot_max_height if max_height is None else int(max_height)
        return max(MIN_SCREENSHOT_HEIGHT, min(value, MAX_SCREENSHOT_HEIGHT))

    def clamp_screenshot_quality(self, quality: int | None = None) -> int:
        """JPEG quality: ``None`` → серверный дефолт (``--screenshot-quality``), иначе аргумент тулза."""
        value = self.screenshot_quality if quality is None else int(quality)
        return max(MIN_SCREENSHOT_QUALITY, min(value, MAX_SCREENSHOT_QUALITY))


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="adb-mcp",
        description="MCP-сервер для управления Android-устройствами через ADB.",
    )
    parser.add_argument("--adb-path", help="Путь к бинарю adb (по умолчанию ищется в PATH)")
    parser.add_argument("--timeout", type=float, help=f"Таймаут adb-команд, сек (default {DEFAULT_TIMEOUT})")
    parser.add_argument("--ui-timeout", type=float, help=f"Таймаут UI-дампа, сек (default {DEFAULT_UI_TIMEOUT})")
    parser.add_argument(
        "--allowed-packages",
        help=f"Белый список пакетов через запятую (env {ENV_ALLOWED_PACKAGES})",
    )
    parser.add_argument("--max-output-bytes", type=int, help=f"Кап stdout/stderr текстовых команд (default {DEFAULT_MAX_OUTPUT_BYTES})")
    parser.add_argument("--ui-max-bytes", type=int, help=f"Кап размера UI-дампа в байтах (default {DEFAULT_UI_MAX_BYTES})")
    parser.add_argument("--logcat-max-lines", type=int, help=f"Максимум строк logcat за вызов (default {DEFAULT_LOGCAT_MAX_LINES})")
    parser.add_argument("--ui-max-nodes", type=int, help=f"Максимум элементов в UI-дереве (default {DEFAULT_UI_MAX_NODES})")
    parser.add_argument("--screenshot-max-height", type=int, help=f"Максимальная высота скриншота, px (default {DEFAULT_SCREENSHOT_MAX_HEIGHT})")
    parser.add_argument("--screenshot-quality", type=int, help=f"JPEG quality (default {DEFAULT_SCREENSHOT_QUALITY})")
    parser.add_argument("--save-screenshots", action="store_true", help="Дополнительно сохранять скриншоты на диск")
    parser.add_argument("--work-dir", help="Каталог для артефактов (скриншоты, временные файлы)")
    parser.add_argument("--transport", choices=["stdio", "sse"], help="Транспорт MCP (default stdio)")
    parser.add_argument("--host", help="Host для SSE-транспорта")
    parser.add_argument("--port", type=int, help="Port для SSE-транспорта")
    parser.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR"], help="Уровень логов (в stderr)")
    parser.add_argument("-v", "--verbose", action="store_true", help="Логирование DEBUG")
    return parser


def build_settings(argv: Sequence[str] | None = None) -> Settings:
    """Собирает Settings из CLI-аргументов, env и дефолтов."""
    ns = build_arg_parser().parse_args(argv)

    kwargs: dict[str, object] = {}

    def pick(cli_value: object, env_name: str) -> object | None:
        if cli_value is not None:
            return cli_value
        return _env(env_name)

    value = pick(ns.adb_path, ENV_ADB_PATH)
    if value is not None:
        kwargs["adb_path"] = Path(str(value))

    value = pick(ns.timeout, ENV_TIMEOUT)
    if value is not None:
        kwargs["default_timeout"] = float(str(value))

    value = pick(ns.ui_timeout, ENV_UI_TIMEOUT)
    if value is not None:
        kwargs["ui_timeout"] = float(str(value))

    value = pick(ns.max_output_bytes, ENV_MAX_OUTPUT_BYTES)
    if value is not None:
        kwargs["max_output_bytes"] = int(str(value))

    value = pick(ns.ui_max_bytes, ENV_UI_MAX_BYTES)
    if value is not None:
        kwargs["ui_max_bytes"] = int(str(value))

    value = pick(ns.logcat_max_lines, ENV_LOGCAT_MAX_LINES)
    if value is not None:
        kwargs["logcat_max_lines"] = int(str(value))

    value = pick(ns.ui_max_nodes, ENV_UI_MAX_NODES)
    if value is not None:
        kwargs["ui_max_nodes"] = int(str(value))

    value = pick(ns.screenshot_max_height, ENV_SCREENSHOT_MAX_HEIGHT)
    if value is not None:
        kwargs["screenshot_max_height"] = int(str(value))

    value = pick(ns.screenshot_quality, ENV_SCREENSHOT_QUALITY)
    if value is not None:
        kwargs["screenshot_quality"] = int(str(value))

    value = pick(ns.work_dir, ENV_WORK_DIR)
    if value is not None:
        kwargs["work_dir"] = Path(str(value))

    value = pick(ns.transport, ENV_TRANSPORT)
    if value is not None:
        kwargs["transport"] = str(value)

    value = pick(ns.host, ENV_HOST)
    if value is not None:
        kwargs["host"] = str(value)

    value = pick(ns.port, ENV_PORT)
    if value is not None:
        kwargs["port"] = int(str(value))

    value = pick(ns.allowed_packages, ENV_ALLOWED_PACKAGES)
    if value is not None:
        kwargs["allowed_packages"] = _split_packages(str(value))

    save_screenshots = ns.save_screenshots
    if not save_screenshots:
        raw = _env(ENV_SAVE_SCREENSHOTS)
        save_screenshots = raw is not None and _as_bool(raw)
    kwargs["save_screenshots"] = save_screenshots

    log_level = "DEBUG" if ns.verbose else None
    if log_level is None:
        value = pick(ns.log_level, ENV_LOG_LEVEL)
        log_level = str(value) if value is not None else None
    if log_level is not None:
        kwargs["log_level"] = log_level

    return Settings(**kwargs)
