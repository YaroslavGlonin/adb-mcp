"""Тесты MCP-слоя: регистрация 12 тулзов, конверты ответов, guardrails, кэш индексов."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from adb_mcp.adb_client import (
    KEYCODES,
    AdbError,
    AppMetrics,
    Device,
    ErrorCode,
    LaunchResult,
    LogcatReport,
    ScreenInfo,
)
from adb_mcp.config import Settings
from adb_mcp.server import TOOLS, AdbTools, configure_logging, create_server, transport_hint

SERIAL = "emulator-5554"


def make_png(width: int = 1080, height: int = 2400) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (30, 90, 150)).save(buffer, format="PNG")
    return buffer.getvalue()


class FakeClient:
    """Подставной AdbClient: известные ответы без устройства, с записью вызовов."""

    def __init__(
        self,
        dump_text: str,
        *,
        devices: list[Device] | None = None,
        png: bytes | None = None,
        screen: ScreenInfo | None = None,
    ) -> None:
        self.devices = devices if devices is not None else [
            Device(serial=SERIAL, state="device", model="Pixel 8a", product="emu64xa")
        ]
        self.dump_text = dump_text
        self.png = png if png is not None else make_png()
        self.screen = screen or ScreenInfo(width=1080, height=2400, density=420)
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.tap_points: list[tuple[int, int]] = []
        self.swipes: list[tuple[int, int, int, int, int]] = []
        self.keys: list[str] = []
        self.texts: list[str] = []
        self.stopped: list[str] = []
        self.launched: list[str] = []

    def _device(self, device_id: str = "") -> Device:
        if not self.devices:
            raise AdbError(ErrorCode.NO_DEVICES, "нет подключённых устройств", "Подключите устройство.")
        if not device_id:
            if len(self.devices) > 1:
                raise AdbError(
                    ErrorCode.AMBIGUOUS_DEVICE,
                    "устройств несколько, device_id обязателен",
                    "Вызовите list_devices и передайте serial.",
                )
            return self.devices[0]
        for device in self.devices:
            if device.serial == device_id:
                return device
        raise AdbError(
            ErrorCode.DEVICE_NOT_FOUND,
            f"устройство {device_id} не найдено",
            "Список доступных serial вернёт list_devices.",
        )

    def _record(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((name, args, kwargs))

    async def list_devices(self, *, refresh: bool = False) -> list[Device]:
        self._record("list_devices", refresh=refresh)
        return list(self.devices)

    async def resolve_device(self, device_id: str = "") -> Device:
        self._record("resolve_device", device_id)
        return self._device(device_id)

    async def get_screen(self, device_id: str = "", *, refresh: bool = False) -> tuple[Device, ScreenInfo]:
        self._record("get_screen", device_id, refresh=refresh)
        return self._device(device_id), self.screen

    async def dump_ui(self, device_id: str = "") -> tuple[Device, str]:
        self._record("dump_ui", device_id)
        return self._device(device_id), self.dump_text

    async def tap(self, device_id: str, x: int, y: int) -> Device:
        self._record("tap", device_id, x, y)
        self.tap_points.append((x, y))
        return self._device(device_id)

    async def swipe(self, device_id: str, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> Device:
        self._record("swipe", device_id, x1, y1, x2, y2, duration_ms)
        self.swipes.append((x1, y1, x2, y2, duration_ms))
        return self._device(device_id)

    async def input_text(self, device_id: str, text: str) -> Device:
        self._record("input_text", device_id, text)
        if not text.isascii():
            raise AdbError(
                ErrorCode.UNSUPPORTED_INPUT,
                "adb shell input text не поддерживает не-ASCII символы",
                "Используйте латиницу/цифры.",
            )
        self.texts.append(text)
        return self._device(device_id)

    async def press_key(self, device_id: str, key: str) -> Device:
        self._record("press_key", device_id, key)
        key = key.strip().upper()
        if key not in KEYCODES:
            raise AdbError(
                ErrorCode.INVALID_ARGS,
                f"неизвестная клавиша {key}",
                "Допустимы " + ", ".join(sorted(KEYCODES)) + ".",
            )
        self.keys.append(key)
        return self._device(device_id)

    async def screencap(self, device_id: str = "") -> tuple[Device, bytes]:
        self._record("screencap", device_id)
        return self._device(device_id), self.png

    async def get_logcat(
        self,
        device_id: str,
        package: str,
        *,
        level: str = "E",
        lines: int = 50,
    ) -> LogcatReport:
        self._record("get_logcat", device_id, package, level=level, lines=lines)
        return LogcatReport(
            package=package,
            pid=987,
            level=level,
            entries=["E/AndroidRuntime( 987): boom", "W/System.err( 987): warn"][:lines],
            crash_entries=["FATAL EXCEPTION: main", "java.lang.IllegalStateException"],
            fatal_found=True,
            truncated=False,
        )

    async def get_app_metrics(self, device_id: str, package: str) -> AppMetrics:
        self._record("get_app_metrics", device_id, package)
        if package not in {"com.android.settings", "com.example.app"}:
            raise AdbError(ErrorCode.PACKAGE_NOT_INSTALLED, f"{package} не установлен", "Установите пакет.")
        return AppMetrics(
            package=package,
            total_pss_mb=37.5,
            activity="com.android.settings/.Settings",
            foreground=True,
            native_heap_mb=7.6,
            dalvik_heap_mb=3.5,
            pid=987,
        )

    async def launch_app(self, device_id: str, package: str) -> LaunchResult:
        self._record("launch_app", device_id, package)
        self.launched.append(package)
        return LaunchResult(package=package, component=f"{package}/.MainActivity", method="monkey")

    async def current_activity(self, device_id: str) -> str | None:
        self._record("current_activity", device_id)
        return "com.example.app/.MainActivity"

    async def force_stop_app(self, device_id: str, package: str) -> Device:
        self._record("force_stop_app", device_id, package)
        self.stopped.append(package)
        return self._device(device_id)


def make_tools(tiny_dump: str, **client_kwargs) -> tuple[AdbTools, FakeClient]:
    client = FakeClient(tiny_dump, **client_kwargs)
    return AdbTools(Settings(work_dir=Path.cwd()), client), client


def payload(raw: str) -> dict[str, Any]:
    return json.loads(raw)


def tool_schema(tool: Any) -> dict[str, Any]:
    """Схема тулза: ``inputSchema`` в mcp 1.x, ``input_schema`` в mcp 2.x."""
    schema = getattr(tool, "inputSchema", None)
    if schema is None:
        schema = tool.input_schema
    return schema


async def registered_tools(app: Any) -> list[Any]:
    tools = app.list_tools()
    if asyncio.iscoroutine(tools):
        tools = await tools
    return list(tools)


# --- регистрация тулзов -------------------------------------------------------
async def test_server_registers_exactly_twelve_tools():
    app, _ = create_server(Settings())
    tools = await registered_tools(app)
    names = sorted(tool.name for tool in tools)
    assert names == sorted(name for name, _ in TOOLS)
    assert len(names) == 12
    for tool in tools:
        assert tool.description and tool.description.strip(), tool.name
        assert tool_schema(tool).get("properties") is not None, tool.name


async def test_swipe_schema_has_duration_ms_with_default():
    app, _ = create_server(Settings())
    tools = await registered_tools(app)
    swipe = next(tool for tool in tools if tool.name == "swipe")
    properties = tool_schema(swipe)["properties"]
    for key in ("device_id", "start_x", "start_y", "end_x", "end_y", "duration_ms"):
        assert key in properties
    assert properties["duration_ms"].get("default") == 300


async def test_get_ui_tree_schema_documents_only_interactive():
    app, _ = create_server(Settings())
    tools = await registered_tools(app)
    tree = next(tool for tool in tools if tool.name == "get_ui_tree")
    assert "only_interactive" in tool_schema(tree)["properties"]


# --- list_devices --------------------------------------------------------------
async def test_list_devices_returns_json_envelope(tiny_dump: str):
    tools, _client = make_tools(tiny_dump)
    response = payload(await tools.list_devices())
    assert response["ok"] is True
    device = response["data"]["devices"][0]
    assert device["serial"] == SERIAL
    assert device["state"] == "device"
    assert device["model"] == "Pixel 8a"


async def test_list_devices_reports_empty_list(tiny_dump: str):
    tools, _client = make_tools(tiny_dump, devices=[])
    response = payload(await tools.list_devices())
    assert response["ok"] is True
    assert response["data"]["devices"] == []


# --- get_ui_tree + кэш индексов -------------------------------------------------
async def test_get_ui_tree_returns_pruned_text_and_stats(tiny_dump: str):
    tools, _client = make_tools(tiny_dump)
    text = await tools.get_ui_tree(SERIAL)
    assert not text.startswith("{")
    assert "# tap_element(device_id, index)" in text
    assert "#1 " in text
    assert "raw nodes" in text
    assert "screen 1080x2400" in text


async def test_get_ui_tree_only_interactive(tiny_dump: str):
    tools, _client = make_tools(tiny_dump)
    full = await tools.get_ui_tree(SERIAL)
    interactive = await tools.get_ui_tree(SERIAL, only_interactive=True)
    assert "интерактивные" in interactive.lower()
    assert "интерактивные" not in full.lower()
    assert interactive.count("\n#") < full.count("\n#")


async def test_get_ui_tree_requests_fresh_screen_size(tiny_dump: str):
    """После поворота экрана width/height меняются местами: дамп должен судиться по свежим размерам."""

    tools, client = make_tools(tiny_dump)
    await tools.get_ui_tree(SERIAL)

    screens = [call for call in client.calls if call[0] == "get_screen"]
    assert screens and all(call[2].get("refresh") is True for call in screens)


async def test_tap_element_uses_cached_center_and_invalidates_cache(tiny_dump: str):
    tools, client = make_tools(tiny_dump)
    text = await tools.get_ui_tree(SERIAL)
    first = next(line for line in text.splitlines() if line.startswith("#1 "))
    cx, cy = (int(part) for part in first.split("center=(")[1].split(")")[0].split(","))

    response = payload(await tools.tap_element(SERIAL, 1))
    assert response["ok"] is True
    assert response["data"]["action"] == "tap_element"
    assert response["data"]["detail"]["center"] == [cx, cy]
    assert client.tap_points == [(cx, cy)]
    assert response["meta"]["cache_invalidated"] is True

    # после mutating-тулза индексы протухают
    stale = payload(await tools.tap_element(SERIAL, 1))
    assert stale["ok"] is False
    assert stale["error"]["code"] == ErrorCode.STALE_ELEMENT


async def test_tap_element_unknown_index_lists_available(tiny_dump: str):
    tools, _client = make_tools(tiny_dump)
    await tools.get_ui_tree(SERIAL)
    error = payload(await tools.tap_element(SERIAL, 4242))
    assert error["ok"] is False
    assert error["error"]["code"] == ErrorCode.STALE_ELEMENT
    assert "available" in error["error"]["details"]
    assert error["error"]["hint"]


async def test_tap_element_without_index_is_invalid(tiny_dump: str):
    tools, _client = make_tools(tiny_dump)
    error = payload(await tools.tap_element(SERIAL, 0))
    assert error["error"]["code"] == ErrorCode.INVALID_ARGS


async def test_mutating_tools_invalidate_index_cache(tiny_dump: str):
    tools, _client = make_tools(tiny_dump)
    await tools.get_ui_tree(SERIAL)
    await tools.swipe(SERIAL, 540, 1800, 540, 600, 400)
    error = payload(await tools.tap_element(SERIAL, 1))
    assert error["error"]["code"] == ErrorCode.STALE_ELEMENT


# --- тап по тексту (query) -----------------------------------------------------
async def test_tap_element_by_query_needs_no_prior_dump(tiny_dump: str):
    """query = «найти и тапнуть» одним вызовом: сервер сам снимает дамп."""
    tools, client = make_tools(tiny_dump)
    response = payload(await tools.tap_element(SERIAL, query="email"))
    assert response["ok"] is True
    detail = response["data"]["detail"]
    assert detail["query"] == "email"
    assert detail["text"] == "user@example.com"
    assert detail["matched_index"] >= 1
    assert detail["center"] == [540, 440]
    assert client.tap_points == [(540, 440)]
    # дамп и размеры экрана сняты самим сервером: отдельный get_ui_tree не нужен
    assert [call for call in client.calls if call[0] == "dump_ui"]
    assert [call for call in client.calls if call[0] == "get_screen"]


async def test_tap_element_by_query_is_case_insensitive_and_finds_resource_id(tiny_dump: str):
    tools, client = make_tools(tiny_dump)
    response = payload(await tools.tap_element(SERIAL, query="SIGN"))
    assert response["ok"] is True
    assert response["data"]["detail"]["text"] == "Sign in"
    assert client.tap_points == [(540, 1500)]

    client.tap_points.clear()
    by_id = payload(await tools.tap_element(SERIAL, query="password"))
    assert by_id["data"]["detail"]["center"] == [540, 560]
    assert client.tap_points == [(540, 560)]


async def test_tap_element_by_query_nth_picks_the_nth_match(tiny_dump: str):
    tools, client = make_tools(tiny_dump)
    first = payload(await tools.tap_element(SERIAL, query="item"))
    assert first["data"]["detail"]["matches"] == 2
    assert first["data"]["detail"]["text"] == "Item one"

    second = payload(await tools.tap_element(SERIAL, query="item", nth=2))
    assert second["data"]["detail"]["text"] == "Item two"
    assert second["data"]["detail"]["center"] == [340, 980]
    assert client.tap_points == [(340, 780), (340, 980)]


async def test_tap_element_by_query_reports_candidates_when_not_found(tiny_dump: str):
    tools, client = make_tools(tiny_dump)
    error = payload(await tools.tap_element(SERIAL, query="нет такого элемента"))
    assert error["ok"] is False
    assert error["error"]["code"] == ErrorCode.ELEMENT_NOT_FOUND
    assert error["error"]["details"]["query"] == "нет такого элемента"
    assert error["error"]["details"]["candidates"]
    assert "get_ui_tree" in error["error"]["hint"]
    assert client.tap_points == []


async def test_tap_element_by_query_rejects_bad_combinations(tiny_dump: str):
    tools, _client = make_tools(tiny_dump)
    both = payload(await tools.tap_element(SERIAL, index=3, query="email"))
    assert both["error"]["code"] == ErrorCode.INVALID_ARGS

    tools, _client = make_tools(tiny_dump)
    too_far = payload(await tools.tap_element(SERIAL, query="item", nth=9))
    assert too_far["error"]["code"] == ErrorCode.INVALID_ARGS
    assert too_far["error"]["details"]["matches"] == 2
    assert too_far["error"]["hint"]


def dump_calls(client: FakeClient) -> int:
    return len([call for call in client.calls if call[0] == "dump_ui"])


async def test_tap_element_by_query_uses_the_cached_tree_when_it_is_fresh(tiny_dump: str):
    """Дамп уже снят (get_ui_tree) — тап по тексту ищет по кэшу и не дампит снова."""
    tools, client = make_tools(tiny_dump)
    tree = await tools.get_ui_tree(SERIAL, only_interactive=True)
    assert "Open menu" in tree
    before = dump_calls(client)

    response = payload(await tools.tap_element(SERIAL, query="Open menu"))
    detail = response["data"]["detail"]
    assert detail["source"] == "cached_tree"
    assert detail["center"] == [1000, 90]
    assert client.tap_points == [(1000, 90)]
    assert dump_calls(client) == before, "свежий кэш: новый дамп не нужен"


async def test_tap_element_by_query_dumps_again_when_cache_is_not_enough(tiny_dump: str):
    """В интерактивном кэше совпадений нет — сервер снимает полный дамп и ищет в нём."""
    tools, client = make_tools(tiny_dump)
    await tools.get_ui_tree(SERIAL, only_interactive=True)
    before = dump_calls(client)

    response = payload(await tools.tap_element(SERIAL, query="Settings"))
    detail = response["data"]["detail"]
    assert response["ok"] is True
    assert detail["source"] == "fresh_dump"
    assert detail["center"] == [220, 90]
    assert dump_calls(client) == before + 1

    # в кэше «item» только один узел (список свёрнут) — второй совпавший ищут в свежем дампе
    second = payload(await tools.tap_element(SERIAL, query="item", nth=2))
    assert second["data"]["detail"]["text"] == "Item two"
    assert second["data"]["detail"]["source"] == "fresh_dump"


async def test_tap_element_by_query_dumps_again_after_the_cache_is_invalidated(tiny_dump: str):
    """После действия кэш протух — следующий тап по тексту обязан снять свежий дамп."""
    tools, client = make_tools(tiny_dump)
    await tools.get_ui_tree(SERIAL, only_interactive=True)
    first = payload(await tools.tap_element(SERIAL, query="Open menu"))
    assert first["data"]["detail"]["source"] == "cached_tree"
    after_cached = dump_calls(client)

    again = payload(await tools.tap_element(SERIAL, query="Open menu"))
    assert again["data"]["detail"]["source"] == "fresh_dump"
    assert dump_calls(client) == after_cached + 1


# --- with_ui: свежее дерево в том же ответе ------------------------------------
async def test_action_without_with_ui_returns_no_ui_tree(tiny_dump: str):
    tools, _client = make_tools(tiny_dump)
    response = payload(await tools.tap(SERIAL, 120, 640))
    assert response["data"]["ui_tree"] == ""
    assert response["meta"]["approx_chars"] == 0


async def test_tap_with_ui_returns_fresh_tree_and_valid_indices(tiny_dump: str):
    """with_ui=True экономит шаг: дерево в ответе, и по нему можно тапать сразу."""
    tools, _client = make_tools(tiny_dump)
    response = payload(await tools.tap(SERIAL, 120, 640, with_ui=True))
    tree = response["data"]["ui_tree"]
    assert tree.startswith("# только интерактивные элементы")
    assert "#1 " in tree
    assert response["meta"]["approx_chars"] == len(tree) > 0

    line = next(item for item in tree.splitlines() if item.startswith("#1 "))
    cx, cy = (int(part) for part in line.split("center=(")[1].split(")")[0].split(","))
    follow_up = payload(await tools.tap_element(SERIAL, 1))
    assert follow_up["ok"] is True
    assert follow_up["data"]["detail"]["center"] == [cx, cy]


async def test_launch_and_press_key_with_ui_carry_a_tree(tiny_dump: str):
    tools, _client = make_tools(tiny_dump)
    launch = payload(await tools.launch_app(SERIAL, "com.android.settings", with_ui=True))
    assert launch["ok"] is True
    assert "#1 " in launch["data"]["ui_tree"]

    tools, _client = make_tools(tiny_dump)
    key = payload(await tools.press_key(SERIAL, "BACK", with_ui=True))
    assert key["data"]["detail"] == {"key": "BACK"}
    assert "#1 " in key["data"]["ui_tree"]

    tools, _client = make_tools(tiny_dump)
    swipe = payload(await tools.swipe(SERIAL, 540, 1800, 540, 600, 400, with_ui=True))
    assert "#1 " in swipe["data"]["ui_tree"]

    tools, _client = make_tools(tiny_dump)
    typed = payload(await tools.input_text(SERIAL, "hello", with_ui=True))
    assert typed["data"]["detail"] == {"chars": 5}
    assert "#1 " in typed["data"]["ui_tree"]


async def test_with_ui_and_query_appear_in_schemas():
    app, _ = create_server(Settings())
    tools = await registered_tools(app)
    by_name = {tool.name: tool_schema(tool)["properties"] for tool in tools}
    for name in ("tap", "tap_element", "swipe", "input_text", "press_key", "launch_app"):
        assert "with_ui" in by_name[name], name
        assert by_name[name]["with_ui"]["type"] == "boolean", name
    assert {"query", "nth", "index", "with_ui"} <= set(by_name["tap_element"])
    # обязательными новые поля не становятся: старые вызовы остаются валидными
    required = {tool.name: tool_schema(tool).get("required", []) for tool in tools}
    for name in ("tap", "swipe", "input_text", "press_key", "launch_app"):
        assert "with_ui" not in required[name], name
    assert "query" not in required["tap_element"]


# --- действия по координатам ---------------------------------------------------
async def test_tap_and_swipe_report_coordinates(tiny_dump: str):
    tools, client = make_tools(tiny_dump)
    tap = payload(await tools.tap(SERIAL, 120, 640))
    assert tap["ok"] is True
    assert tap["data"]["detail"] == {"x": 120, "y": 640}

    swipe = payload(await tools.swipe(SERIAL, 540, 1800, 540, 600, 400))
    assert swipe["data"]["detail"]["start"] == [540, 1800]
    assert swipe["data"]["detail"]["end"] == [540, 600]
    assert swipe["data"]["detail"]["duration_ms"] == 400
    assert client.swipes == [(540, 1800, 540, 600, 400)]


async def test_swipe_duration_is_clamped_in_response(tiny_dump: str):
    tools, _client = make_tools(tiny_dump)
    response = payload(await tools.swipe(SERIAL, 1, 2, 3, 4, 999_999))
    assert response["data"]["detail"]["duration_ms"] == 5000


async def test_input_text_reports_char_count(tiny_dump: str):
    tools, client = make_tools(tiny_dump)
    response = payload(await tools.input_text(SERIAL, "hello@example.com"))
    assert response["ok"] is True
    assert response["data"]["detail"]["chars"] == 17
    assert client.texts == ["hello@example.com"]


async def test_input_text_non_ascii_maps_to_error_envelope(tiny_dump: str):
    tools, _client = make_tools(tiny_dump)
    error = payload(await tools.input_text(SERIAL, "привет"))
    assert error["ok"] is False
    assert error["error"]["code"] == ErrorCode.UNSUPPORTED_INPUT
    assert error["error"]["hint"]


async def test_press_key_maps_to_keycode_and_validates(tiny_dump: str):
    tools, client = make_tools(tiny_dump)
    response = payload(await tools.press_key(SERIAL, "back"))
    assert response["ok"] is True
    assert client.keys == ["BACK"]

    error = payload(await tools.press_key(SERIAL, "F13"))
    assert error["error"]["code"] == ErrorCode.INVALID_ARGS


# --- скриншот -------------------------------------------------------------------
async def test_get_screenshot_returns_downscaled_jpeg_base64(tiny_dump: str):
    settings = Settings(work_dir=Path.cwd(), save_screenshots=False)
    tools = AdbTools(settings, FakeClient(tiny_dump, png=make_png(1080, 2400)))
    response = payload(await tools.get_screenshot(SERIAL, max_height=600, quality=70))
    data = response["data"]
    assert response["ok"] is True
    assert data["source_size"] == [1080, 2400]
    assert data["output_size"] == [270, 600]
    assert data["jpeg_bytes"] > 0
    assert response["meta"]["approx_chars"] == data["base64_chars"]

    decoded = base64.b64decode(data["image_base64"])
    assert decoded[:2] == b"\xff\xd8"  # JPEG magic
    with Image.open(io.BytesIO(decoded)) as image:
        assert image.format == "JPEG"
        assert image.size == (270, 600)


async def test_get_screenshot_respects_min_height_cap(tiny_dump: str):
    tools, _client = make_tools(tiny_dump, png=make_png(500, 400))
    response = payload(await tools.get_screenshot(SERIAL, max_height=1, quality=1))
    data = response["data"]
    # max_height=1 clamp'ится к 120 px, поэтому высота пропорционально уменьшается до 120
    assert data["output_size"] == [150, 120]


async def test_get_screenshot_defaults_come_from_server_settings(tiny_dump: str):
    """--screenshot-max-height / --screenshot-quality работают, когда тулз вызывают без аргументов."""

    settings = Settings(work_dir=Path.cwd(), save_screenshots=False, screenshot_max_height=480, screenshot_quality=45)
    tools = AdbTools(settings, FakeClient(tiny_dump, png=make_png(1080, 2400)))

    data = payload(await tools.get_screenshot(SERIAL))["data"]

    assert data["output_size"] == [216, 480]


async def test_get_screenshot_arguments_override_server_settings(tiny_dump: str):
    settings = Settings(work_dir=Path.cwd(), save_screenshots=False, screenshot_max_height=480)
    tools = AdbTools(settings, FakeClient(tiny_dump, png=make_png(1080, 2400)))

    data = payload(await tools.get_screenshot(SERIAL, max_height=900))["data"]

    assert data["output_size"] == [405, 900]


async def test_get_screenshot_schema_keeps_defaults_open(tiny_dump: str):
    """В схеме нет захардкоженных 720/75: без аргумента дефолт берёт сервер."""

    app, _ = create_server(Settings(screenshot_max_height=300))
    tool = next(t for t in await registered_tools(app) if t.name == "get_screenshot")
    properties = tool_schema(tool)["properties"]
    assert properties["max_height"].get("default") is None
    assert properties["quality"].get("default") is None


async def test_get_screenshot_saves_file_when_enabled(tiny_dump: str, tmp_path: Path):
    settings = Settings(work_dir=tmp_path, save_screenshots=True)
    tools = AdbTools(settings, FakeClient(tiny_dump, png=make_png(200, 200)))
    first = payload(await tools.get_screenshot(SERIAL))
    second = payload(await tools.get_screenshot(SERIAL))
    saved = sorted(tmp_path.glob("screenshot_*.jpg"))
    assert len(saved) == 2
    assert first["data"]["saved_path"].endswith(".jpg")
    assert second["data"]["saved_path"] != first["data"]["saved_path"]
    for path in saved:
        assert path.read_bytes()[:2] == b"\xff\xd8"


# --- logcat / метрики -----------------------------------------------------------
async def test_get_logcat_returns_entries_and_crash_blocks(tiny_dump: str):
    tools, client = make_tools(tiny_dump)
    response = payload(await tools.get_logcat(SERIAL, "com.android.settings", level="E", lines=1))
    data = response["data"]
    assert data["pid"] == 987
    assert data["fatal_found"] is True
    assert len(data["entries"]) == 1
    assert data["crash_blocks"][0].startswith("FATAL EXCEPTION")
    assert client.calls[-1][0] == "get_logcat"


async def test_get_logcat_rejects_bad_package_name(tiny_dump: str):
    tools, _client = make_tools(tiny_dump)
    error = payload(await tools.get_logcat(SERIAL, "not a package;"))
    assert error["error"]["code"] == ErrorCode.INVALID_ARGS


async def test_get_app_metrics_returns_pss_and_activity(tiny_dump: str):
    tools, _client = make_tools(tiny_dump)
    response = payload(await tools.get_app_metrics(SERIAL, "com.android.settings"))
    data = response["data"]
    assert data["total_pss_mb"] == 37.5
    assert data["activity"] == "com.android.settings/.Settings"
    assert data["foreground"] is True
    assert data["pid"] == 987


async def test_get_app_metrics_reports_not_installed(tiny_dump: str):
    tools, _client = make_tools(tiny_dump)
    error = payload(await tools.get_app_metrics(SERIAL, "com.unknown.app"))
    assert error["error"]["code"] == ErrorCode.PACKAGE_NOT_INSTALLED


# --- запуск/остановка + guardrails ---------------------------------------------
async def test_launch_app_returns_method_and_activity(tiny_dump: str):
    tools, client = make_tools(tiny_dump)
    response = payload(await tools.launch_app(SERIAL, "com.example.app"))
    data = response["data"]
    assert data["action"] == "launch_app"
    assert data["detail"]["component"] == "com.example.app/.MainActivity"
    assert data["detail"]["method"] == "monkey"
    assert data["detail"]["current_activity"] == "com.example.app/.MainActivity"
    assert client.launched == ["com.example.app"]


async def test_force_stop_app_reports_package(tiny_dump: str):
    tools, client = make_tools(tiny_dump)
    response = payload(await tools.force_stop_app(SERIAL, "com.example.app"))
    assert response["data"]["detail"]["package_name"] == "com.example.app"
    assert client.stopped == ["com.example.app"]


@pytest.mark.parametrize(
    ("tool_name", "package"),
    [
        ("launch_app", "com.evil.app"),
        ("force_stop_app", "com.evil.app"),
        ("get_logcat", "com.evil.app"),
        ("get_app_metrics", "com.evil.app"),
    ],
)
async def test_guardrails_block_packages_outside_allowlist(tiny_dump: str, tool_name: str, package: str):
    settings = Settings(allowed_packages=["com.example.app"])
    client = FakeClient(tiny_dump)
    tools = AdbTools(settings, client)
    response = payload(await getattr(tools, tool_name)(SERIAL, package))
    assert response["ok"] is False
    assert response["error"]["code"] == ErrorCode.PACKAGE_NOT_ALLOWED
    assert "com.example.app" in response["error"]["message"]
    assert "--allowed-packages" in response["error"]["hint"]


async def test_guardrail_wildcard_allows_family(tiny_dump: str):
    settings = Settings(allowed_packages=["com.android.*"])
    tools = AdbTools(settings, FakeClient(tiny_dump))
    response = payload(await tools.launch_app(SERIAL, "com.android.settings"))
    assert response["ok"] is True


async def test_guardrails_do_not_block_navigation_tools(tiny_dump: str):
    settings = Settings(allowed_packages=["com.example.app"])
    tools = AdbTools(settings, FakeClient(tiny_dump))
    tree = await tools.get_ui_tree(SERIAL)
    assert "#1 " in tree  # навигационные тулзы не зависят от белого списка
    assert (await tools.tap(SERIAL, 10, 10)).startswith('{"ok":true')


# --- конверт ошибок -------------------------------------------------------------
async def test_device_resolution_errors_are_structured(tiny_dump: str):
    tools, _client = make_tools(tiny_dump, devices=[])
    error = payload(await tools.get_ui_tree(SERIAL))
    assert error["ok"] is False
    assert error["error"]["code"] == ErrorCode.NO_DEVICES
    assert "traceback" not in error["error"]

    two_devices = [Device(serial="a", state="device"), Device(serial="b", state="device")]
    tools, _client = make_tools(tiny_dump, devices=two_devices)
    ambiguous = payload(await tools.press_key("", "BACK"))
    assert ambiguous["error"]["code"] == ErrorCode.AMBIGUOUS_DEVICE

    unknown = payload(await tools.press_key("missing-serial", "BACK"))
    assert unknown["error"]["code"] == ErrorCode.DEVICE_NOT_FOUND
    assert unknown["error"]["hint"]


async def test_unexpected_exception_becomes_internal_error_envelope(tiny_dump: str):
    tools, client = make_tools(tiny_dump)

    async def boom(*args, **kwargs):
        raise RuntimeError("сломался adb")

    client.dump_ui = boom  # type: ignore[method-assign]
    error = payload(await tools.get_ui_tree(SERIAL))
    assert error["ok"] is False
    assert error["error"]["code"] == "internal_error"
    assert "RuntimeError" in error["error"]["message"]
    assert error["error"]["hint"]


# --- вызов через MCP-транспорт --------------------------------------------------
async def test_call_through_mcp_layer_returns_text_envelope(tiny_dump: str):
    settings = Settings(allowed_packages=["com.example.app"])
    app, _ = create_server(settings, AdbTools(settings, FakeClient(tiny_dump)))
    result = await app.call_tool("launch_app", {"device_id": SERIAL, "package_name": "com.evil.app"})
    texts = [chunk.text for chunk in result.content if getattr(chunk, "text", None)]
    assert texts
    payload_json = json.loads(texts[0])
    assert payload_json["ok"] is False
    assert payload_json["error"]["code"] == ErrorCode.PACKAGE_NOT_ALLOWED


async def test_call_ui_tree_through_mcp_layer(tiny_dump: str):
    settings = Settings()
    app, _ = create_server(settings, AdbTools(settings, FakeClient(tiny_dump)))
    result = await app.call_tool("get_ui_tree", {"device_id": SERIAL})
    texts = [chunk.text for chunk in result.content if getattr(chunk, "text", None)]
    assert "#1 " in texts[0]
    assert "raw nodes" in texts[0]


def test_configure_logging_writes_readable_logs_to_stream():
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    buffer = io.StringIO()
    try:
        configure_logging(Settings(log_level="INFO"), stream=buffer)
        logging.getLogger("adb_mcp").info("запуск adb-mcp (transport=%s)", "stdio")
    finally:
        root.handlers[:], root.level = saved_handlers, saved_level

    assert "INFO adb-mcp: запуск adb-mcp (transport=stdio)" in buffer.getvalue()


def test_transport_hint_explains_the_http_surface() -> None:
    """Логи при старте объясняют: stdio — это не HTTP, страница студии — у adb-mcp-web."""
    stdio = transport_hint(Settings(transport="stdio", host="127.0.0.1", port=8000))
    assert "HTTP-порт не поднимается" in stdio
    assert "adb-mcp-web" in stdio and "8080" in stdio

    sse = transport_hint(Settings(transport="sse", host="127.0.0.1", port=8000))
    assert "http://127.0.0.1:8000/sse" in sse
    assert "404" in sse and "adb-mcp-web" in sse


def test_server_logs_stay_utf8_under_windows_codepage():
    """Кодовая страница консоли не должна ломать русские логи сервера (Windows cp866)."""
    completed = subprocess.run(
        [sys.executable, "-m", "adb_mcp.server", "--transport", "stdio"],
        input=b"",
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "cp866"},
        timeout=90,
    )

    logs = completed.stderr.decode("utf-8")  # не UTF-8 → UnicodeDecodeError
    assert completed.returncode == 0, logs
    assert "запуск adb-mcp" in logs
