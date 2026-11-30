"""Цикл QA-агента для веб-студии: LLM (OpenAI-совместимый API) + 12 тулзов ``AdbTools``.

Тот же цикл, что в ``examples/qa_agent.py``, но без MCP-канала: веб-слой вызывает
методы ``AdbTools`` напрямую. Это принципиально — и MCP-тулзы, и веб-студия проходят
через один и тот же guardrail (``Settings.check_package``), одни и те же лимиты
вывода и один и тот же envelope ошибок ``{"ok": false, "error": {…}}``.

Схемы тулзов для function-calling строятся из сигнатур и docstring-ов самих методов
(:func:`build_tool_schemas`), поэтому описание тулзов в веб-студии не может разойтись
с тем, что видит MCP-клиент.

Отмена прогона: ``asyncio.CancelledError`` доставляется в ближайшей точке ``await``,
только что начатый HTTP-запрос к LLM или adb-команда дорабатываются до конца.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any

from ..adb_client import AdbError
from ..config import PackageNotAllowedError, Settings
from ..server import TOOLS, AdbTools, _render_jpeg
from .storage import RunStorage, StorageError

#: Тулзы, после которых стоит снять экран — ради живой картинки в UI.
_SCREENSHOT_TOOLS = frozenset(
    {
        "get_ui_tree",
        "get_screenshot",
        "tap",
        "tap_element",
        "swipe",
        "input_text",
        "press_key",
        "launch_app",
        "force_stop_app",
    }
)

#: Аргументы без которых вызов теряет смысл (в сигнатурах у них есть дефолты).
#: ``tap_element`` здесь отсутствует намеренно: он вызывается либо с ``index``,
#: либо с ``query`` (быстрый путь), а отсутствие обоих сервер отвергает сам.
_REQUIRED_ARGS: dict[str, tuple[str, ...]] = {
    "tap": ("x", "y"),
    "swipe": ("start_x", "start_y", "end_x", "end_y"),
    "input_text": ("text",),
    "press_key": ("key",),
    "get_logcat": ("package_name",),
    "get_app_metrics": ("package_name",),
    "launch_app": ("package_name",),
    "force_stop_app": ("package_name",),
}

#: Маркеры, которыми агент объявляет задачу выполненной.
DONE_TOKENS = ("task_complete", "scenario_complete")

_MAX_TOOL_MESSAGE_CHARS = 8000

#: Шаг агента без «размышлений» reasoning-моделей примерно вдвое быстрее
#: (замер на живом телефоне: 1.7 с вместо 3.4 с на один tool-call).
#: По умолчанию reasoning выключен; включить — ``ADB_MCP_LLM_THINKING=on``.
#: Провайдер, который не знает таких kwargs, ловится: прогон продолжается обычным запросом.
ENV_LLM_THINKING = "ADB_MCP_LLM_THINKING"
NO_THINK_EXTRA_BODY: dict[str, Any] = {"chat_template_kwargs": {"thinking": False, "enable_thinking": False}}


def llm_thinking_requested() -> bool:
    """``ADB_MCP_LLM_THINKING=on`` — включить reasoning; пусто/off — работать быстрее."""
    return (os.environ.get(ENV_LLM_THINKING) or "").strip().lower() in {"1", "true", "yes", "on"}


_SYSTEM_PROMPT = """Ты — QA-агент Android, работающий через тулзы adb-mcp.

Порядок работы (каждый вызов тулза стоит секунды — экономь их):
1. Быстрый путь: tap_element(query="Поиск") — сервер сам снимет дамп, найдёт подстроку в
   text/content-desc/resource-id и тапнет центр найденного элемента. Один шаг вместо двух.
   Если свежее дерево уже есть (был get_ui_tree или with_ui) — такой тап стоит доли секунды.
2. У tap/tap_element/swipe/press_key/input_text/launch_app есть with_ui=true: свежее
   интерактивное дерево (номера #N и center=(cx,cy)) придёт в том же ответе — следующий
   тап делай по этим номерам, отдельный get_ui_tree не нужен.
   Ставь with_ui=true только когда следующий шаг выбирается по новому экрану (открылся
   список, диалог, переход): свежее дерево стоит ~3 с дампа. На BACK, swipe по уже
   открытому списку и вводе текста его не ставь — там нужен query-тап, он по свежему
   кэшу занимает доли секунды.
3. get_ui_tree вызывай, только когда экрана ещё не видел; get_screenshot — только когда
   нужна визуальная проверка (base64 дорог).
4. get_logcat / get_app_metrics — чтобы фиксировать падения и утечки памяти.

Правила:
- device_id передавать не нужно, устройство выбрано сервером.
- Все координаты (tap, swipe) — в пикселях экрана устройства. Снимок экрана уменьшен: его
  размер и коэффициент масштабования указаны в подписи к изображению, пересчитывай по ним.
- Индексы #N протухают после действия без with_ui — тогда обнови get_ui_tree.
- input_text принимает только латиницу и цифры; для кириллицы используй press_key.
- Не выдумывай результаты: опирайся только на ответы тулзов.
- При ошибке прочитай поле hint и следуй ему, не повторяй тот же вызов вслепую.
- Перед каждым действием одной строкой объясняй, что и почему делаешь.
- Когда цель достигнута (или дальнейшие шаги бессмысленны) — верни текстовый итог
  без вызова тулзов и последней строкой напиши ровно "task_complete".
"""


def build_system_prompt(scenario: str, settings: Settings, max_steps: int) -> str:
    """Системный промпт: правила + guardrail белого списка + сценарий."""
    guardrail = ""
    if settings.allowed_packages:
        guardrail = (
            "Ограничение разрешённых пакетов: "
            + ", ".join(sorted(settings.allowed_packages))
            + ". Приложения вне этого списка запускать нельзя — вместо этого"
            " сообщите о невозможности выполнить шаг.\n"
        )
    return (
        _SYSTEM_PROMPT
        + guardrail
        + f"\nСценарий:\n{scenario}\n\n"
        + f"Лимит вызовов тулзов за прогон: {max_steps}. После него подведите итог.\n"
    )


class AgentError(RuntimeError):
    """Ошибка уровня агента (LLM, аргументы, отмена)."""

    def __init__(self, code: str, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint or ""

    def payload(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, "hint": self.hint}


def build_tool_schemas(tools: AdbTools) -> list[dict[str, Any]]:
    """Схемы function-calling из сигнатур/docstring методов ``AdbTools``.

    Только те параметры, что реально принимает метод: ``device_id`` скрыт (веб-студия
    сама выбирает устройство), поэтому модель не может указать чужой serial.
    """
    schemas: list[dict[str, Any]] = []
    for name, short_description in TOOLS:
        method = getattr(tools, name)
        signature = inspect.signature(method)
        properties: dict[str, dict[str, Any]] = {}
        required: list[str] = []
        for param_name, param in signature.parameters.items():
            if param_name in {"device_id", "self"} or param.name == "self":
                continue
            schema: dict[str, Any] = {"type": _json_type(param.annotation)}
            if param.default is not inspect.Parameter.empty and param.default is not None:
                schema["default"] = param.default
            properties[param_name] = schema
            if param_name in _REQUIRED_ARGS.get(name, ()):
                required.append(param_name)
        schemas.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": (method.__doc__ or short_description).strip(),
                    "parameters": {
                        "type": "object",
                        "properties": properties,
                        "required": required,
                    },
                },
            }
        )
    return schemas


def build_device_tools(tools: AdbTools) -> set[str]:
    """Имена тулзов, у которых есть параметр ``device_id``.

    ``device_id`` скрыт из схемы (см. :func:`build_tool_schemas`), поэтому serial подставляет
    сервер — иначе при двух подключённых устройствах каждый вызов давал бы ``ambiguous_device``.
    """
    return {
        name
        for name, _ in TOOLS
        if "device_id" in inspect.signature(getattr(tools, name)).parameters
    }


def _json_type(annotation: Any) -> str:
    """Аннотация параметра → тип JSON-схемы (в тулзах adb-mcp только str/int/bool)."""
    text = str(annotation)
    if "bool" in text:
        return "boolean"
    if "int" in text:
        return "integer"
    return "string"


@dataclass
class _Run:
    """Активный прогон: задача цикла, подписчики событий, флаг отмены."""

    run_id: str
    task: asyncio.Task[None] | None = None
    subscribers: list[asyncio.Queue[dict[str, Any]]] = field(default_factory=list)
    cancel_requested: bool = False
    #: reasoning выключен (по умолчанию) — шаг агента быстрее; при отказе провайдера включается обратно
    no_think: bool = True

    def publish(self, event: dict[str, Any]) -> None:
        for queue in list(self.subscribers):
            if queue.full():  # медленный клиент не должен тормозить агента
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:  # pragma: no cover - гонка подписчиков
                    pass
            queue.put_nowait(event)

    @property
    def alive(self) -> bool:
        return self.task is not None and not self.task.done()


class RunManager:
    """Реестр прогонов: запуск цикла агента, отмена, подписка на события, replay."""

    def __init__(self, settings: Settings, tools: AdbTools, storage: RunStorage) -> None:
        self.settings = settings
        self.tools = tools
        self.storage = storage
        self.schemas = build_tool_schemas(tools)
        self._schema_by_name = {item["function"]["name"]: item["function"] for item in self.schemas}
        self._device_tools = build_device_tools(tools)
        self._runs: dict[str, _Run] = {}
        self._max_kept_runs = 30

    # -------------------------------------------------------------- подписка

    def subscribe(self, run_id: str) -> asyncio.Queue[dict[str, Any]] | None:
        """Новая очередь событий или ``None``, если прогона нет в памяти."""
        run = self._runs.get(run_id)
        if run is None:
            return None
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=300)
        run.subscribers.append(queue)
        return queue

    def unsubscribe(self, run_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        run = self._runs.get(run_id)
        if run is not None and queue in run.subscribers:
            run.subscribers.remove(queue)

    def is_active(self, run_id: str) -> bool:
        run = self._runs.get(run_id)
        return bool(run and run.alive)

    async def shutdown(self) -> None:
        """Отменяет все активные прогоны — вызывается при остановке сервера."""
        for run in list(self._runs.values()):
            if run.alive:
                run.cancel_requested = True
                assert run.task is not None
                run.task.cancel()
        tasks = [run.task for run in self._runs.values() if run.task is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _prune_runs(self) -> None:
        """Не более ``_max_kept_runs`` завершённых прогонов в памяти (для SSE-replay)."""
        finished = [
            run_id
            for run_id, run in self._runs.items()
            if not run.alive and not run.subscribers
        ]
        finished.sort(reverse=True)
        for run_id in finished[: max(0, len(finished) - self._max_kept_runs)]:
            self._runs.pop(run_id, None)

    # ---------------------------------------------------------------- запуск

    async def start(
        self,
        *,
        scenario: str,
        device: str | None,
        max_steps: int,
        model: str,
        base_url: str,
        api_key: str,
        vision: bool,
    ) -> dict[str, Any]:
        """Создаёт прогон и запускает цикл агента фоновой задачей.

        API-ключ принимается аргументом и нигде не сохраняется: ни в ``run.json``,
        ни в логах, ни в ответах API.
        """
        scenario = (scenario or "").strip()
        if not scenario:
            raise AgentError("invalid_arguments", "сценарий не может быть пустым")
        max_steps = max(1, min(int(max_steps), 60))
        if not api_key:
            raise AgentError(
                "missing_api_key",
                "API-ключ не задан",
                hint="OPENAI_API_KEY (или API_KEY), либо поле API key в веб-студии",
            )
        if not base_url:
            raise AgentError("missing_base_url", "адрес LLM API не задан", hint="OPENAI_BASE_URL")

        self._prune_runs()
        record = self.storage.create_run(
            scenario=scenario,
            device=device,
            model=model,
            base_url=base_url,
            max_steps=max_steps,
            vision=vision,
        )
        run = _Run(run_id=record["run_id"], no_think=not llm_thinking_requested())
        self._runs[run.run_id] = run
        run.task = asyncio.create_task(
            self._execute(run, record=record, device=device, api_key=api_key, vision=vision),
            name=f"adb-mcp-web-{run.run_id}",
        )
        return self.storage.load_run(run.run_id)

    async def cancel(self, run_id: str) -> dict[str, Any]:
        """Отменяет прогон (уже завершённый остаётся как есть)."""
        record = self.storage.load_run(run_id)
        run = self._runs.get(run_id)
        if run is None or not run.alive:
            if record["state"] in ("queued", "running"):
                record = self.storage.finish_run(
                    run_id,
                    state="cancelled",
                    steps_used=int(record.get("steps_used") or 0),
                    error={"code": "cancelled", "message": "прогон отменён", "hint": ""},
                )
            return record
        run.cancel_requested = True
        assert run.task is not None
        run.task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(run.task), timeout=10)
        except (TimeoutError, asyncio.CancelledError):
            pass
        except Exception:  # pragma: no cover - сбой цикла уже записан в прогон
            pass
        return self.storage.load_run(run_id)

    # ------------------------------------------------------------- выполнение

    async def _execute(
        self,
        run: _Run,
        *,
        record: dict[str, Any],
        device: str | None,
        api_key: str,
        vision: bool,
    ) -> None:
        run_id = run.run_id
        max_steps = int(record["max_steps"])
        self.storage.update_run(run_id, state="running")
        run.publish({"type": "status", "run_id": run_id, "state": "running", "steps_used": 0})
        steps_used = 0
        index = 0
        try:
            try:
                client = await asyncio.to_thread(self._make_client, api_key, str(record["base_url"]))
            except AgentError:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                raise AgentError(
                    "llm_error",
                    f"{type(exc).__name__}: {exc}",
                    hint="проверьте BASE_URL / OPENAI_BASE_URL, API_KEY и MODEL",
                ) from exc
            try:
                resolved = await self.tools.client.resolve_device(device or "")
            except AdbError as exc:
                # устройство выбирает сервер: в веб-UI нет поля device_id, есть список сверху
                hint = exc.hint
                if str(exc.code) == "ambiguous_device":
                    hint = (
                        "выбери устройство в списке сверху страницы или запусти adb-mcp-web "
                        f"с --device <serial> ({exc.hint})"
                    )
                raise AgentError(str(exc.code), exc.message, hint=hint) from exc
            self.storage.update_run(run_id, device=resolved.serial)
            run.publish(
                {"type": "log", "run_id": run_id, "level": "info", "text": f"устройство: {resolved.serial}"}
            )

            messages: list[dict[str, Any]] = [
                {"role": "system", "content": build_system_prompt(str(record["scenario"]), self.settings, max_steps)},
                {"role": "user", "content": "Начни прогон: определи текущий экран и активное приложение."},
            ]
            last_screen_b64: str | None = None
            #: подпись к снимку: он уменьшен, модели нужен коэффициент, чтобы не путать пиксели
            last_screen_caption: str = ""

            while steps_used < max_steps:
                if run.cancel_requested:
                    raise asyncio.CancelledError
                run.publish({"type": "thinking", "run_id": run_id, "step": steps_used + 1})
                message = await self._chat(client, record, messages, run)
                calls = list(getattr(message, "tool_calls", None) or [])
                text = (getattr(message, "content", "") or "").strip()

                if not calls:
                    if text:
                        messages.append({"role": "assistant", "content": text})
                        index += 1
                        step = self.storage.append_step(
                            run_id,
                            {"index": index, "kind": "message", "assistant_text": text},
                        )
                        run.publish({"type": "step", "run_id": run_id, "step": step})
                    completed = any(token in text.lower() for token in DONE_TOKENS)
                    self._finish(
                        run,
                        state="completed",
                        steps_used=steps_used,
                        error=None
                        if completed
                        else {
                            "code": "agent_stalled",
                            "message": "модель не вернула ни вызова тулза, ни маркера task_complete",
                            "hint": f"последний ответ: {text[:200] or '(пусто)'}",
                        },
                    )
                    return

                assistant: dict[str, Any] = {"role": "assistant", "content": text or None}
                assistant["tool_calls"] = [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.function.name,
                            "arguments": call.function.arguments,
                        },
                    }
                    for call in calls
                ]
                messages.append(assistant)

                for call in calls:
                    if steps_used >= max_steps:
                        break
                    steps_used += 1
                    index += 1
                    name = call.function.name
                    try:
                        args = self._sanitize_args(name, call.function.arguments)
                    except AgentError as exc:
                        payload = exc.payload()
                        step = self.storage.append_step(
                            run_id,
                            {
                                "index": index,
                                "kind": "tool",
                                "tool": name,
                                "args": {},
                                "ok": False,
                                "error": payload,
                            },
                        )
                        run.publish({"type": "step", "run_id": run_id, "step": step})
                        messages.append(
                            {"role": "tool", "tool_call_id": call.id, "content": json.dumps({"ok": False, "error": payload}, ensure_ascii=False)}
                        )
                        continue

                    started = time.monotonic()
                    # serial подставляет сервер: device_id скрыт из схемы, модель его не видит
                    call_args = dict(args)
                    if name in self._device_tools:
                        call_args["device_id"] = resolved.serial
                    raw = await self._call_tool(name, call_args)
                    duration_ms = int((time.monotonic() - started) * 1000)
                    parsed = _maybe_json(raw)
                    ok = not (isinstance(parsed, dict) and parsed.get("ok") is False)
                    error = parsed.get("error") if not ok else None
                    summary = parsed.get("data") if ok and isinstance(parsed, dict) else raw
                    if isinstance(summary, dict) and summary.get("ui_tree"):
                        #: ``with_ui``: дерево нужно модели, а не ленте прогона —
                        #: оставляем деталь вызова и начало дерева, остальное отбрасываем.
                        tree = str(summary["ui_tree"])
                        summary = {**summary, "ui_tree": tree[:1200] + ("…" if len(tree) > 1200 else "")}

                    shot_name: str | None = None
                    if name in _SCREENSHOT_TOOLS:
                        shot_name, last_screen_b64, last_screen_caption = await self._capture_screenshot(
                            run_id, index, run, resolved.serial
                        )

                    step = self.storage.append_step(
                        run_id,
                        {
                            "index": index,
                            "kind": "tool",
                            "tool": name,
                            "args": args,
                            "ok": ok,
                            "duration_ms": duration_ms,
                            "summary": summary,
                            "error": error,
                            "screenshot": shot_name,
                        },
                    )
                    run.publish({"type": "step", "run_id": run_id, "step": step})
                    run.publish(
                        {
                            "type": "status",
                            "run_id": run_id,
                            "state": "running",
                            "steps_used": steps_used,
                            "max_steps": max_steps,
                        }
                    )

                    content = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
                    if len(content) > _MAX_TOOL_MESSAGE_CHARS:
                        content = content[: _MAX_TOOL_MESSAGE_CHARS - 12] + "…[урезано]"
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": content})
                    if vision and last_screen_b64:
                        messages.append(
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": f"Снимок экрана после шага {steps_used} ({name}): "
                                        f"{last_screen_caption}",
                                    },
                                    {
                                        "type": "image_url",
                                        "image_url": {"url": f"data:image/jpeg;base64,{last_screen_b64}"},
                                    },
                                ],
                            }
                        )

            self._finish(
                run,
                state="completed",
                steps_used=steps_used,
                error={
                    "code": "step_limit",
                    "message": f"достигнут лимит шагов ({max_steps})",
                    "hint": "сократите сценарий или увеличьте max_steps",
                },
            )
        except asyncio.CancelledError:
            self._finish(
                run,
                state="cancelled",
                steps_used=steps_used,
                error={"code": "cancelled", "message": "прогон отменён", "hint": ""},
            )
            raise
        except (AgentError, AdbError) as exc:
            payload = exc.payload() if isinstance(exc, AgentError) else exc.to_dict()
            self._finish(run, state="failed", steps_used=steps_used, error=payload)
        except StorageError as exc:
            self._finish(
                run,
                state="failed",
                steps_used=steps_used,
                error={"code": "storage_error", "message": str(exc), "hint": ""},
            )
        except Exception as exc:  # pragma: no cover - необработанный сбой цикла
            self._finish(
                run,
                state="failed",
                steps_used=steps_used,
                error={
                    "code": "internal_error",
                    "message": f"{type(exc).__name__}: {exc}",
                    "hint": "подробности в логе adb-mcp-web (--verbose)",
                },
            )

    # ----------------------------------------------------------------- LLM

    def _make_client(self, api_key: str, base_url: str) -> Any:
        try:
            from openai import OpenAI
        except ImportError as exc:  # pragma: no cover - extra web обязан быть установлен
            raise AgentError(
                "missing_dependency",
                "пакет openai не установлен",
                hint="uv sync --extra web",
            ) from exc
        return OpenAI(base_url=base_url, api_key=api_key, timeout=90.0, max_retries=1)

    async def _chat(self, client: Any, record: dict[str, Any], messages: list[dict[str, Any]], run: _Run):
        kwargs: dict[str, Any] = {
            "model": record["model"],
            "messages": messages,
            "tools": self.schemas,
            "tool_choice": "auto",
        }
        if run.no_think:
            kwargs["extra_body"] = dict(NO_THINK_EXTRA_BODY)
        try:
            response = await asyncio.to_thread(client.chat.completions.create, **kwargs)
        except Exception as exc:
            if run.no_think:
                #: Провайдер не знает ``chat_template_kwargs``: откат на обычный запрос.
                run.no_think = False
                kwargs.pop("extra_body", None)
                try:
                    response = await asyncio.to_thread(client.chat.completions.create, **kwargs)
                except Exception as retry_exc:
                    raise AgentError(
                        "llm_error",
                        f"{type(retry_exc).__name__}: {retry_exc}",
                        hint="проверьте OPENAI_BASE_URL, OPENAI_API_KEY и MODEL",
                    ) from retry_exc
            else:
                raise AgentError(
                    "llm_error",
                    f"{type(exc).__name__}: {exc}",
                    hint="проверьте OPENAI_BASE_URL, OPENAI_API_KEY и MODEL",
                ) from exc
        if not getattr(response, "choices", None):
            raise AgentError("llm_error", "LLM вернула пустой ответ", hint="повторите прогон")
        return response.choices[0].message

    # --------------------------------------------------------------- тулзы

    def _sanitize_args(self, name: str, raw_arguments: str) -> dict[str, Any]:
        """Аргументы модели → безопасные аргументы метода: только известные ключи и типы."""
        try:
            args = json.loads(raw_arguments) if raw_arguments else {}
        except json.JSONDecodeError:
            args = {}
        if not isinstance(args, dict):
            args = {}
        spec = self._schema_by_name.get(name)
        if spec is None:
            raise AgentError("unknown_tool", f"тулз {name} не существует")
        properties: dict[str, Any] = spec["parameters"]["properties"]
        cleaned: dict[str, Any] = {}
        for key, value in args.items():
            if key not in properties:
                continue  # модель прислала лишнее — игнорируем, а не передаём в метод
            cleaned[key] = _coerce(key, value, properties[key]["type"])
        for key in spec["parameters"]["required"]:
            if key not in cleaned:
                raise AgentError(
                    "invalid_arguments",
                    f"тулз {name} требует аргумент {key}",
                    hint=f"аргументы вызова: {json.dumps(args, ensure_ascii=False)}",
                )
        if name in {"launch_app", "force_stop_app", "get_logcat", "get_app_metrics"}:
            # guardrail --allowed-packages действует и для агента: вне списка — отказ
            try:
                cleaned["package_name"] = self.settings.check_package(
                    str(cleaned.get("package_name", ""))
                )
            except PackageNotAllowedError as exc:
                raise AgentError(
                    "package_not_allowed",
                    str(exc),
                    hint="работайте пакетами из белого списка или добавьте пакет в --allowed-packages",
                ) from exc
            except ValueError as exc:
                raise AgentError("invalid_arguments", str(exc), hint="ожидается вид com.example.app") from exc
        return cleaned

    async def _call_tool(self, name: str, args: dict[str, Any]) -> str:
        """Вызов метода ``AdbTools``: он уже обёрнут в ``guarded``, исключений не ждём."""
        method = getattr(self.tools, name)
        return await method(**args)

    async def _capture_screenshot(
        self, run_id: str, index: int, run: _Run, device: str
    ) -> tuple[str | None, str | None, str]:
        """Снимает экран после действия: файл для UI + base64 и подпись для контекста модели.

        Подпись обязательна: в модель едет уменьшенный JPEG, и без коэффициента модель
        считает координаты в пикселях превью (тап уходит в левый верхний угол экрана).
        """
        try:
            _device, png = await self.tools.client.screencap(device)
        except AdbError as exc:
            run.publish(
                {
                    "type": "log",
                    "run_id": run_id,
                    "level": "warn",
                    "text": f"снимок экрана недоступен: {exc.message}",
                }
            )
            return None, None, ""
        if not png:
            return None, None, ""
        height = self.settings.clamp_screenshot_height(900)
        quality = self.settings.clamp_screenshot_quality(70)
        try:
            jpeg, source_size, output_size = await asyncio.to_thread(_render_jpeg, png, height, quality)
        except Exception as exc:  # pragma: no cover - Pillow не должен падать на валидном PNG
            run.publish(
                {"type": "log", "run_id": run_id, "level": "warn", "text": f"JPEG: {exc}"}
            )
            return None, None, ""
        name = f"step-{index:02d}.jpg"
        self.storage.save_screenshot(run_id, name, jpeg)
        scale = source_size[0] / output_size[0] if output_size[0] else 1.0
        caption = (
            f"снимок {output_size[0]}x{output_size[1]} px, экран устройства "
            f"{source_size[0]}x{source_size[1]} px: умножай координаты снимка на {scale:.2f}"
        )
        return name, base64.b64encode(jpeg).decode("ascii"), caption

    # -------------------------------------------------------------- завершение

    def _finish(
        self,
        run: _Run,
        *,
        state: str,
        steps_used: int,
        error: dict[str, Any] | None = None,
    ) -> None:
        try:
            # порядок важен: отчёт строится по уже записанному терминальному состоянию,
            # иначе в report.md остаётся «running» и пустая длительность.
            self.storage.finish_run(run.run_id, state=state, steps_used=steps_used, error=error)
            self.storage.build_report(run.run_id)
        except StorageError as exc:  # pragma: no cover - повреждённый прогон
            run.publish({"type": "log", "run_id": run.run_id, "level": "error", "text": str(exc)})
            return
        run.publish(
            {
                "type": "done",
                "run_id": run.run_id,
                "state": state,
                "steps_used": steps_used,
                "error": error,
                "report_url": f"/api/runs/{run.run_id}/report",
            }
        )

    async def replay(self, run_id: str) -> list[dict[str, Any]]:
        """События уже записанного прогона: их получает запоздавший SSE-подписчик."""
        record = self.storage.load_run(run_id)
        events: list[dict[str, Any]] = [
            {
                "type": "status",
                "run_id": run_id,
                "state": record["state"],
                "steps_used": record["steps_used"],
                "max_steps": record["max_steps"],
            }
        ]
        events.extend({"type": "step", "run_id": run_id, "step": step} for step in record["steps"])
        if record["state"] in ("completed", "failed", "cancelled"):
            events.append(
                {
                    "type": "done",
                    "run_id": run_id,
                    "state": record["state"],
                    "steps_used": record["steps_used"],
                    "error": record.get("error"),
                    "report_url": f"/api/runs/{run_id}/report",
                }
            )
        return events


def _maybe_json(text: str) -> dict[str, Any] | None:
    """Ответ тулза → dict, если это JSON (``get_ui_tree`` возвращает обычный текст)."""
    if not isinstance(text, str) or not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _coerce(key: str, value: Any, json_type: str) -> Any:
    """Приводит значение из tool_calls к типу из схемы; невалидное — ошибка вызова."""
    if json_type == "integer":
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise AgentError("invalid_arguments", f"{key} должен быть числом: {value!r}") from exc
    if json_type == "boolean":
        if isinstance(value, str):
            #: модель иногда присылает "false" строкой: bool("false") — это True
            return value.strip().lower() not in {"false", "0", "no", "off", ""}
        return bool(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return "" if value is None else str(value)


__all__ = [
    "DONE_TOKENS",
    "AgentError",
    "RunManager",
    "build_system_prompt",
    "build_tool_schemas",
]
