"""Тесты QA-агента из examples/qa_agent.py (без сети: только разбор ответов и отчёт)."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import pathlib
import sys
from types import SimpleNamespace

import pytest

EXAMPLE_PATH = pathlib.Path(__file__).resolve().parents[1] / "examples" / "qa_agent.py"


@pytest.fixture(scope="session")
def qa():
    """Загружает examples/qa_agent.py как модуль (он не является частью пакета)."""
    spec = importlib.util.spec_from_file_location("qa_agent", EXAMPLE_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["qa_agent"] = module
    spec.loader.exec_module(module)
    return module


def _jpeg_bytes() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "navy").save(buffer, format="JPEG")
    return buffer.getvalue()


# --- схемы тулзов ---------------------------------------------------------------
def test_tool_schema_supports_mcp_v1_and_v2(qa):
    v1 = SimpleNamespace(name="tap", description="Тап по координатам", inputSchema={"type": "object"})
    v2 = SimpleNamespace(name="tap", description="Тап по координатам", input_schema={"type": "object"})
    for tool in (v1, v2):
        schema = qa._tool_schema(tool)
        assert schema["type"] == "function"
        assert schema["function"]["name"] == "tap"
        assert schema["function"]["description"] == "Тап по координатам"
        assert schema["function"]["parameters"] == {"type": "object"}


def test_text_of_joins_text_and_images(qa):
    result = SimpleNamespace(
        content=[
            SimpleNamespace(type="text", text='{"ok":true,"data":{"x":1}}'),
            SimpleNamespace(type="image", data="…", mimeType="image/jpeg"),
        ],
        structuredContent=None,
    )
    text = qa._text_of(result)
    assert '"x":1' in text
    assert "изображение" in text

    structured = SimpleNamespace(content=[], structuredContent={"ok": True, "data": {"kept": 3}}, isError=False)
    assert json.loads(qa._text_of(structured))["data"]["kept"] == 3

    empty = SimpleNamespace(content=[], structuredContent=None, isError=True)
    assert json.loads(qa._text_of(empty))["ok"] is False


# --- разбор шагов ---------------------------------------------------------------
def test_record_step_reads_error_envelope(qa):
    text = json.dumps({"ok": False, "error": {"code": "stale_element", "message": "индексы устарели", "hint": "вызови get_ui_tree"}})
    record = qa._record_step(3, "tap_element", {"device_id": "x", "index": 4}, text, 0.5, None)
    assert record.ok is False
    assert record.error_code == "stale_element"
    assert record.error_hint == "вызови get_ui_tree"
    assert "stale_element" in record.summary
    assert record.raw_chars == len(text)


def test_record_step_handles_plain_ui_tree_text(qa):
    tree = "# tap_element(device_id, index) — по номеру #N\n#1 [Btn] \"OK\" center=(10,20)\n# kept 1 / raw nodes 12"
    record = qa._record_step(1, "get_ui_tree", {"device_id": "x"}, tree, 1.25, None)
    assert record.ok is True
    assert "kept 1" in record.summary
    assert record.ui_tree_excerpt.startswith("# tap_element")


def test_record_step_stores_screenshot_jpeg(qa, tmp_path):
    payload = {
        "ok": True,
        "data": {
            "device_id": "emulator-5554",
            "image_base64": base64.b64encode(_jpeg_bytes()).decode(),
            "output_size": [270, 600],
            "jpeg_bytes": 512,
            "base64_chars": 684,
        },
    }
    record = qa._record_step(2, "get_screenshot", {"device_id": "x"}, json.dumps(payload), 0.9, tmp_path)
    assert record.ok is True
    assert "JPEG" in record.summary
    path = pathlib.Path(record.screenshot_path)
    assert path.exists() and path.read_bytes()[:2] == b"\xff\xd8"
    assert "image_base64" not in record.detail


# --- промпт и CLI ---------------------------------------------------------------
def test_build_system_prompt_is_economical(qa):
    prompt = qa.build_system_prompt("emulator-5554", 15)
    for needle in ("tap_element", "get_ui_tree", "hint", "15"):
        assert needle in prompt
    assert "emulator-5554" in prompt

    auto = qa.build_system_prompt("", 8)
    assert "list_devices" in auto
    assert "8" in auto


def test_build_system_prompt_teaches_fast_paths(qa):
    """Агент должен знать про тап по тексту и with_ui: они режут число шагов."""
    prompt = qa.build_system_prompt("emulator-5554", 12)
    assert 'tap_element(device_id, query=' in prompt
    assert "with_ui=true" in prompt
    assert "экономь" in prompt


def test_chat_kwargs_toggles_reasoning(qa):
    with_tools = qa.chat_kwargs("m", [{"role": "user", "content": "s"}], [{"function": {"name": "tap"}}], "off")
    assert with_tools["tools"] and with_tools["tool_choice"] == "auto"
    assert with_tools["extra_body"]["chat_template_kwargs"] == {"thinking": False, "enable_thinking": False}

    plain = qa.chat_kwargs("m", [{"role": "user", "content": "s"}], None, "off")
    assert "tools" not in plain and "tool_choice" not in plain

    thinking = qa.chat_kwargs("m", [], [{"function": {"name": "tap"}}], "on")
    assert "extra_body" not in thinking


def test_record_step_keeps_with_ui_tree_out_of_detail(qa):
    payload = {
        "ok": True,
        "data": {
            "device_id": "emulator-5554",
            "action": "tap_element",
            "detail": {"query": "Поиск", "center": [100, 200]},
            "ui_tree": "# только интерактивные элементы\n#1 [Btn] \"OK\" center=(10,20)",
        },
    }
    record = qa._record_step(4, "tap_element", {"query": "Поиск"}, json.dumps(payload), 1.1, None)
    assert record.ok is True
    assert "with_ui" in record.summary
    assert "center=(10,20)" in record.ui_tree_excerpt
    assert "ui_tree" not in record.detail


def test_cli_defaults_and_server_args(qa):
    parser = qa.build_parser()
    args = parser.parse_args(["--scenario", "открой настройки", "--server-arg=--allowed-packages=com.android.*"])
    assert args.max_steps == 15
    assert args.scenario == "открой настройки"
    assert args.server_arg == ["--allowed-packages=com.android.*"]
    assert args.out == "qa_report.md"
    assert args.thinking == "off", "размышления по умолчанию выключены: шаг агента быстрее"

    assert parser.parse_args(["--scenario", "s", "--thinking", "on"]).thinking == "on"
    with pytest.raises(SystemExit):
        parser.parse_args(["--scenario", "s", "--thinking", "иногда"])


def test_system_prompt_warns_about_with_ui_cost(qa):
    """Промпт учит не ставить with_ui на каждое действие: свежее дерево стоит дамп."""
    prompt = qa.build_system_prompt("emulator-5554", 8)
    assert 'tap_element(device_id, query="Поиск")' in prompt, "тап по тексту — быстрый путь"
    assert "with_ui=true" in prompt
    assert "его не ставь" in prompt
    assert "~3 с" in prompt, "цена дампа названа в секундах"


# --- отчёт ---------------------------------------------------------------------
def test_render_report_contains_steps_errors_and_tree(qa):
    steps = [
        qa._record_step(1, "list_devices", {}, '{"ok":true,"data":{"devices":[{"serial":"emulator-5554","state":"device"}]}}', 0.2, None),
        qa._record_step(2, "get_ui_tree", {"device_id": "e"}, "# tap_element…\n#1 [Btn] \"OK\"", 1.0, None),
        qa._record_step(3, "tap_element", {"device_id": "e", "index": 9}, '{"ok":false,"error":{"code":"stale_element","message":"мало","hint":"обнови дерево"}}', 0.1, None),
    ]
    report = qa.render_report("сценарий", "gpt-4o-mini", "emulator-5554", steps, "цель достигнута", 1234, 12.5)
    assert "# Отчёт QA-агента (adb-mcp)" in report
    assert "| `list_devices` |" in report
    assert "**stale_element**" in report
    assert "обнови дерево" in report
    assert "## Последнее сжатое UI-дерево" in report
    assert "цель достигнута" in report
    assert "gpt-4o-mini" in report


def test_render_report_without_errors(qa):
    steps = [qa._record_step(1, "press_key", {"device_id": "e", "key": "home"}, '{"ok":true,"data":{"detail":{"key":"HOME"}}}', 0.1, None)]
    report = qa.render_report("s", "m", "e", steps, "готово", 0, 1.0)
    assert "- ошибок не было" in report
