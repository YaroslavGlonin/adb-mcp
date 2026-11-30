"""FastAPI-приложение веб-студии adb-mcp: REST + SSE поверх тех же ``AdbTools``.

Запуск::

    uv sync --extra web
    uv run adb-mcp-web --host 127.0.0.1 --port 8080 --allowed-packages com.android.settings

Значения по умолчанию: ``127.0.0.1:8080`` — студия не торчит наружу. Все ошибки
возвращаются в том же envelope, что и MCP-тулзы:
``{"ok": false, "error": {"code", "message", "hint", "details"}}``.

API-ключ LLM принимается из окружения (``API_KEY``/``OPENAI_API_KEY``) или из формы в
браузере, и нигде не сохраняется: ``GET /api/config`` отдаёт только ``has_api_key``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from ..adb_client import AdbError, ErrorCode
from ..config import PackageNotAllowedError, Settings, build_settings, validate_package_name
from ..server import TOOLS, AdbTools, _render_jpeg, configure_logging
from .runner import AgentError, RunManager
from .storage import RunStorage, StorageError, validate_run_id

logger = logging.getLogger("adb-mcp-web")

WEB_HOST_DEFAULT = "127.0.0.1"
WEB_PORT_DEFAULT = 8080
DEFAULT_MAX_STEPS = 15
DEFAULT_MODEL = "gpt-4o-mini"
MAX_SCENARIO_CHARS = 4000

STATIC_DIR = Path(__file__).parent / "static"

#: Serial устройства как имя файла кэдра: то, что реально отдаёт ``adb devices``
#: (``emulator-5554``, ``RZ8T1234567``, ``192.168.10.55:5555``), и ничего похожего на путь.
SERIAL_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}(:\d{1,5})?$")

#: HTTP-статусы по кодам ошибок adb-слоя: UI показывает message, статус — для логики.
_ERROR_STATUS: dict[str, int] = {
    ErrorCode.INVALID_ARGS: 400,
    ErrorCode.UNSUPPORTED_INPUT: 400,
    ErrorCode.PACKAGE_NOT_ALLOWED: 403,
    ErrorCode.PERMISSION_DENIED: 403,
    ErrorCode.DEVICE_NOT_FOUND: 404,
    ErrorCode.PACKAGE_NOT_INSTALLED: 404,
    ErrorCode.NO_DEVICES: 409,
    ErrorCode.AMBIGUOUS_DEVICE: 409,
    ErrorCode.STALE_ELEMENT: 409,
    ErrorCode.NOT_RUNNING: 409,
    ErrorCode.DEVICE_OFFLINE: 503,
    ErrorCode.DEVICE_UNAUTHORIZED: 503,
    ErrorCode.DEVICE_NOT_READY: 503,
    ErrorCode.COMMAND_FAILED: 502,
    ErrorCode.SHELL_EXCEPTION: 502,
    ErrorCode.LAUNCH_FAILED: 502,
    ErrorCode.TIMEOUT: 504,
    ErrorCode.ADB_NOT_FOUND: 500,
    ErrorCode.SPAWN_FAILED: 500,
    ErrorCode.UI_DUMP_FAILED: 500,
    ErrorCode.SCREENSHOT_FAILED: 500,
    ErrorCode.PARSE_FAILED: 500,
}


def _payload(exc: BaseException) -> dict[str, Any]:
    """Любое исключение → общий envelope ошибок adb-mcp."""
    if isinstance(exc, AdbError):
        return {"ok": False, "error": exc.to_dict()}
    if isinstance(exc, AgentError):
        return {"ok": False, "error": exc.payload()}
    if isinstance(exc, PackageNotAllowedError):
        return {
            "ok": False,
            "error": {
                "code": ErrorCode.PACKAGE_NOT_ALLOWED,
                "message": str(exc),
                "hint": "добавьте пакет в --allowed-packages / ADB_MCP_ALLOWED_PACKAGES.",
                "details": {"allowed": list(exc.allowed)},
            },
        }
    if isinstance(exc, StorageError):
        code = "not_found" if "не найден" in str(exc) else "invalid_arguments"
        return {
            "ok": False,
            "error": {
                "code": code,
                "message": str(exc),
                "hint": "run_id и имена снимков проверяются сервером: без '..', '/' и абсолютных путей.",
                "details": {},
            },
        }
    if isinstance(exc, ValueError):
        return {
            "ok": False,
            "error": {
                "code": ErrorCode.INVALID_ARGS,
                "message": str(exc),
                "hint": "Проверьте аргументы вызова.",
                "details": {},
            },
        }
    return {
        "ok": False,
        "error": {
            "code": "internal_error",
            "message": f"{type(exc).__name__}: {exc}",
            "hint": "подробности в логе adb-mcp-web (--verbose)",
            "details": {},
        },
    }


def _status_for(exc: BaseException) -> int:
    if isinstance(exc, PackageNotAllowedError):
        return 403
    if isinstance(exc, StorageError):
        return 404 if "не найден" in str(exc) else 400
    if isinstance(exc, (AgentError, ValueError)):
        return 400
    if isinstance(exc, AdbError):
        return _ERROR_STATUS.get(str(exc.code), 500)
    return 500


def _envelope_response(exc: BaseException) -> JSONResponse:
    return JSONResponse(_payload(exc), status_code=_status_for(exc))


def _tool_response(raw: str) -> JSONResponse:
    """Ответ тулза (JSON-строка) → HTTP-ответ с тем же envelope и статусом по коду."""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        # get_ui_tree возвращает текст: оборачиваем, чтобы у UI был один формат
        return JSONResponse({"ok": True, "data": {"text": raw}})
    if not isinstance(payload, dict):
        return JSONResponse({"ok": True, "data": {"value": payload}})
    if payload.get("ok") is False:
        error = payload.get("error") or {}
        code = str(error.get("code", ""))
        if code == ErrorCode.AMBIGUOUS_DEVICE:
            # в браузере нет поля device_id: подсказка про список устройств сверху страницы
            payload = {
                **payload,
                "error": {
                    **error,
                    "hint": "выбери устройство в списке сверху страницы или запусти adb-mcp-web "
                    "с --device <serial>",
                },
            }
        return JSONResponse(payload, status_code=_ERROR_STATUS.get(code, 500))
    return JSONResponse(payload)


class LLMSettings(BaseModel):
    """Конфигурация LLM для прогонов: адрес, модель, ключ — только из env/формы."""

    base_url: str = ""
    model: str = DEFAULT_MODEL
    api_key: str = ""

    def has_key(self) -> bool:
        return bool(self.api_key)


class RunRequest(BaseModel):
    """Тело ``POST /api/runs``. ``api_key`` существует только в этом запросе."""

    scenario: str = Field(min_length=1, max_length=MAX_SCENARIO_CHARS)
    device: str | None = None
    max_steps: int | None = Field(default=None, ge=1, le=60)
    model: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    vision: bool = False


class TapRequest(BaseModel):
    device: str | None = None
    x: int = Field(ge=0, le=20000)
    y: int = Field(ge=0, le=20000)


class TapElementRequest(BaseModel):
    device: str | None = None
    index: int = Field(ge=1, le=1000)


class SwipeRequest(BaseModel):
    device: str | None = None
    start_x: int = Field(ge=0, le=20000)
    start_y: int = Field(ge=0, le=20000)
    end_x: int = Field(ge=0, le=20000)
    end_y: int = Field(ge=0, le=20000)
    duration_ms: int = Field(default=300, ge=50, le=5000)


class KeyRequest(BaseModel):
    device: str | None = None
    key: str = Field(min_length=1, max_length=32)


class TextRequest(BaseModel):
    device: str | None = None
    text: str = Field(min_length=1, max_length=200)


class PackageRequest(BaseModel):
    device: str | None = None
    package_name: str = Field(min_length=1, max_length=200)


def _sse(event: dict[str, Any]) -> str:
    body = json.dumps(event, ensure_ascii=False)
    return f"event: {event.get('type', 'message')}\ndata: {body}\n\n"


def _project_version() -> str:
    try:
        from importlib.metadata import version

        return version("adb-mcp")
    except Exception:  # pragma: no cover - пакет может быть запущен из исходников
        return "0.1.0"


def create_app(
    settings: Settings,
    *,
    tools: AdbTools | None = None,
    llm: LLMSettings | None = None,
    default_device: str | None = None,
    default_max_steps: int = DEFAULT_MAX_STEPS,
) -> FastAPI:
    """Создаёт приложение. ``tools`` и ``llm`` подменяются в тестах."""
    adb_tools = tools or AdbTools(settings)
    storage = RunStorage(settings.work_dir / "runs")
    manager = RunManager(settings, adb_tools, storage)
    llm_config = llm or LLMSettings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        await manager.shutdown()

    app = FastAPI(
        title="adb-mcp web studio",
        version=_project_version(),
        lifespan=lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )
    app.state.settings = settings
    app.state.tools = adb_tools
    app.state.storage = storage
    app.state.manager = manager
    app.state.llm = llm_config
    app.state.default_device = default_device
    app.state.default_max_steps = default_max_steps

    @app.middleware("http")
    async def envelope_errors(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """И 404 от роутера, и необработанное исключение — в том же envelope, что и тулзы."""
        try:
            response = await call_next(request)
        except Exception as exc:
            logger.exception("необработанное исключение в %s %s", request.method, request.url.path)
            return _envelope_response(exc)
        if response.status_code in (404, 405) and response.headers.get("content-type", "").startswith(
            "application/json"
        ):
            detail = "маршрут не найден" if response.status_code == 404 else "метод не поддерживается"
            return JSONResponse(
                {
                    "ok": False,
                    "error": {
                        "code": "not_found" if response.status_code == 404 else "method_not_allowed",
                        "message": detail,
                        "hint": "полный список эндпоинтов: /api/docs",
                        "details": {},
                    },
                },
                status_code=response.status_code,
            )
        return response

    # ---------------------------------------------------------------- errors

    @app.exception_handler(AdbError)
    async def _adb_error_handler(_: Request, exc: AdbError) -> JSONResponse:
        return _envelope_response(exc)

    @app.exception_handler(PackageNotAllowedError)
    async def _guardrail_handler(_: Request, exc: PackageNotAllowedError) -> JSONResponse:
        return _envelope_response(exc)

    @app.exception_handler(StorageError)
    async def _storage_handler(_: Request, exc: StorageError) -> JSONResponse:
        return _envelope_response(exc)

    @app.exception_handler(AgentError)
    async def _agent_handler(_: Request, exc: AgentError) -> JSONResponse:
        return _envelope_response(exc)

    @app.exception_handler(ValueError)
    async def _value_handler(_: Request, exc: ValueError) -> JSONResponse:
        return _envelope_response(exc)

    @app.exception_handler(HTTPException)
    async def _http_handler(_: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse(
            {
                "ok": False,
                "error": {
                    "code": "http_error",
                    "message": str(exc.detail),
                    "hint": "",
                    "details": {},
                },
            },
            status_code=exc.status_code,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            {
                "ok": False,
                "error": {
                    "code": ErrorCode.INVALID_ARGS,
                    "message": "тело запроса не прошло проверку",
                    "hint": "проверьте имена и типы полей",
                    "details": {"errors": exc.errors()},
                },
            },
            status_code=400,
        )

    # ------------------------------------------------------------------ pages

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        page = STATIC_DIR / "index.html"
        if not page.is_file():  # pragma: no cover - статика обязана быть в пакете
            raise HTTPException(status_code=500, detail="static/index.html отсутствует в пакете")
        return HTMLResponse(page.read_text(encoding="utf-8"))

    @app.get("/favicon.ico")
    async def favicon() -> Response:
        return Response(status_code=204)

    # ------------------------------------------------------------------- meta

    @app.get("/api/health")
    async def health() -> JSONResponse:
        data: dict[str, Any] = {
            "version": _project_version(),
            "work_dir": str(settings.work_dir),
            "runs_dir": str(storage.root),
            "adb_ok": False,
            "devices": [],
        }
        try:
            resolved = settings.resolved_adb()
            data["adb_path"] = str(resolved)
        except FileNotFoundError as exc:
            data["adb_error"] = {"code": ErrorCode.ADB_NOT_FOUND, "message": str(exc)}
            return JSONResponse({"ok": True, "data": data})
        try:
            devices = await adb_tools.client.list_devices(refresh=True)
        except AdbError as exc:
            data["adb_error"] = exc.to_dict()
            return JSONResponse({"ok": True, "data": data})
        data["adb_ok"] = True
        data["devices"] = [
            {"serial": item.serial, "state": item.state, "model": item.model, "ready": item.is_ready}
            for item in devices
        ]
        return JSONResponse({"ok": True, "data": data})

    @app.get("/api/config")
    async def config() -> JSONResponse:
        """Конфигурация студии. Значения API-ключа здесь нет — только признак ``has_api_key``."""
        return JSONResponse(
            {
                "ok": True,
                "data": {
                    "host": settings.host,
                    "port": settings.port,
                    "work_dir": str(settings.work_dir),
                    "runs_dir": str(storage.root),
                    "allowed_packages": list(settings.allowed_packages),
                    "guardrail_active": bool(settings.allowed_packages),
                    "ui_max_nodes": settings.ui_max_nodes,
                    "screenshot_max_height": settings.screenshot_max_height,
                    "default_device": app.state.default_device or "",
                    "default_max_steps": app.state.default_max_steps,
                    "model": llm_config.model,
                    "base_url": llm_config.base_url,
                    "has_api_key": llm_config.has_key(),
                    "tools": [name for name, _ in TOOLS],
                },
            }
        )

    @app.get("/api/devices")
    async def devices() -> JSONResponse:
        return _tool_response(await adb_tools.list_devices())

    @app.get("/api/packages")
    async def packages(device: str = "", third_party: bool = True) -> JSONResponse:
        """Список пакетов для кнопок UI. Guardrail: вне белого списка пакеты не показываются."""
        serial = device or app.state.default_device or ""
        resolved = await adb_tools.client.resolve_device(serial)
        names = await adb_tools.client.list_packages(resolved.serial, third_party_only=third_party)
        allowed = [name for name in names if settings.is_package_allowed(name)]
        return JSONResponse(
            {
                "ok": True,
                "data": {
                    "device_id": resolved.serial,
                    "packages": allowed,
                    "hidden_by_guardrail": len(names) - len(allowed),
                    "guardrail_active": bool(settings.allowed_packages),
                },
            }
        )

    # --------------------------------------------------------------- manual UI

    @app.post("/api/actions/tap")
    async def action_tap(body: TapRequest) -> JSONResponse:
        return _tool_response(
            await adb_tools.tap(device_id=body.device or app.state.default_device or "", x=body.x, y=body.y)
        )

    @app.post("/api/actions/tap_element")
    async def action_tap_element(body: TapElementRequest) -> JSONResponse:
        """Тап по #N из последнего ``GET /api/ui`` — тот же кэш элементов, что у MCP-тулза."""
        return _tool_response(
            await adb_tools.tap_element(
                device_id=body.device or app.state.default_device or "", index=body.index
            )
        )

    @app.post("/api/actions/swipe")
    async def action_swipe(body: SwipeRequest) -> JSONResponse:
        return _tool_response(
            await adb_tools.swipe(
                device_id=body.device or app.state.default_device or "",
                start_x=body.start_x,
                start_y=body.start_y,
                end_x=body.end_x,
                end_y=body.end_y,
                duration_ms=body.duration_ms,
            )
        )

    @app.post("/api/actions/key")
    async def action_key(body: KeyRequest) -> JSONResponse:
        return _tool_response(
            await adb_tools.press_key(device_id=body.device or app.state.default_device or "", key=body.key)
        )

    @app.post("/api/actions/text")
    async def action_text(body: TextRequest) -> JSONResponse:
        return _tool_response(
            await adb_tools.input_text(
                device_id=body.device or app.state.default_device or "", text=body.text
            )
        )

    @app.post("/api/actions/launch")
    async def action_launch(body: PackageRequest) -> JSONResponse:
        package = validate_package_name(body.package_name)
        settings.check_package(package)
        return _tool_response(
            await adb_tools.launch_app(
                device_id=body.device or app.state.default_device or "", package_name=package
            )
        )

    @app.post("/api/actions/stop")
    async def action_stop(body: PackageRequest) -> JSONResponse:
        package = validate_package_name(body.package_name)
        settings.check_package(package)
        return _tool_response(
            await adb_tools.force_stop_app(
                device_id=body.device or app.state.default_device or "", package_name=package
            )
        )

    @app.get("/api/ui")
    async def ui_tree(device: str = "", only_interactive: bool = False) -> JSONResponse:
        return _tool_response(
            await adb_tools.get_ui_tree(
                device_id=device or app.state.default_device or "", only_interactive=only_interactive
            )
        )

    @app.post("/api/screen")
    async def screen(device: str = "") -> JSONResponse:
        """Снимает экран и кладёт кадр в ``<work_dir>/web/latest_<device>.jpg`` для ``<img>``."""
        serial = device or app.state.default_device or ""
        resolved, png = await adb_tools.client.screencap(serial)
        height = settings.clamp_screenshot_height(900)
        quality = settings.clamp_screenshot_quality(75)
        jpeg, source_size, output_size = await asyncio.to_thread(_render_jpeg, png, height, quality)
        cache_dir = settings.work_dir / "web"
        cache_dir.mkdir(parents=True, exist_ok=True)
        frame = cache_dir / f"latest_{_cache_name(resolved.serial)}.jpg"
        frame.write_bytes(jpeg)
        return JSONResponse(
            {
                "ok": True,
                "data": {
                    "device_id": resolved.serial,
                    "source_size": list(source_size),
                    "output_size": list(output_size),
                    "jpeg_bytes": len(jpeg),
                    "url": f"/api/screen.jpg?device={resolved.serial}&t={int(frame.stat().st_mtime)}",
                },
            }
        )

    @app.get("/api/screen.jpg")
    async def screen_frame(device: str = "") -> FileResponse:
        serial = device or app.state.default_device or ""
        frame = settings.work_dir / "web" / f"latest_{_cache_name(serial)}.jpg"
        if not frame.is_file():
            raise StorageError(f"кадр экрана для устройства {serial or '(авто)'} ещё не снят")
        return FileResponse(frame, media_type="image/jpeg")

    # ------------------------------------------------------------------- runs

    @app.get("/api/runs")
    async def runs(limit: int = 30) -> JSONResponse:
        return JSONResponse({"ok": True, "data": {"runs": storage.list_runs(limit=min(limit, 100))}})

    @app.post("/api/runs")
    async def start_run(body: RunRequest) -> JSONResponse:
        api_key = (body.api_key or "").strip() or llm_config.api_key
        base_url = (body.base_url or "").strip() or llm_config.base_url
        model = (body.model or "").strip() or llm_config.model
        record = await manager.start(
            scenario=body.scenario,
            device=body.device or app.state.default_device,
            max_steps=body.max_steps or app.state.default_max_steps,
            model=model,
            base_url=base_url,
            api_key=api_key,
            vision=body.vision,
        )
        return JSONResponse({"ok": True, "data": record}, status_code=201)

    @app.get("/api/runs/{run_id}")
    async def run_detail(run_id: str) -> JSONResponse:
        return JSONResponse({"ok": True, "data": storage.load_run(run_id)})

    @app.post("/api/runs/{run_id}/cancel")
    async def cancel_run(run_id: str) -> JSONResponse:
        validate_run_id(run_id)
        return JSONResponse({"ok": True, "data": await manager.cancel(run_id)})

    @app.get("/api/runs/{run_id}/report")
    async def run_report(run_id: str) -> FileResponse:
        path = storage.report_path(run_id)
        if not path.is_file():
            storage.build_report(run_id)
        return FileResponse(path, media_type="text/markdown; charset=utf-8", filename=path.name)

    @app.get("/api/runs/{run_id}/screenshot/{name}")
    async def run_screenshot(run_id: str, name: str) -> FileResponse:
        return FileResponse(storage.screenshot_path(run_id, name), media_type="image/jpeg")

    @app.get("/api/runs/{run_id}/events")
    async def run_events(run_id: str) -> StreamingResponse:
        """SSE-поток прогона: сначала replay записанных шагов, затем живые события."""
        storage.load_run(run_id)  # 404 для неизвестного/некорректного run_id
        queue = manager.subscribe(run_id)

        async def stream() -> AsyncIterator[str]:
            replayed_done = False
            try:
                for event in await manager.replay(run_id):
                    if event.get("type") == "done":
                        replayed_done = True
                    yield _sse(event)
                if queue is None or replayed_done:
                    return
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15)
                    except TimeoutError:
                        yield ": ping\n\n"  # SSE-комментарий: его не должна съедать промежуточная прокладка
                        continue
                    yield _sse(event)
                    if event.get("type") == "done":
                        break
            finally:
                if queue is not None:
                    manager.unsubscribe(run_id, queue)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream; charset=utf-8",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
        )

    return app


def _cache_name(serial: str) -> str:
    """Serial → имя файла кадра экрана. Разрешены только те символы, что отдаёт ``adb devices``.

    Serial не проходит через ``adb -s``, он только попадает в имя файла, поэтому здесь
    ещё строже: без ``/`, ``..``, ``:`` (Windows не любит двоеточие в имени) и прочих
    сюрпризов. Всё, что не похоже на serial, — ошибка, а не тихая подмена имени.
    """
    cleaned = (serial or "").strip()
    if not cleaned:
        return "auto"
    if not SERIAL_RE.fullmatch(cleaned):
        raise StorageError(f"устройство {serial!r} не найдено: некорректный serial")
    return cleaned


def llm_from_env() -> LLMSettings:
    """LLM-конфиг из окружения (в тех же переменных, что использует examples/qa_agent.py)."""
    return LLMSettings(
        base_url=os.environ.get("BASE_URL") or os.environ.get("OPENAI_BASE_URL") or "",
        model=os.environ.get("MODEL") or os.environ.get("OPENAI_MODEL") or DEFAULT_MODEL,
        api_key=os.environ.get("API_KEY") or os.environ.get("OPENAI_API_KEY") or "",
    )


def build_web_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="adb-mcp-web",
        description=(
            "Веб-студия adb-mcp: ручное управление устройством + запуск QA-агента. "
            "MCP-сервер при этом не требуется: тулзы вызываются в том же процессе."
        ),
        epilog=(
            "Здесь --host/--port задают веб-сервер (по умолчанию 127.0.0.1:8080), а не SSE-транспорт MCP. "
            "API-ключ LLM читается только из окружения: API_KEY / OPENAI_API_KEY."
        ),
    )
    parser.add_argument("--host", default=None, help=f"Host веб-студии (default {WEB_HOST_DEFAULT})")
    parser.add_argument("--port", type=int, default=None, help=f"Port веб-студии (default {WEB_PORT_DEFAULT})")
    parser.add_argument("--device", default=None, help="Serial устройства по умолчанию (env ADB_MCP_DEVICE)")
    parser.add_argument("--model", default=None, help=f"Модель LLM (env MODEL, default {DEFAULT_MODEL})")
    parser.add_argument(
        "--base-url",
        default=None,
        help="Адрес OpenAI-совместимого API (env BASE_URL / OPENAI_BASE_URL)",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=DEFAULT_MAX_STEPS,
        help=f"Лимит вызовов тулзов за прогон (default {DEFAULT_MAX_STEPS})",
    )
    return parser


def build_web_options(argv: list[str] | None = None) -> tuple[Settings, LLMSettings, argparse.Namespace]:
    """Собирает Settings (общие флаги adb-mcp) + веб-опции из CLI/env."""
    web_ns, remaining = build_web_arg_parser().parse_known_args(argv)
    settings = build_settings(remaining)

    if web_ns.host:
        settings.host = web_ns.host
    elif not os.environ.get("ADB_MCP_HOST"):
        settings.host = WEB_HOST_DEFAULT
    if web_ns.port:
        settings.port = web_ns.port
    elif not os.environ.get("ADB_MCP_PORT"):
        settings.port = WEB_PORT_DEFAULT

    llm = llm_from_env()
    if web_ns.model:
        llm.model = web_ns.model
    if web_ns.base_url:
        llm.base_url = web_ns.base_url

    device = web_ns.device or os.environ.get("ADB_MCP_DEVICE") or None
    options = argparse.Namespace(
        device=device,
        max_steps=max(1, min(web_ns.max_steps, 60)),
    )
    return settings, llm, options


def main(argv: list[str] | None = None) -> None:
    """Точка входа ``adb-mcp-web`` (нужен ``uv sync --extra web``)."""
    settings, llm, options = build_web_options(argv)
    configure_logging(settings)
    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover - extra web обязан быть установлен
        raise SystemExit(
            "для веб-студии нужны зависимости: uv sync --extra web"
        ) from exc

    app = create_app(
        settings,
        llm=llm,
        default_device=options.device,
        default_max_steps=options.max_steps,
    )
    logger.info(
        "веб-студия adb-mcp: http://%s:%d (allowed_packages=%s, model=%s, api_key=%s)",
        settings.host,
        settings.port,
        settings.allowed_packages or "все пакеты",
        llm.model,
        "задан" if llm.has_key() else "не задан",
    )
    if settings.host not in {"127.0.0.1", "localhost", "::1"}:
        logger.warning(
            "студия слушает %s: доступ к управлению устройством получит любой в сети",
            settings.host,
        )
    uvicorn.run(app, host=settings.host, port=settings.port, log_level=settings.log_level.lower())


if __name__ == "__main__":  # pragma: no cover
    main()
