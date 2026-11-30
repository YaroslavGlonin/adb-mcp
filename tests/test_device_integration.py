"""Интеграционные тесты на реальном устройстве/эмуляторе (маркер ``device``).

Запуск: ``uv run pytest -m device -q``. SERIAL берётся из ``ADB_MCP_TEST_DEVICE``
или из первого устройства, которое видит adb (предпочтительно emulator-*).
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import struct
from typing import Any

import pytest
from PIL import Image

from adb_mcp.adb_client import AdbClient, parse_viewport
from adb_mcp.config import Settings
from adb_mcp.server import AdbTools

pytestmark = [pytest.mark.device]


def _run(coro):
    return asyncio.run(coro)


async def _ui_tree(tools: AdbTools, serial: str, *, only_interactive: bool = False, attempts: int = 3) -> str:
    """get_ui_tree с повтором: uiautomator не всегда успевает дождаться idle-состояния."""
    last = ""
    for _ in range(attempts):
        last = await tools.get_ui_tree(serial, only_interactive=only_interactive)
        if not last.startswith('{"ok":false'):
            return last
        await asyncio.sleep(2.0)
    pytest.fail(f"get_ui_tree нестабилен: {last}")


@pytest.fixture(scope="module")
def device_serial() -> str:
    """Serial устройства для интеграционных тестов; skip, если устройства нет."""
    settings = Settings()
    client = AdbClient(settings)
    devices = _run(client.list_devices(refresh=True))
    ready = [device for device in devices if device.state == "device"]
    if not ready:
        pytest.skip("нет подключённых устройств (запустите эмулятор: android emulator start)")
    wanted = os.environ.get("ADB_MCP_TEST_DEVICE")
    if wanted:
        if wanted not in [device.serial for device in ready]:
            pytest.skip(f"ADB_MCP_TEST_DEVICE={wanted} не среди {ready}")
        return wanted
    emulators = [device.serial for device in ready if device.serial.startswith("emulator-")]
    return emulators[0] if emulators else ready[0].serial


@pytest.fixture
def tools(device_serial: str) -> AdbTools:
    settings = Settings(allowed_packages=["com.android.*", "com.example.*"])
    return AdbTools(settings)


@pytest.fixture(autouse=True)
def keep_device_awake(device_serial: str) -> None:
    """Не дать экрану уснуть между тестами: на погасшем экране uiautomator отдаёт null root node."""
    client = AdbClient(Settings())
    for cmd in (["input", "keyevent", "224"], ["wm", "dismiss-keyguard"]):
        try:
            _run(client.shell(device_serial, cmd, context=" ".join(cmd)))
        except Exception:  # pragma: no cover - ключевой блокировки может не быть
            pass


def payload(raw: str) -> dict[str, Any]:
    return json.loads(raw)


def test_list_devices_finds_the_device(device_serial: str, tools: AdbTools):
    response = payload(_run(tools.list_devices()))
    assert response["ok"] is True
    serials = [device["serial"] for device in response["data"]["devices"]]
    assert device_serial in serials


def test_get_ui_tree_compresses_and_indexes(device_serial: str, tools: AdbTools):
    text = _run(_ui_tree(tools, device_serial))
    lines = [line for line in text.splitlines() if line.startswith("#")]
    assert any(line.startswith("#1 ") for line in lines)

    tail = "\n".join(lines[-2:])
    assert "raw nodes" in tail
    assert "размер: raw" in tail
    percent = float(re.search(r"\(-([\d.]+)%\)", tail).group(1))
    assert percent > 70.0, tail

    # кэш индексов заполнен
    entry = tools.cache.entry(device_serial)
    assert entry is not None
    assert 1 in entry.nodes
    node = entry.nodes[1]
    assert node.bounds[2] >= node.bounds[0]
    assert node.cx == (node.bounds[0] + node.bounds[2]) // 2


def test_tap_element_then_stale_index_error(device_serial: str, tools: AdbTools):
    _run(tools.press_key(device_serial, "HOME"))
    text = _run(_ui_tree(tools, device_serial))
    entry = tools.cache.entry(device_serial)
    assert entry is not None and entry.nodes, f"пустое дерево:\n{text}"

    index = next((i for i, node in sorted(entry.nodes.items()) if node.clickable), None)
    if index is None:
        index = sorted(entry.nodes)[0]
    response = payload(_run(tools.tap_element(device_serial, index)))
    assert response["ok"] is True, response
    assert response["meta"]["cache_invalidated"] is True

    stale = payload(_run(tools.tap_element(device_serial, index)))
    assert stale["ok"] is False
    assert stale["error"]["code"] == "stale_element"

    # индексы обновляются и снова работают
    text = _run(_ui_tree(tools, device_serial))
    assert text.count("#") > 1
    _run(tools.press_key(device_serial, "HOME"))


def test_press_key_and_unknown_key(device_serial: str, tools: AdbTools):
    response = payload(_run(tools.press_key(device_serial, "BACK")))
    assert response["ok"] is True
    home = payload(_run(tools.press_key(device_serial, "HOME")))
    assert home["ok"] is True
    bad = payload(_run(tools.press_key(device_serial, "F13")))
    assert bad["error"]["code"] == "invalid_args"
    assert "KEYCODE" in bad["error"]["hint"] or "HOME" in bad["error"]["hint"]


def test_swipe_by_coordinates(device_serial: str, tools: AdbTools):
    _run(tools.press_key(device_serial, "HOME"))
    response = payload(_run(tools.swipe(device_serial, 540, 1600, 540, 700, 300)))
    assert response["ok"] is True
    assert response["data"]["detail"]["duration_ms"] == 300
    _run(tools.press_key(device_serial, "HOME"))


def test_screen_size_comes_from_active_viewport_not_wm_size(device_serial: str, tools: AdbTools):
    """``wm size`` отдаёт физический размер панели и про поворот молчит.

    Поэтому размеры для тапов и офскрин-фильтрации берём из активного viewport'а
    (``dumpsys display``): проверяем, что ``get_screen`` совпадает с устройством,
    а скриншот и UI-дерево живут в тех же координатах, что и тапы.
    """

    client = tools.client
    display = _run(client.shell(device_serial, ["dumpsys", "display", "--short"], limit=120_000, context="dumpsys display"))
    viewport = parse_viewport(display.text)
    assert viewport is not None, f"не нашли активный viewport в dumpsys display:\n{display.text[:400]}"
    width, height, rotation = viewport

    _device, screen = _run(client.get_screen(device_serial, refresh=True))
    assert (screen.width, screen.height, screen.rotation) == (width, height, rotation)

    # физический размер из wm size остаётся отдельным полем
    wm = _run(client.shell(device_serial, ["wm", "size"], context="wm size")).text
    physical = re.findall(r"(\d+)x(\d+)", wm)[-1]
    assert (screen.natural_width, screen.natural_height) == (int(physical[0]), int(physical[1]))

    # скриншот снимается в той же ориентации, что и координаты тапов
    _device, png = _run(client.screencap(device_serial))
    png_width, png_height = struct.unpack(">II", png[16:24])
    assert (png_width, png_height) == (screen.width, screen.height), "скриншот и координаты в разных системах"

    # офскрин-фильтр работает по этим же размерам: за пределами экрана узлов быть не должно
    text = _run(_ui_tree(tools, device_serial))
    assert f"# screen {screen.width}x{screen.height}" in text
    entry = tools.cache.entry(device_serial)
    assert entry is not None and entry.nodes, f"пустое дерево:\n{text}"
    for node in entry.nodes.values():
        left, top, right, bottom = node.bounds
        assert 0 <= left <= right <= screen.width, f"узел вне ширины {screen.width}: {node.bounds} {node.resource_id}"
        assert 0 <= top <= bottom <= screen.height, f"узел вне высоты {screen.height}: {node.bounds} {node.resource_id}"


def test_get_screenshot_returns_valid_jpeg(device_serial: str, tools: AdbTools):
    response = payload(_run(tools.get_screenshot(device_serial, max_height=360, quality=70)))
    data = response["data"]
    assert response["ok"] is True, data
    assert data["source_png_bytes"] > 10_000
    assert data["output_size"][1] <= 360
    assert data["jpeg_bytes"] < data["source_png_bytes"]

    decoded = base64.b64decode(data["image_base64"])
    with Image.open(io.BytesIO(decoded)) as image:
        assert image.format == "JPEG"
        assert image.size[1] <= 360


def test_launch_app_and_metrics_and_logcat(device_serial: str, tools: AdbTools):
    launch = payload(_run(tools.launch_app(device_serial, "com.android.settings")))
    assert launch["ok"] is True, launch
    assert launch["data"]["detail"]["package_name"] == "com.android.settings"
    assert launch["data"]["detail"]["current_activity"]

    metrics = payload(_run(tools.get_app_metrics(device_serial, "com.android.settings")))
    assert metrics["ok"] is True, metrics
    assert metrics["data"]["total_pss_mb"] > 0
    assert metrics["data"]["pid"]
    # активность либо принадлежит пакету, либо её нет (чужая активность не выдаётся за нашу)
    activity = metrics["data"]["activity"]
    assert activity is None or activity.startswith("com.android.settings/")
    assert metrics["data"]["foreground"] is (activity is not None)

    logcat = payload(_run(tools.get_logcat(device_serial, "com.android.settings", level="*", lines=25)))
    assert logcat["ok"] is True, logcat
    assert logcat["data"]["pid"] > 0
    assert isinstance(logcat["data"]["entries"], list)

    stopped = payload(_run(tools.force_stop_app(device_serial, "com.android.settings")))
    assert stopped["ok"] is True
    assert stopped["meta"]["cache_invalidated"] is True


def test_guardrails_block_packages_outside_allowlist(device_serial: str, tools: AdbTools):
    blocked = payload(_run(tools.launch_app(device_serial, "com.evil.browser")))
    assert blocked["ok"] is False
    assert blocked["error"]["code"] == "package_not_allowed"

    # пакет внутри белого списка, но не установлен → package_not_installed
    missing = payload(_run(tools.launch_app(device_serial, "com.example.definitely.not.installed")))
    assert missing["ok"] is False
    assert missing["error"]["code"] == "package_not_installed"


def test_input_text_rejects_cyrillic_on_device(device_serial: str, tools: AdbTools):
    response = payload(_run(tools.input_text(device_serial, "привет")))
    assert response["ok"] is False
    assert response["error"]["code"] == "unsupported_input"


def test_qa_scenario_ui_navigation(device_serial: str, tools: AdbTools):
    """Сценарий «открыть Настройки, найти строку, вернуться домой» без реальных тапов по контенту."""
    launch = payload(_run(tools.launch_app(device_serial, "com.android.settings")))
    assert launch["ok"] is True, launch

    interactive_tree = _run(_ui_tree(tools, device_serial, only_interactive=True))
    entry = tools.cache.entry(device_serial)
    assert entry is not None and entry.nodes, f"пустое интерактивное дерево:\n{interactive_tree}"

    swipe = payload(_run(tools.swipe(device_serial, 540, 1800, 540, 800, 400)))
    assert swipe["ok"] is True

    after = _run(_ui_tree(tools, device_serial))
    assert "#1 " in after
    assert "Settings" in after or "settings" in after.lower()

    home = payload(_run(tools.press_key(device_serial, "HOME")))
    assert home["ok"] is True
