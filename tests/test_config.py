"""Тесты guardrails и слияния конфигурации (CLI > env > дефолты)."""

from __future__ import annotations

from pathlib import Path

import pytest

from adb_mcp.config import (
    DEFAULT_LOGCAT_MAX_LINES,
    DEFAULT_TIMEOUT,
    PackageNotAllowedError,
    Settings,
    build_settings,
    validate_package_name,
)


# --- имена пакетов -------------------------------------------------------------
@pytest.mark.parametrize("package", ["com.example.app", "com.android.settings", "a.b_c9"])
def test_validate_package_name_accepts_normal_names(package: str):
    assert validate_package_name(package) == package


@pytest.mark.parametrize(
    "package",
    ["", "   ", "single", "com.example.app;rm -rf", "com.example app", "1com.example", "com.example.app/", "../etc"],
)
def test_validate_package_name_rejects_bad_names(package: str):
    with pytest.raises(ValueError):
        validate_package_name(package)


# --- белый список --------------------------------------------------------------
def test_empty_allowlist_permits_everything():
    settings = Settings()
    assert settings.is_package_allowed("com.anything.app") is True
    assert settings.check_package("com.anything.app") == "com.anything.app"


def test_allowlist_exact_and_wildcard():
    settings = Settings(allowed_packages=["com.example.app", "com.android.*"])
    assert settings.is_package_allowed("com.example.app") is True
    assert settings.is_package_allowed("com.android.settings") is True
    assert settings.is_package_allowed("com.example.other") is False
    assert settings.is_package_allowed("ru.vk.app") is False


def test_allowlist_is_case_insensitive():
    settings = Settings(allowed_packages=["com.Example.App"])
    assert settings.is_package_allowed("COM.example.APP") is True


def test_check_package_raises_with_allowed_list():
    settings = Settings(allowed_packages=["com.example.app"])
    with pytest.raises(PackageNotAllowedError) as exc_info:
        settings.check_package("com.evil.app")
    assert exc_info.value.package == "com.evil.app"
    assert "com.example.app" in str(exc_info.value)


def test_check_package_validates_before_allowlist():
    settings = Settings(allowed_packages=["com.example.app"])
    with pytest.raises(ValueError):
        settings.check_package("not a package!")


# --- лимиты ---------------------------------------------------------------------
def test_clamp_logcat_lines():
    settings = Settings(logcat_max_lines=100)
    assert settings.clamp_logcat_lines(10) == 10
    assert settings.clamp_logcat_lines(5000) == 100
    assert settings.clamp_logcat_lines(0) == 1
    assert settings.clamp_logcat_lines(-5) == 1


def test_clamp_screenshot_parameters():
    settings = Settings()
    assert settings.clamp_screenshot_quality(75) == 75
    assert settings.clamp_screenshot_quality(1) == 30
    assert settings.clamp_screenshot_quality(1000) == 95
    assert settings.clamp_screenshot_height(720) == 720
    assert settings.clamp_screenshot_height(10) == 120
    assert settings.clamp_screenshot_height(100_000) == 4096


def test_clamp_screenshot_parameters_without_argument_use_server_defaults():
    """``None`` означает «аргумент не указан» — берётся дефолт сервера (CLI/env)."""

    settings = Settings(screenshot_max_height=480, screenshot_quality=45)

    assert settings.clamp_screenshot_height() == 480
    assert settings.clamp_screenshot_quality() == 45
    # guardrail-границы остаются даже для серверного дефолта
    assert Settings(screenshot_max_height=10_000).clamp_screenshot_height() == 4096
    assert Settings(screenshot_quality=5).clamp_screenshot_quality() == 30


# --- adb-бинарь -----------------------------------------------------------------
def test_resolved_adb_uses_explicit_path():
    settings = Settings(adb_path=Path("C:/sdk/platform-tools/adb.exe"))
    assert settings.resolved_adb() == Path("C:/sdk/platform-tools/adb.exe")


def test_resolved_adb_searches_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "adb.exe").write_bytes(b"@echo off\n")
    monkeypatch.setenv("PATH", str(tmp_path))
    # shutil.which сохраняет регистр имени из файловой системы
    assert Settings().resolved_adb().name.lower() == "adb.exe"


def test_resolved_adb_raises_when_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(FileNotFoundError):
        Settings(adb_path=None).resolved_adb()


# --- CLI/env --------------------------------------------------------------------
def test_build_settings_defaults():
    settings = build_settings([])
    assert settings.transport == "stdio"
    assert settings.default_timeout == DEFAULT_TIMEOUT
    assert settings.logcat_max_lines == DEFAULT_LOGCAT_MAX_LINES
    assert settings.allowed_packages == []
    assert settings.log_level == "INFO"


def test_cli_overrides_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ADB_MCP_TIMEOUT", "1")
    monkeypatch.setenv("ADB_MCP_ALLOWED_PACKAGES", "com.from.env")
    settings = build_settings(["--timeout", "42", "--allowed-packages", "com.from.cli,com.other"])
    assert settings.default_timeout == 42.0
    assert settings.allowed_packages == ["com.from.cli", "com.other"]


def test_env_used_when_cli_omitted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("ADB_MCP_ALLOWED_PACKAGES", "com.example.*, com.other.app")
    monkeypatch.setenv("ADB_MCP_TRANSPORT", "sse")
    monkeypatch.setenv("ADB_MCP_PORT", "8123")
    monkeypatch.setenv("ADB_MCP_WORK_DIR", str(tmp_path))
    monkeypatch.setenv("ADB_MCP_SAVE_SCREENSHOTS", "true")
    settings = build_settings([])
    assert settings.allowed_packages == ["com.example.*", "com.other.app"]
    assert settings.transport == "sse"
    assert settings.port == 8123
    assert settings.work_dir == tmp_path
    assert settings.save_screenshots is True


def test_verbose_flag_sets_debug_log_level():
    assert build_settings(["--verbose"]).log_level == "DEBUG"
    assert build_settings(["-v", "--log-level", "WARNING"]).log_level == "DEBUG"


def test_cli_adb_path_and_ui_limits(tmp_path: Path):
    adb = tmp_path / "adb.exe"
    settings = build_settings(
        [
            "--adb-path",
            str(adb),
            "--ui-max-nodes",
            "40",
            "--logcat-max-lines",
            "25",
            "--ui-max-bytes",
            "100000",
            "--transport",
            "sse",
            "--host",
            "0.0.0.0",
        ]
    )
    assert settings.adb_path == adb
    assert settings.ui_max_nodes == 40
    assert settings.logcat_max_lines == 25
    assert settings.ui_max_bytes == 100_000
    assert settings.transport == "sse"
    assert settings.host == "0.0.0.0"


def test_invalid_transport_rejected():
    with pytest.raises(SystemExit):
        build_settings(["--transport", "carrier-pigeon"])


def test_empty_env_value_is_ignored(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ADB_MCP_TIMEOUT", "   ")
    assert build_settings([]).default_timeout == DEFAULT_TIMEOUT
