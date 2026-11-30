"""MCP-сервер adb-mcp: регистрация 12 тулзов (FastMCP в mcp 1.x / MCPServer в 2.x).

Формат ответов: JSON-«конверт» ``{"ok": true, "data": …}`` для успешных вызовов и
``{"ok": false, "error": {"code", "message", "hint"}}`` для ошибок. Исключение —
``get_ui_tree``: он возвращает готовый компактный текст (экономия токенов).
Два «быстрых пути», которые режут число шагов агента вдвое: ``tap_element(query=…)``
сам снимает дамп и тапает найденный элемент, а ``with_ui=true`` у mutating-тулзов
кладёт свежее интерактивное дерево в тот же ответ (отдельный ``get_ui_tree`` не нужен).
Никто из тулзов не поднимает необработанный traceback.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import io
import json
import logging
import sys
from typing import Any, Literal, TextIO

from PIL import Image
from pydantic import BaseModel, Field

from .adb_client import AdbClient, AdbError, AppMetrics, Device, ErrorCode, LogcatReport
from .config import PackageNotAllowedError, Settings, build_settings, validate_package_name
from .ui_pruner import PrunedUi, UiCache, find_nodes, node_label, prune_dump

# FastMCP в mcp 1.x и MCPServer в mcp 2.x — один и тот же API (tool()/run()).
try:  # pragma: no cover - зависит от установленной версии mcp
    from mcp.server.mcpserver import MCPServer as Server

    _SERVER_V2 = True
except ModuleNotFoundError:  # pragma: no cover
    from mcp.server.fastmcp import FastMCP as Server

    _SERVER_V2 = False

logger = logging.getLogger("adb_mcp")


# --- схемы ответов ------------------------------------------------------------
class DeviceModel(BaseModel):
    serial: str
    state: str
    model: str = ""
    product: str = ""
    ready: bool = True


class Meta(BaseModel):
    cache_invalidated: bool = False
    truncated: bool = False
    approx_chars: int = 0


class DevicesData(BaseModel):
    devices: list[DeviceModel] = Field(default_factory=list)


class DevicesResponse(BaseModel):
    ok: Literal[True] = True
    data: DevicesData
    meta: Meta = Field(default_factory=Meta)


class ActionData(BaseModel):
    device_id: str
    action: str
    detail: dict[str, Any] = Field(default_factory=dict)
    #: заполняется только при ``with_ui=true``: свежее интерактивное дерево в том же ответе.
    ui_tree: str = ""


class ActionResponse(BaseModel):
    ok: Literal[True] = True
    data: ActionData
    meta: Meta = Field(default_factory=Meta)


class ScreenshotData(BaseModel):
    device_id: str
    image_base64: str
    media_type: Literal["image/jpeg"] = "image/jpeg"
    source_png_bytes: int
    source_size: tuple[int, int]
    output_size: tuple[int, int]
    jpeg_bytes: int
    base64_chars: int
    saved_path: str | None = None


class ScreenshotResponse(BaseModel):
    ok: Literal[True] = True
    data: ScreenshotData
    meta: Meta = Field(default_factory=Meta)


class LogcatData(BaseModel):
    device_id: str
    package_name: str
    pid: int
    level: str
    fatal_found: bool
    entries: list[str] = Field(default_factory=list)
    crash_blocks: list[str] = Field(default_factory=list)
    total_entries: int = 0


class LogcatResponse(BaseModel):
    ok: Literal[True] = True
    data: LogcatData
    meta: Meta = Field(default_factory=Meta)


class MetricsData(BaseModel):
    device_id: str
    package_name: str
    total_pss_mb: float
    activity: str | None = None
    foreground: bool = False
    native_heap_mb: float | None = None
    dalvik_heap_mb: float | None = None
    pid: int | None = None


class MetricsResponse(BaseModel):
    ok: Literal[True] = True
    data: MetricsData
    meta: Meta = Field(default_factory=Meta)


class ErrorPayload(BaseModel):
    code: str
    message: str
    hint: str = ""
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(BaseModel):
    ok: Literal[False] = False
    error: ErrorPayload


def _dump(model: BaseModel, *, approx_chars: int = 0) -> str:
    payload = model.model_dump(mode="json")
    if approx_chars:
        payload.setdefault("meta", {})["approx_chars"] = approx_chars
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _error(exc: AdbError) -> str:
    return _dump(ErrorResponse(error=ErrorPayload(**exc.to_dict())))


def guarded(func):
    """Превращает любое исключение тулза в структурированный JSON-ответ."""

    @functools.wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> str:
        try:
            return await func(*args, **kwargs)
        except AdbError as exc:
            logger.debug("тулз %s вернул ошибку %s", func.__name__, exc.code)
            return _error(exc)
        except PackageNotAllowedError as exc:
            return _error(
                AdbError(
                    ErrorCode.PACKAGE_NOT_ALLOWED,
                    str(exc),
                    "Работайте с пакетами из белого списка либо добавьте пакет в "
                    "--allowed-packages / ADB_MCP_ALLOWED_PACKAGES.",
                )
            )
        except ValueError as exc:
            return _error(AdbError(ErrorCode.INVALID_ARGS, str(exc), "Проверьте аргументы вызова."))
        except Exception as exc:
            logger.exception("внутренняя ошибка в тулзе %s", func.__name__)
            return _error(
                AdbError(
                    "internal_error",
                    f"{type(exc).__name__}: {exc}",
                    "Повторите вызов; детали в stderr-логе adb-mcp (--verbose).",
                )
            )

    return wrapper


def _device_models(devices: list[Device]) -> list[DeviceModel]:
    return [
        DeviceModel(
            serial=device.serial,
            state=device.state,
            model=device.model,
            product=device.product,
            ready=device.is_ready,
        )
        for device in devices
    ]


def _render_jpeg(png: bytes, max_height: int, quality: int) -> tuple[bytes, tuple[int, int], tuple[int, int]]:
    """PNG → JPEG: ресайз по высоте и кодирование.

    Это CPU-работа на десятки миллисекундов, поэтому вызывается через
    ``asyncio.to_thread``: в SSE-транспорте она не должна блокировать event loop.
    Возвращает ``(jpeg, исходный размер, итоговый размер)``.
    """
    image = Image.open(io.BytesIO(png))
    image.load()
    source_size = (image.width, image.height)
    if image.height > max_height:
        scale = max_height / image.height
        new_size = (max(1, round(image.width * scale)), max_height)
        image = image.resize(new_size, Image.Resampling.LANCZOS)
    else:
        new_size = (image.width, image.height)
    if image.mode != "RGB":
        image = image.convert("RGB")

    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality, optimize=True)
    return buffer.getvalue(), source_size, new_size


class AdbTools:
    """Реализация 12 MCP-тулзов поверх :class:`AdbClient`."""

    def __init__(self, settings: Settings, client: AdbClient | None = None) -> None:
        self.settings = settings
        self.client = client or AdbClient(settings)
        self.cache = UiCache()
        self._shot_counter = 0

    # --- общая часть тулзов, которым нужен свежий дамп --------------------------
    async def _fresh_ui(self, device_id: str, *, only_interactive: bool) -> tuple[Device, PrunedUi]:
        """Свежий дамп + сжатие + обновление кэша индексов.

        Дамп UI и чтение размеров экрана идут параллельно: на реальном телефоне
        ``uiautomator dump`` стоит 2.5-3.5 с, а ``wm size``/``dumpsys display --short``
        — по 0.15 с, и ждать их по очереди смысла нет.
        """
        device = await self.client.resolve_device(device_id)
        (_screen_device, screen), (_dump_device, raw) = await asyncio.gather(
            self.client.get_screen(device.serial, refresh=True),
            self.client.dump_ui(device.serial),
        )
        generation = self.cache.generation(device.serial) + 1
        pruned = prune_dump(
            raw,
            only_interactive=only_interactive,
            max_nodes=self.settings.ui_max_nodes,
            generation=generation,
            screen=(screen.width, screen.height),
            rotation=screen.rotation,
            device_id=device.serial,
        )
        self.cache.store(
            device.serial,
            pruned.nodes,
            screen=(screen.width, screen.height),
            interactive_only=only_interactive,
        )
        return device, pruned

    async def _attach_ui(self, payload: ActionResponse, device: Device, with_ui: bool) -> None:
        """Опция ``with_ui``: свежее интерактивное дерево в ответе того же действия.

        Экономит целый шаг агента: вместо «действие → get_ui_tree → следующий тап»
        модель получает новые индексы сразу и вызывает tap_element немедленно.
        """
        if not with_ui:
            return
        _device, pruned = await self._fresh_ui(device.serial, only_interactive=True)
        payload.data.ui_tree = pruned.text
        payload.meta.approx_chars = len(pruned.text)

    # --- 1 ---------------------------------------------------------------------
    @guarded
    async def list_devices(self) -> str:
        """Список подключённых Android-устройств: serial, state, model.

        Используйте сначала этот тулз, чтобы получить device_id для остальных вызовов.
        Если устройство одно, device_id можно передавать пустым.
        """
        devices = await self.client.list_devices(refresh=True)
        payload = DevicesResponse(data=DevicesData(devices=_device_models(devices)))
        return _dump(payload)

    # --- 2 ---------------------------------------------------------------------
    @guarded
    async def get_ui_tree(self, device_id: str = "", only_interactive: bool = False) -> str:
        """Сжатое UI-дерево текущего экрана с индексами элементов #1…#N.

        Возвращает текст: одна строка = один элемент (класс, текст, resource-id,
        центр ``center=(cx,cy)``, ``bounds``, флаги) плюс строка статистики сжатия.
        Индексы действуют до следующего mutating-тулза: тапайте по ним через
        ``tap_element(device_id, index)``.

        Args:
            device_id: serial устройства (пусто — если устройство одно).
            only_interactive: только кликабельные/скроллируемые элементы и поля ввода.
        """
        device, pruned = await self._fresh_ui(device_id, only_interactive=only_interactive)
        logger.info(
            "get_ui_tree %s: raw=%d B → pruned=%d B (%.1f%%), nodes=%d",
            device.serial,
            pruned.raw_bytes,
            pruned.pruned_bytes,
            pruned.reduction_percent,
            pruned.kept,
        )
        return pruned.text

    # --- 3 ---------------------------------------------------------------------
    @guarded
    async def tap_element(
        self,
        device_id: str = "",
        index: int = 0,
        query: str = "",
        nth: int = 1,
        with_ui: bool = False,
    ) -> str:
        """Тап по элементу: по номеру ``#N`` из последнего get_ui_tree или по тексту.

        ``query`` — быстрый путь «найти и тапнуть» одним вызовом: сервер ищет подстроку
        в тексте/content-desc/resource-id (без учёта регистра) и тапает центр подходящего
        узла. Если свежий дамп уже есть в кэше (был ``get_ui_tree`` или ``with_ui``),
        поиск идёт по нему — тап занимает доли секунды; если кэша нет или совпадений
        не хватает, сервер сам снимает свежий дамп. Это один шаг вместо двух
        (``get_ui_tree`` + тап по индексу) и один короткий ответ вместо большого дерева.
        В ``detail.source`` видно, откуда взялись узлы: ``cached_tree`` или ``fresh_dump``.

        Args:
            device_id: serial устройства.
            index: номер элемента из колонок ``#N`` в get_ui_tree.
            query: подстрока текста, описания или resource-id, например ``"Поиск"``.
            nth: какой по счёту совпавший элемент тапать, если совпадений несколько.
            with_ui: вернуть в этом же ответе свежее интерактивное UI-дерево после тапа.
        """
        if query and index:
            raise AdbError(
                ErrorCode.INVALID_ARGS,
                "укажите либо index (тап по #N из get_ui_tree), либо query (тап по тексту)",
                "Тап по тексту: tap_element(device_id, query=\"Поиск\"). Тап по индексу: tap_element(device_id, index=3).",
            )
        if query:
            position = max(1, int(nth))
            device = await self.client.resolve_device(device_id)
            matches: list = []
            candidates: list = []
            kept = 0
            source = "cached_tree"
            entry = self.cache.entry(device.serial)
            if entry is not None:
                #: свежее дерево уже есть (get_ui_tree или with_ui) — ищем в нём, дамп не нужен
                matches = find_nodes(list(entry.nodes.values()), query)
            if len(matches) < position:
                #: кэша нет, совпадений не хватает или они только в неинтерактивных узлах
                device, pruned = await self._fresh_ui(device_id, only_interactive=False)
                matches = find_nodes(pruned.nodes, query)
                candidates = [node_label(node) for node in pruned.nodes[:12]]
                kept = pruned.kept
                source = "fresh_dump"
            if not matches:
                raise AdbError(
                    ErrorCode.ELEMENT_NOT_FOUND,
                    f"на экране нет элемента, содержащего {query!r}",
                    "Вызовите get_ui_tree и выберите элемент по #N или измените query.",
                    {"query": query, "candidates": candidates, "kept": kept},
                )
            if position > len(matches):
                raise AdbError(
                    ErrorCode.INVALID_ARGS,
                    f"по запросу {query!r} найдено {len(matches)} элементов, а nth={position}",
                    "Уменьшите nth или уточните query.",
                    {"query": query, "matches": len(matches)},
                )
            node = matches[position - 1]
            detail: dict[str, Any] = {
                "query": query,
                "matched_index": node.index,
                "matches": len(matches),
                "source": source,
                "class": node.cls,
                "text": node_label(node),
                "center": [node.cx, node.cy],
            }
        else:
            if index <= 0:
                raise AdbError(
                    ErrorCode.INVALID_ARGS,
                    "index должен быть положительным номером элемента (#1…#N)",
                    "Вызовите get_ui_tree и возьмите номер из колонки #N.",
                )
            device = await self.client.resolve_device(device_id)
            entry = self.cache.entry(device.serial)
            if entry is None:
                raise AdbError(
                    ErrorCode.STALE_ELEMENT,
                    f"для устройства {device.serial} нет свежего UI-дампа",
                    "Вызовите get_ui_tree(device_id) и повторите тап по индексу.",
                )
            node = entry.nodes.get(index)
            if node is None:
                available = sorted(entry.nodes)
                raise AdbError(
                    ErrorCode.STALE_ELEMENT,
                    f"элемент #{index} отсутствует в поколении #{entry.generation} "
                    f"(доступны #{available[0]}…#{available[-1]})"
                    if available
                    else f"элемент #{index} отсутствует в поколении #{entry.generation}, дерево пустое",
                    "Вызовите get_ui_tree заново: после тапов/свайпов/смены экрана индексы меняются.",
                    {"available": available, "generation": entry.generation},
                )
            detail = {
                "index": index,
                "class": node.cls,
                "text": node.text or node.content_desc,
                "center": [node.cx, node.cy],
            }

        device = await self.client.tap(device.serial, node.cx, node.cy)
        self.cache.invalidate(device.serial)
        payload = ActionResponse(
            data=ActionData(device_id=device.serial, action="tap_element", detail=detail),
            meta=Meta(cache_invalidated=True),
        )
        await self._attach_ui(payload, device, with_ui)
        return _dump(payload)

    # --- 4 ---------------------------------------------------------------------
    @guarded
    async def tap(self, device_id: str = "", x: int = 0, y: int = 0, with_ui: bool = False) -> str:
        """Тап по абсолютным координатам экрана.

        Args:
            device_id: serial устройства.
            x: координата X (0…screen_width).
            y: координата Y (0…screen_height).
            with_ui: вернуть в этом же ответе свежее интерактивное UI-дерево (минус один шаг).
        """
        device = await self.client.tap(device_id, x, y)
        self.cache.invalidate(device.serial)
        payload = ActionResponse(
            data=ActionData(device_id=device.serial, action="tap", detail={"x": x, "y": y}),
            meta=Meta(cache_invalidated=True),
        )
        await self._attach_ui(payload, device, with_ui)
        return _dump(payload)

    # --- 5 ---------------------------------------------------------------------
    @guarded
    async def swipe(
        self,
        device_id: str = "",
        start_x: int = 0,
        start_y: int = 0,
        end_x: int = 0,
        end_y: int = 0,
        duration_ms: int = 300,
        with_ui: bool = False,
    ) -> str:
        """Свайп/скролл от (start_x, start_y) к (end_x, end_y).

        Пример скролла списка вниз: start_y больше end_y (палец движется вверх).

        Args:
            device_id: serial устройства.
            start_x: X начала жеста.
            start_y: Y начала жеста.
            end_x: X конца жеста.
            end_y: Y конца жеста.
            duration_ms: длительность жеста, 50…5000 мс.
            with_ui: вернуть в этом же ответе свежее интерактивное UI-дерево после жеста.
        """
        device = await self.client.swipe(device_id, start_x, start_y, end_x, end_y, duration_ms)
        self.cache.invalidate(device.serial)
        payload = ActionResponse(
            data=ActionData(
                device_id=device.serial,
                action="swipe",
                detail={
                    "start": [start_x, start_y],
                    "end": [end_x, end_y],
                    "duration_ms": max(50, min(int(duration_ms), 5000)),
                },
            ),
            meta=Meta(cache_invalidated=True),
        )
        await self._attach_ui(payload, device, with_ui)
        return _dump(payload)

    # --- 6 ---------------------------------------------------------------------
    @guarded
    async def input_text(self, device_id: str = "", text: str = "", with_ui: bool = False) -> str:
        """Ввод текста в активное поле (пробелы и спецсимволы экранируются).

        Текст должен содержать латиницу/цифры и символы `.,:;#@%()+_-=/`.
        Кириллица и emoji не поддерживаются механизмом ``adb shell input text``.
        Быстрый путь к полю: ``tap_element(device_id, query="Поиск")`` без дерева целиком.

        Args:
            device_id: serial устройства.
            text: вводимый текст (до 200 символов).
            with_ui: вернуть в этом же ответе свежее интерактивное UI-дерево (минус один шаг).
        """
        device = await self.client.input_text(device_id, text)
        self.cache.invalidate(device.serial)
        payload = ActionResponse(
            data=ActionData(
                device_id=device.serial,
                action="input_text",
                detail={"chars": len(text)},
            ),
            meta=Meta(cache_invalidated=True),
        )
        await self._attach_ui(payload, device, with_ui)
        return _dump(payload)

    # --- 7 ---------------------------------------------------------------------
    @guarded
    async def press_key(self, device_id: str = "", key: str = "BACK", with_ui: bool = False) -> str:
        """Нажатие системной клавиши: HOME, BACK, ENTER, RECENTS, POWER (а также MENU, TAB, DELETE, VOLUME_UP/DOWN).

        ENTER после ``input_text`` и BACK — самые частые «дешёвые» шаги: с ``with_ui=true``
        экран после клавиши виден сразу, отдельный get_ui_tree не нужен.

        Args:
            device_id: serial устройства.
            key: имя клавиши из списка выше.
            with_ui: вернуть в этом же ответе свежее интерактивное UI-дерево после клавиши.
        """
        device = await self.client.press_key(device_id, key)
        self.cache.invalidate(device.serial)
        payload = ActionResponse(
            data=ActionData(device_id=device.serial, action="press_key", detail={"key": key.upper()}),
            meta=Meta(cache_invalidated=True),
        )
        await self._attach_ui(payload, device, with_ui)
        return _dump(payload)

    # --- 8 ---------------------------------------------------------------------
    @guarded
    async def get_screenshot(
        self, device_id: str = "", max_height: int | None = None, quality: int | None = None
    ) -> str:
        """Скриншот экрана: PNG → ресайз через Pillow → JPEG в base64.

        base64 занимает много контекста (~10^5 символов). Для навигации дешевле
        использовать get_ui_tree; скриншот берите, когда визуальная проверка нужна.

        Args:
            device_id: serial устройства.
            max_height: максимальная высота изображения в пикселях (пропорционально).
                Без аргумента — серверный дефолт --screenshot-max-height.
            quality: JPEG quality 30…95. Без аргумента — серверный --screenshot-quality.
        """
        device, png = await self.client.screencap(device_id)
        max_height = self.settings.clamp_screenshot_height(max_height)
        quality = self.settings.clamp_screenshot_quality(quality)

        jpeg, source_size, new_size = await asyncio.to_thread(_render_jpeg, png, max_height, quality)
        encoded = base64.b64encode(jpeg).decode("ascii")

        saved_path: str | None = None
        if self.settings.save_screenshots:
            work_dir = self.settings.work_dir
            work_dir.mkdir(parents=True, exist_ok=True)
            self._shot_counter += 1
            target = work_dir / f"screenshot_{device.serial}_{self._shot_counter:03d}.jpg"
            target.write_bytes(jpeg)
            saved_path = str(target)

        data = ScreenshotData(
            device_id=device.serial,
            image_base64=encoded,
            source_png_bytes=len(png),
            source_size=source_size,
            output_size=new_size,
            jpeg_bytes=len(jpeg),
            base64_chars=len(encoded),
            saved_path=saved_path,
        )
        payload = ScreenshotResponse(data=data)
        return _dump(payload, approx_chars=len(encoded))

    # --- 9 ---------------------------------------------------------------------
    @guarded
    async def get_logcat(
        self,
        device_id: str = "",
        package_name: str = "",
        level: str = "E",
        lines: int = 50,
    ) -> str:
        """Последние ошибки приложения (logcat по PID пакета) + блоки FATAL EXCEPTION/ANR.

        Системный шум чужих процессов не попадает в ответ: фильтрация по PID пакета.

        Args:
            device_id: serial устройства.
            package_name: имя пакета, например com.example.app.
            level: минимальный уровень V/D/I/W/E/F или * для всех.
            lines: максимум строк (не больше --logcat-max-lines).
        """
        package = validate_package_name(package_name)
        self.settings.check_package(package)
        device = await self.client.resolve_device(device_id)
        report: LogcatReport = await self.client.get_logcat(device.serial, package, level=level, lines=lines)
        data = LogcatData(
            device_id=device.serial,
            package_name=report.package,
            pid=report.pid,
            level=report.level,
            fatal_found=report.fatal_found,
            entries=report.entries,
            crash_blocks=report.crash_entries,
            total_entries=len(report.entries),
        )
        payload = LogcatResponse(data=data, meta=Meta(truncated=report.truncated))
        return _dump(payload)

    # --- 10 --------------------------------------------------------------------
    @guarded
    async def get_app_metrics(self, device_id: str = "", package_name: str = "") -> str:
        """Метрики приложения: Total PSS (МБ) из dumpsys meminfo, кучи и PID.

        ``activity`` заполняется только когда пакет сейчас на переднем плане
        (иначе это активность другого приложения); ``foreground`` говорит об этом явно.

        Args:
            device_id: serial устройства.
            package_name: имя пакета, например com.example.app.
        """
        package = validate_package_name(package_name)
        self.settings.check_package(package)
        device = await self.client.resolve_device(device_id)
        metrics: AppMetrics = await self.client.get_app_metrics(device.serial, package)
        data = MetricsData(
            device_id=device.serial,
            package_name=metrics.package,
            total_pss_mb=metrics.total_pss_mb,
            activity=metrics.activity,
            foreground=metrics.foreground,
            native_heap_mb=metrics.native_heap_mb,
            dalvik_heap_mb=metrics.dalvik_heap_mb,
            pid=metrics.pid,
        )
        return _dump(MetricsResponse(data=data))

    # --- 11 --------------------------------------------------------------------
    @guarded
    async def launch_app(self, device_id: str = "", package_name: str = "", with_ui: bool = False) -> str:
        """Запуск приложения по имени пакета (launcher-активность).

        Args:
            device_id: serial устройства.
            package_name: имя пакета, например com.android.settings.
            with_ui: вернуть в этом же ответе свежее интерактивное UI-дерево запущенного
                приложения — агент сразу видит, куда попал, и не тратит шаг на get_ui_tree.
        """
        package = validate_package_name(package_name)
        self.settings.check_package(package)
        result = await self.client.launch_app(device_id, package)
        device = await self.client.resolve_device(device_id)
        self.cache.invalidate(device.serial)
        activity = await self.client.current_activity(device.serial)
        payload = ActionResponse(
            data=ActionData(
                device_id=device.serial,
                action="launch_app",
                detail={
                    "package_name": result.package,
                    "method": result.method,
                    "component": result.component,
                    "current_activity": activity,
                },
            ),
            meta=Meta(cache_invalidated=True),
        )
        await self._attach_ui(payload, device, with_ui)
        return _dump(payload)

    # --- 12 --------------------------------------------------------------------
    @guarded
    async def force_stop_app(self, device_id: str = "", package_name: str = "") -> str:
        """Принудительная остановка приложения (``am force-stop``).

        Args:
            device_id: serial устройства.
            package_name: имя пакета, например com.android.settings.
        """
        package = validate_package_name(package_name)
        self.settings.check_package(package)
        device = await self.client.force_stop_app(device_id, package)
        self.cache.invalidate(device.serial)
        payload = ActionResponse(
            data=ActionData(
                device_id=device.serial,
                action="force_stop_app",
                detail={"package_name": package},
            ),
            meta=Meta(cache_invalidated=True),
        )
        return _dump(payload)


TOOLS: tuple[tuple[str, str], ...] = (
    ("list_devices", "список устройств (serial, state, model)"),
    ("get_ui_tree", "сжатое UI-дерево с индексами #N"),
    ("tap_element", "тап по индексу #N или по тексту (query)"),
    ("tap", "тап по координатам"),
    ("swipe", "свайп/скролл"),
    ("input_text", "ввод текста в поле"),
    ("press_key", "системные клавиши"),
    ("get_screenshot", "JPEG-скриншот в base64"),
    ("get_logcat", "ошибки приложения + FATAL/ANR"),
    ("get_app_metrics", "Total PSS + текущая активность"),
    ("launch_app", "запуск приложения"),
    ("force_stop_app", "остановка приложения"),
)


def create_server(settings: Settings, tools: AdbTools | None = None) -> tuple[Server, AdbTools]:
    """Создаёт MCP-сервер со всеми 12 тулзами (FastMCP/MCPServer)."""
    adb_tools = tools or AdbTools(settings)
    options: dict[str, Any] = {
        "instructions": (
            "ADB-инструменты для Android. Экономьте шаги и контекст: вместо скриншотов "
            "используйте get_ui_tree; чтобы найти и открыть элемент за один вызов — "
            "tap_element(device_id, query=\"Поиск\"): если свежий дамп уже есть, поиск "
            "идёт по нему без нового дампа; у tap/tap_element/swipe/press_key/"
            "input_text/launch_app есть with_ui=true — свежее интерактивное дерево придёт "
            "в том же ответе, отдельный get_ui_tree не нужен. Тапайте по индексам или по "
            "тексту, а не координатам. После действия без with_ui индексы протухают — "
            "обновите get_ui_tree."
        ),
        "log_level": settings.log_level,
    }
    if not _SERVER_V2:  # mcp 1.x принимает host/port в конструкторе
        options["host"] = settings.host
        options["port"] = settings.port
    app = Server("adb-mcp", **options)
    for name, _ in TOOLS:
        app.tool()(getattr(adb_tools, name))
    return app, adb_tools


def configure_logging(settings: Settings, stream: TextIO | None = None) -> None:
    """Логи в stderr принудительно в UTF-8: иначе в Windows-консоли кириллица ломается."""
    target: TextIO = stream if stream is not None else sys.stderr
    if stream is None and hasattr(target, "reconfigure"):
        target.reconfigure(encoding="utf-8", errors="replace")
    handler = logging.StreamHandler(target)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s adb-mcp: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(getattr(logging, settings.log_level, logging.INFO))


def transport_hint(settings: Settings) -> str:
    """Подсказка в лог: где искать HTTP-адрес MCP-канала и почему stdio в браузере не открывается."""
    if settings.transport == "sse":
        return (
            f"MCP-эндпоинт SSE: http://{settings.host}:{settings.port}/sse — поток для MCP-клиента "
            "(GET /sse, POST /messages/); корень '/' отвечает 404, страницы интерфейса здесь нет: "
            "она у веб-студии (uv run adb-mcp-web, по умолчанию http://127.0.0.1:8080)"
        )
    return (
        "транспорт stdio: HTTP-порт не поднимается (--host/--port не действуют), сервер читает "
        "JSON-RPC со stdin и пишет в stdout; его подключают MCP-клиенты. Страница в браузере — "
        "у веб-студии (uv run adb-mcp-web, по умолчанию http://127.0.0.1:8080), HTTP-канал MCP "
        "— --transport sse"
    )


def main(argv: list[str] | None = None) -> None:
    """Точка входа: ``adb-mcp [--transport stdio|sse]``."""
    settings = build_settings(argv)
    configure_logging(settings)
    app, _ = create_server(settings)
    logger.info(
        "запуск adb-mcp (transport=%s, allowed_packages=%s)",
        settings.transport,
        settings.allowed_packages or "все пакеты",
    )
    logger.info("%s", transport_hint(settings))
    if settings.transport == "sse" and _SERVER_V2:
        app.run(transport="sse", host=settings.host, port=settings.port)
    else:
        app.run(transport=settings.transport)


if __name__ == "__main__":  # pragma: no cover
    main()
