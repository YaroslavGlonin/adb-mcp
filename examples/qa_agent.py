"""QA-агент поверх adb-mcp: LLM (OpenAI-совместимый API) + 12 ADB-тулзов.

Пример::

    export BASE_URL=https://api.openai.com/v1
    export API_KEY=***
    export MODEL=gpt-4o-mini
    uv run --extra qa examples/qa_agent.py \\
        --scenario "Открой Настройки, найди строку Display, открой её и вернись домой" \\
        --device emulator-5554 --max-steps 15 --out reports/qa.md

Скрипт поднимает adb-mcp как stdio-MCP-сервер дочерним процессом, отдаёт модели
описания тулзов, крутит цикл «вызов тулза → результат → следующий шаг» и пишет
Markdown-отчёт со снимками экрана. Заглушек нет: без API_KEY скрипт честно падает
с подсказкой, а не «притворяется» агентом.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

DEFAULT_MODEL = "gpt-4o-mini"
UI_TREE_LINE_LIMIT = 1200  # сколько символов UI-дерева показывать в отчёте


# --- записи шагов ---------------------------------------------------------------
@dataclass(slots=True)
class StepRecord:
    index: int
    name: str
    arguments: dict[str, Any]
    ok: bool
    summary: str
    detail: dict[str, Any] = field(default_factory=dict)
    error_code: str = ""
    error_hint: str = ""
    raw_chars: int = 0
    ui_tree_excerpt: str = ""
    screenshot_path: str = ""
    duration_s: float = 0.0


def _tool_schema(tool: Any) -> dict[str, Any]:
    """Схема тулза для OpenAI: inputSchema (mcp 1.x) или input_schema (mcp 2.x)."""
    schema = getattr(tool, "inputSchema", None)
    if schema is None:
        schema = tool.input_schema
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description or "",
            "parameters": schema,
        },
    }


def _text_of(result: Any) -> str:
    """Собирает текстовый ответ MCP-тулза (и картинку подписывает заглушкой)."""
    parts: list[str] = []
    for block in getattr(result, "content", []) or []:
        block_type = getattr(block, "type", None)
        if block_type == "text":
            parts.append(block.text)
        elif block_type == "image":
            parts.append('{"ok":true,"data":{"note":"изображение от MCP-сервера"}}')
    if not parts:
        structured = getattr(result, "structuredContent", None)
        if structured:
            return json.dumps(structured, ensure_ascii=False)
        return json.dumps({"ok": bool(not getattr(result, "isError", False)), "data": {"empty": True}})
    return "\n".join(parts)


def _record_step(
    index: int,
    name: str,
    arguments: dict[str, Any],
    text: str,
    duration_s: float,
    screenshot_dir: Path | None,
) -> StepRecord:
    """Разбирает ответ тулза в человекочитаемую строку отчёта."""
    record = StepRecord(index=index, name=name, arguments=arguments, ok=True, summary="", duration_s=duration_s)
    record.raw_chars = len(text)

    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        # get_ui_tree отдаёт готовый текст, а не JSON
        record.summary = " | ".join(line for line in text.splitlines() if line.startswith("#"))[:400]
        record.ui_tree_excerpt = "\n".join(text.splitlines()[:UI_TREE_LINE_LIMIT])
        record.ok = not text.startswith('{"ok":false')
        return record

    if payload.get("ok") is False:
        error = payload.get("error", {})
        record.ok = False
        record.error_code = error.get("code", "")
        record.error_hint = error.get("hint", "")
        record.summary = f"{record.error_code}: {error.get('message', '')}"
        return record

    data = payload.get("data", {})
    record.detail = {key: value for key, value in data.items() if key not in {"image_base64", "ui_tree"}}
    if name == "get_ui_tree":
        record.summary = data.get("note", "") or f"{data.get('kept', 0)} элементов"
        record.ui_tree_excerpt = data.get("text", "")[:4000]
    elif name == "get_screenshot":
        record.summary = (
            f"{data.get('output_size')} JPEG {data.get('jpeg_bytes')} B "
            f"(base64 {data.get('base64_chars')} символов)"
        )
        if screenshot_dir is not None and data.get("image_base64"):
            screenshot_dir.mkdir(parents=True, exist_ok=True)
            path = screenshot_dir / f"step_{index:02d}_{name}.jpg"
            path.write_bytes(base64.b64decode(data["image_base64"]))
            record.screenshot_path = str(path)
    elif name == "list_devices":
        devices = data.get("devices", [])
        record.summary = ", ".join(f"{d['serial']} ({d['state']})" for d in devices) or "устройств нет"
    elif name in {"get_logcat", "get_app_metrics"}:
        record.summary = json.dumps(record.detail, ensure_ascii=False)[:300]
    else:
        record.summary = json.dumps(data.get("detail", data), ensure_ascii=False)[:300]

    # ``with_ui=true``: тулз принёс свежее дерево в том же ответе — сохраняем его в отчёт.
    ui_tree = data.get("ui_tree") or ""
    if ui_tree:
        record.summary += " + свежее UI-дерево (with_ui)"
        record.ui_tree_excerpt = "\n".join(ui_tree.splitlines()[:UI_TREE_LINE_LIMIT])
    return record


# --- системный промпт -----------------------------------------------------------
def build_system_prompt(device_id: str, max_steps: int) -> str:
    device_note = (
        f"Целевое устройство: {device_id}. " if device_id else "Устройств несколько — сначала list_devices.\n"
    )
    return (
        "Ты — QA-агент для Android. У тебя есть тулзы adb-mcp.\n"
        + device_note
        + f"Максимум шагов: {max_steps}. Каждый шаг агента стоит секунды — экономь их.\n\n"
          "Правила экономии шагов и контекста:\n"
          "1. Открыть элемент за один шаг: tap_element(device_id, query=\"Поиск\") — сервер сам "
          "найдёт текст/описание/resource-id в свежем дереве и тапнет его центр; это доли секунды. "
          "Свежего дерева нет — сервер снимет дамп сам.\n"
          "2. Индекс #N тапай только когда индекс уже известен из свежего дерева (get_ui_tree или "
          "with_ui того же шага).\n"
          "3. with_ui=true ставь только когда следующий шаг нужно выбирать по новому экрану "
          "(открылся список, диалог, переход): свежее дерево стоит ~3 с дампа. На действиях, "
          "которые ничего не открывают (BACK, swipe по уже открытому списку, ввод текста), его не "
          "ставь.\n"
          "4. get_ui_tree зови только когда дерева ещё нет; скриншот — только если текста дерева "
          "не хватает (изображение без подписей), иначе он лишний.\n"
          "5. Индексы #N протухают после действия без with_ui — вместо get_ui_tree можно тапнуть "
          "query=\"...\" (он сам снимет свежий дамп).\n"
          "6. При ошибке прочитай поле hint и следуй ему, не повторяй тот же вызов вслепую.\n"
          "7. input_text принимает только латиницу/цифры; кириллицу не вводь.\n"
          "8. Когда цель достигнута — прекрати вызывать тулзы и опиши результат: что открыто, "
          "какие элементы и значения найдены, какие ошибки logcat встретились."
    )


# --- ускорение LLM-шага ---------------------------------------------------------
#: Отключает «размышления» reasoning-моделей: замер на живом телефоне дал 1.7 с
#: вместо 3.4 с на шаг при том же выборе тулзов. Провайдер, который не знает таких
#: kwargs, отвечает ошибкой — агент тогда сам переходит на обычный запрос.
NO_THINK_KWARGS: dict[str, Any] = {
    "extra_body": {"chat_template_kwargs": {"thinking": False, "enable_thinking": False}}
}


def chat_kwargs(
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    thinking: str,
) -> dict[str, Any]:
    """Аргументы ``chat.completions.create``: с тулзами и, если нужно, без размышлений."""
    kwargs: dict[str, Any] = {"model": model, "messages": messages}
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"
    if thinking == "off":
        kwargs.update(NO_THINK_KWARGS)
    return kwargs


def _llm_error_text(exc: Exception) -> str:
    return (
        f"Ошибка обращения к модели ({type(exc).__name__}): {exc}\n"
        "Проверьте BASE_URL / API_KEY / MODEL."
    )


# --- цикл агента ---------------------------------------------------------------
async def run_agent(
    scenario: str,
    *,
    device_id: str,
    max_steps: int,
    model: str,
    base_url: str | None,
    api_key: str | None,
    server_args: list[str],
    screenshot_dir: Path | None,
    verbose: bool,
    thinking: str = "off",
) -> tuple[list[StepRecord], str, int]:
    """Открывает MCP-сессию и крутит цикл tool-calls до финального ответа модели."""
    try:
        from openai import AsyncOpenAI
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise SystemExit(
            "Нужен пакет openai: uv sync --extra qa (или uv run --extra qa examples/qa_agent.py)"
        ) from exc

    if not api_key:
        raise SystemExit("API_KEY (или OPENAI_API_KEY) не задан — агенту не с чем обращаться к модели.")

    client = AsyncOpenAI(base_url=base_url or None, api_key=api_key)
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "adb_mcp.server", "--transport", "stdio", *server_args],
        env={key: value for key, value in os.environ.items() if key.startswith("ADB_MCP_")},
    )

    steps: list[StepRecord] = []
    final_text = ""
    prompt_tokens = 0

    async with stdio_client(parameters) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            tools = await session.list_tools()
            openai_tools = [_tool_schema(tool) for tool in tools.tools]
            if verbose:
                print(f"[adb-mcp] тулзов: {len(openai_tools)}: {', '.join(t['function']['name'] for t in openai_tools)}", file=sys.stderr)

            messages: list[dict[str, Any]] = [
                {"role": "system", "content": build_system_prompt(device_id, max_steps)},
                {"role": "user", "content": scenario},
            ]

            for step_index in range(1, max_steps + 1):
                try:
                    completion = await client.chat.completions.create(
                        **chat_kwargs(model, messages, openai_tools, thinking)
                    )
                except Exception as exc:  # 401/404/429 — отчёт всё равно должен быть записан
                    if thinking == "off":
                        # Провайдер не знает chat_template_kwargs: откатываемся на обычный запрос.
                        thinking = "on"
                        if verbose:
                            print(
                                f"[adb-mcp] модель не приняла отключение размышлений ({type(exc).__name__}) "
                                "— продолжаем обычный запрос",
                                file=sys.stderr,
                            )
                        try:
                            completion = await client.chat.completions.create(
                                **chat_kwargs(model, messages, openai_tools, thinking)
                            )
                        except Exception as fallback_exc:
                            final_text = _llm_error_text(fallback_exc)
                            break
                    else:
                        final_text = _llm_error_text(exc)
                        break
                usage = getattr(completion, "usage", None)
                if usage is not None:
                    prompt_tokens += int(getattr(usage, "prompt_tokens", 0) or 0)
                choice = completion.choices[0]
                call = choice.message

                if not call.tool_calls:
                    final_text = call.content or ""
                    break

                messages.append(
                    {
                        "role": "assistant",
                        "content": call.content or "",
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                            }
                            for tc in call.tool_calls
                        ],
                    }
                )

                for tool_call in call.tool_calls:
                    name = tool_call.function.name
                    try:
                        arguments = json.loads(tool_call.function.arguments or "{}")
                    except json.JSONDecodeError:
                        arguments = {}
                    if device_id and "device_id" in arguments and not arguments["device_id"]:
                        arguments["device_id"] = device_id

                    started = time.perf_counter()
                    result = await session.call_tool(name, arguments)
                    text = _text_of(result)
                    duration = time.perf_counter() - started

                    record = _record_step(step_index, name, arguments, text, duration, screenshot_dir)
                    steps.append(record)
                    if verbose:
                        print(f"[{step_index}] {name}({arguments}) → {record.summary}", file=sys.stderr)

                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tool_call.id,
                            "content": text if name != "get_screenshot" else text[:1200] + "…<изображение опущено>",
                        }
                    )
            else:
                final_text = "Достигнут лимит шагов: агент не завершил сценарий."
                try:
                    completion = await client.chat.completions.create(
                        **chat_kwargs(
                            model,
                            [*messages, {"role": "user", "content": "Шаги закончились. Опиши текущее состояние и что удалось сделать."}],
                            None,
                            thinking,
                        )
                    )
                    final_text = completion.choices[0].message.content or final_text
                except Exception as exc:
                    final_text = f"{final_text} (доп. запрос к модели не удался: {exc})"

            if not final_text:
                final_text = choice_message_content(messages)

    return steps, final_text, prompt_tokens


def choice_message_content(messages: list[dict[str, Any]]) -> str:
    """Последний текстовый ответ ассистента (на случай пустого final-сообщения)."""
    for message in reversed(messages):
        if message.get("role") == "assistant" and message.get("content"):
            return str(message["content"])
    return ""


# --- отчёт ---------------------------------------------------------------------
def render_report(
    scenario: str,
    model: str,
    device_id: str,
    steps: list[StepRecord],
    final_text: str,
    prompt_tokens: int,
    elapsed_s: float,
) -> str:
    ok_count = sum(1 for step in steps if step.ok)
    tool_seconds = sum(step.duration_s for step in steps)
    lines: list[str] = [
        "# Отчёт QA-агента (adb-mcp)",
        "",
        f"- Сценарий: **{scenario}**",
        f"- Модель: `{model}`",
        f"- Устройство: `{device_id or 'auto'}`",
        f"- Шагов выполнено: {len(steps)} (успешных: {ok_count})",
        f"- Время: {elapsed_s:.1f} с, из них {tool_seconds:.1f} с — тулзы на устройстве, "
        f"{max(0.0, elapsed_s - tool_seconds):.1f} с — LLM и зазоры",
        f"- Токенов промпта (суммарно по запросам): {prompt_tokens}",
        f"- Создан: {datetime.now().isoformat(timespec='seconds')}",
        "",
        "## Шаги",
        "",
        "| # | Тулз | Аргументы | Итог |",
        "|---|------|-----------|------|",
    ]
    for step in steps:
        args = json.dumps(step.arguments, ensure_ascii=False)
        args = args if len(args) <= 90 else args[:87] + "…"
        status = "ok" if step.ok else f"**{step.error_code}**"
        summary = (step.summary or "").replace("|", "\\|")
        summary = summary if len(summary) <= 160 else summary[:157] + "…"
        lines.append(f"| {step.index} | `{step.name}` | `{args}` | {status}: {summary} |")

    errors = [step for step in steps if not step.ok]
    lines.append("")
    lines.append("## Ошибки и подсказки")
    lines.append("")
    if errors:
        for step in errors:
            lines.append(f"- шаг {step.index} `{step.name}` → `{step.error_code}`: {step.error_hint}")
    else:
        lines.append("- ошибок не было")

    trees = [step for step in steps if step.ui_tree_excerpt]
    if trees:
        lines += ["", "## Последнее сжатое UI-дерево", "", "```text", trees[-1].ui_tree_excerpt, "```"]

    shots = [step.screenshot_path for step in steps if step.screenshot_path]
    if shots:
        lines += ["", "## Скриншоты", ""]
        lines += [f"- `{path}`" for path in shots]

    lines += ["", "## Вывод агента", "", final_text.strip() or "(пусто)", ""]
    return "\n".join(lines)


# --- CLI -----------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="QA-агент: LLM + adb-mcp тулзы")
    parser.add_argument("--scenario", required=True, help="Текст задачи на естественном языке")
    parser.add_argument("--device", default=os.environ.get("ADB_MCP_DEVICE", ""), help="serial устройства (пусто — выбрать самому агенту)")
    parser.add_argument("--max-steps", type=int, default=15, help="лимит шагов агента (по умолчанию 15)")
    parser.add_argument("--model", default=os.environ.get("MODEL", DEFAULT_MODEL))
    parser.add_argument("--base-url", default=os.environ.get("BASE_URL") or os.environ.get("OPENAI_BASE_URL"))
    parser.add_argument("--api-key", default=os.environ.get("API_KEY") or os.environ.get("OPENAI_API_KEY"))
    parser.add_argument("--out", default="qa_report.md", help="куда писать Markdown-отчёт")
    parser.add_argument(
        "--server-arg",
        action="append",
        default=[],
        help="дополнительный аргумент adb-mcp, например --server-arg=--allowed-packages=com.android.*",
    )
    parser.add_argument("--no-screenshots", action="store_true", help="не сохранять JPEG-скриншоты")
    parser.add_argument(
        "--thinking",
        choices=("off", "on"),
        default="off",
        help="размышления модели: off (по умолчанию) — заметно быстрее, on — обычный reasoning-режим",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="печать хода в stderr")
    return parser


def use_utf8_streams() -> None:
    """Windows-консоль по умолчанию в cp866: русские строки и «→» в неё не влезают."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    use_utf8_streams()
    args = build_parser().parse_args(argv)
    report_path = Path(args.out)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    screenshot_dir = None if args.no_screenshots else report_path.parent / (report_path.stem + "_screenshots")

    started = time.perf_counter()
    steps, final_text, prompt_tokens = asyncio.run(
        run_agent(
            args.scenario,
            device_id=args.device,
            max_steps=args.max_steps,
            model=args.model,
            base_url=args.base_url,
            api_key=args.api_key,
            server_args=args.server_arg,
            screenshot_dir=screenshot_dir,
            verbose=args.verbose,
            thinking=args.thinking,
        )
    )
    elapsed = time.perf_counter() - started

    report = render_report(args.scenario, args.model, args.device, steps, final_text, prompt_tokens, elapsed)
    report_path.write_text(report, encoding="utf-8")
    print(f"отчёт: {report_path} (шагов: {len(steps)}, успешных: {sum(1 for s in steps if s.ok)})")
    if screenshot_dir is not None and any(step.screenshot_path for step in steps):
        print(f"скриншоты: {screenshot_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
