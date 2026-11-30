"""Асинхронная обёртка над ``adb``.

Безопасность: команды формируются только как списки аргументов
(``asyncio.create_subprocess_exec``), ``shell=True`` не используется, произвольных
команд от LLM нет — доступны только параметризованные операции.

Надёжность: таймаут на каждый вызов (по умолчанию 10 сек), кап объёма вывода,
единый класс структурированных ошибок :class:`AdbError` с ``code``/``message``/``hint``
— сервер никогда не роняется с traceback.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
import uuid
from asyncio import create_subprocess_exec
from asyncio import subprocess as asyncio_subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field

from .config import Settings

logger = logging.getLogger("adb_mcp")

_CHUNK = 65536
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
REMOTE_DUMP_PATH = "/sdcard/adb_mcp_window_dump.xml"
REMOTE_SHOT_PATH = "/sdcard/adb_mcp_screencap.png"
_DEVICES_CACHE_TTL = 2.0
#: Размеры экрана перечитываются каждые N секунд: после поворота устройства width/height
#: меняются местами, а по ним валидируются тапы и отбрасываются офскрин-узлы дампа.
_SCREEN_CACHE_TTL = 10.0
#: Кап вывода ``dumpsys display --short``: строка с активным viewport'ом находится в начале.
_DISPLAY_DUMP_LIMIT = 60_000
#: Сколько строк максимум считать одним блоком крэша в crash-буфере.
CRASH_BLOCK_MAX_LINES = 25

#: Разрешённые символы для ``input text`` (shell-метасимволы запрещены полностью).
_INPUT_TEXT_ALLOWED = re.compile(r"^[A-Za-z0-9 .,:;#@%()+_\-=/]+$")
MAX_INPUT_TEXT_LEN = 200

#: Клавиши, доступные тулзу ``press_key``.
KEYCODES: dict[str, str] = {
    "HOME": "KEYCODE_HOME",
    "BACK": "KEYCODE_BACK",
    "ENTER": "KEYCODE_ENTER",
    "RECENTS": "KEYCODE_APP_SWITCH",
    "POWER": "KEYCODE_POWER",
    "MENU": "KEYCODE_MENU",
    "TAB": "KEYCODE_TAB",
    "DELETE": "KEYCODE_DEL",
    "VOLUME_UP": "KEYCODE_VOLUME_UP",
    "VOLUME_DOWN": "KEYCODE_VOLUME_DOWN",
}

LOG_LEVELS = ("V", "D", "I", "W", "E", "F", "*")


class ErrorCode:
    """Стабильные коды ошибок — их читает LLM и может скорректировать действие."""

    ADB_NOT_FOUND = "adb_not_found"
    SPAWN_FAILED = "spawn_failed"
    TIMEOUT = "timeout"
    NO_DEVICES = "no_devices"
    AMBIGUOUS_DEVICE = "ambiguous_device"
    DEVICE_NOT_FOUND = "device_not_found"
    DEVICE_OFFLINE = "device_offline"
    DEVICE_UNAUTHORIZED = "device_unauthorized"
    DEVICE_NOT_READY = "device_not_ready"
    PERMISSION_DENIED = "permission_denied"
    COMMAND_FAILED = "command_failed"
    SHELL_EXCEPTION = "shell_exception"
    UI_DUMP_FAILED = "ui_dump_failed"
    SCREENSHOT_FAILED = "screenshot_failed"
    UNSUPPORTED_INPUT = "unsupported_input"
    INPUT_FAILED = "input_failed"
    INVALID_ARGS = "invalid_args"
    PACKAGE_NOT_ALLOWED = "package_not_allowed"
    PACKAGE_NOT_INSTALLED = "package_not_installed"
    NOT_RUNNING = "not_running"
    PARSE_FAILED = "parse_failed"
    STALE_ELEMENT = "stale_element"
    ELEMENT_NOT_FOUND = "element_not_found"
    LAUNCH_FAILED = "launch_failed"


_ERROR_RULES: tuple[tuple[str, str, str], ...] = (
    (
        r"device unauthorized",
        ErrorCode.DEVICE_UNAUTHORIZED,
        "Примите диалог «Allow USB debugging» на экране устройства и повторите вызов.",
    ),
    (
        r"device offline",
        ErrorCode.DEVICE_OFFLINE,
        "Устройство в состоянии offline: переподключите USB либо выполните "
        "'adb kill-server' и 'adb start-server'.",
    ),
    (
        r"(device not found|no devices/emulators found|no emulators found|device '.*?' not found)",
        ErrorCode.DEVICE_NOT_FOUND,
        "Вызовите list_devices() и передайте serial из списка в device_id.",
    ),
    (
        r"can't find service",
        ErrorCode.DEVICE_NOT_READY,
        "Система устройства ещё загружается: дождитесь sys.boot_completed=1 "
        "(после холодного старта эмулятора это 30-90 секунд).",
    ),
    (
        r"(could not get idle state|null root node|uiautomator dump failed|error: could not)",
        ErrorCode.UI_DUMP_FAILED,
        "UI-дамп недоступен: экран защищён (FLAG_SECURE), идёт анимация или нет "
        "фокусируемого окна — повторите вызов через 1-2 секунды.",
    ),
    (
        r"(inject_events|permission denial|securityexception|operation not permitted|permission denied)",
        ErrorCode.PERMISSION_DENIED,
        "Устройство запрещает инжект событий: на MIUI/HyperOS нужен отдельный "
        "переключатель «Отладка по USB (Настройки безопасности)» / USB debugging "
        "(Security settings) и переподключение USB; на эмуляторе этого ограничения нет.",
    ),
    (
        r"exception occurred while executing",
        ErrorCode.SHELL_EXCEPTION,
        "Команда упала на стороне устройства: убедитесь, что целевой элемент/"
        "поле существуют (сделайте get_ui_tree заново).",
    ),
)


class AdbError(Exception):
    """Единый класс структурированных ошибок adb-слоя."""

    def __init__(
        self,
        code: str,
        message: str,
        hint: str = "",
        details: dict[str, object] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.hint = hint
        self.details = details or {}
        super().__init__(str(self))

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"code": self.code, "message": self.message}
        if self.hint:
            payload["hint"] = self.hint
        if self.details:
            payload["details"] = self.details
        return payload

    def __str__(self) -> str:  # pragma: no cover - удобочитаемость в логах
        parts = [f"{self.code}: {self.message}"]
        if self.hint:
            parts.append(f"hint: {self.hint}")
        return " | ".join(parts)


@dataclass(slots=True)
class AdbResult:
    """Результат одной adb-команды с обрезанным выводом."""

    exit_code: int
    stdout: bytes = b""
    stderr: bytes = b""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    command: tuple[str, ...] = ()

    @property
    def text(self) -> str:
        return self.stdout.decode("utf-8", "replace")

    @property
    def error_text(self) -> str:
        return self.stderr.decode("utf-8", "replace")

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


@dataclass(slots=True)
class Device:
    serial: str
    state: str
    model: str = ""
    product: str = ""
    transport_id: str = ""

    @property
    def is_ready(self) -> bool:
        return self.state == "device"


@dataclass(slots=True)
class ScreenInfo:
    """Размеры экрана в **текущей ориентации**: после поворота width/height меняются местами."""

    width: int
    height: int
    density: int = 0
    #: Ориентация viewport'а: 0 — портрет, 1/3 — ландшафт, 2 — обратный портрет.
    rotation: int = 0
    #: Физический (натуральный) размер из ``wm size``; равен width/height в портрете.
    natural_width: int = 0
    natural_height: int = 0


@dataclass(slots=True)
class LogcatReport:
    package: str
    pid: int
    level: str
    entries: list[str] = field(default_factory=list)
    crash_entries: list[str] = field(default_factory=list)
    fatal_found: bool = False
    truncated: bool = False


@dataclass(slots=True)
class AppMetrics:
    package: str
    total_pss_mb: float
    activity: str | None = None
    foreground: bool = False
    native_heap_mb: float | None = None
    dalvik_heap_mb: float | None = None
    pid: int | None = None


@dataclass(slots=True)
class LaunchResult:
    package: str
    component: str | None
    method: str


# --- парсинг (module-level, чтобы тестировать без subprocess) ----------------
def parse_devices(text: str) -> list[Device]:
    """``adb devices -l`` → список Device."""
    devices: list[Device] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("*") or line.startswith("List of devices"):
            continue
        parts = line.split()
        serial = parts[0]
        state = parts[1] if len(parts) > 1 else "unknown"
        model = _token_value(parts, "model") or ""
        product = _token_value(parts, "product") or ""
        transport_id = _token_value(parts, "transport_id") or ""
        devices.append(
            Device(serial=serial, state=state, model=model, product=product, transport_id=transport_id)
        )
    return devices


def _token_value(parts: Sequence[str], key: str) -> str | None:
    prefix = f"{key}:"
    for part in parts:
        if part.startswith(prefix):
            return part[len(prefix) :]
    return None


#: Viewport из ``dumpsys display --short``: ``DisplayViewport{… orientation=1, logicalFrame=Rect(0, 0 - 2400, 1080) …}``.
_VIEWPORT_RE = re.compile(
    r"DisplayViewport\{[^{}]*?orientation=(\d)[^{}]*?logicalFrame=Rect\(\s*\d+,\s*\d+\s*-\s*(\d+),\s*(\d+)\s*\)"
)


def parse_viewport(display_text: str) -> tuple[int, int, int] | None:
    """``(width, height, rotation)`` текущего **повёрнутого** экрана из ``dumpsys display``.

    ``wm size`` всегда отдаёт физический размер панели и про поворот молчит, поэтому
    размеры для тапов и офскрин-фильтрации берём из viewport'а: в ландшафте там
    ``logicalFrame=Rect(0, 0 - 2400, 1080)``. Если дисплеев несколько, берём тот,
    что помечен ``isActive=true`` (иначе — первый описанный).
    """
    candidates: list[tuple[int, int, int, int]] = []
    for match in _VIEWPORT_RE.finditer(display_text or ""):
        rotation, width, height = (int(match.group(index)) for index in (1, 2, 3))
        if width <= 0 or height <= 0:
            continue
        candidates.append((1 if "isActive=true" in match.group(0) else 0, width, height, rotation))
    if not candidates:
        return None
    _active, width, height, rotation = max(candidates, key=lambda item: item[0])
    return width, height, rotation


def parse_screen_size(size_text: str, density_text: str, display_text: str = "") -> ScreenInfo:
    """``wm size`` / ``wm density`` / ``dumpsys display --short`` → ScreenInfo.

    Размер берётся из viewport'а (он учитывает поворот экрана); ``wm size`` остаётся
    фолбэком, когда ``dumpsys display`` недоступен или не парсится. Override-строки
    ``wm size`` также учитываются (last match).
    """

    def last_size(raw: str) -> tuple[int, int] | None:
        found: tuple[int, int] | None = None
        for match in re.finditer(r"(\d+)x(\d+)", raw):
            found = (int(match.group(1)), int(match.group(2)))
        return found

    def last_int(raw: str) -> int:
        values = re.findall(r"(\d+)", raw)
        return int(values[-1]) if values else 0

    natural = last_size(size_text)
    if not natural:
        raise AdbError(
            ErrorCode.PARSE_FAILED,
            f"не удалось разобрать размер экрана: {size_text.strip()!r}",
            "Проверьте вывод 'adb shell wm size' на устройстве.",
        )
    viewport = parse_viewport(display_text)
    if viewport is None:
        return ScreenInfo(
            width=natural[0],
            height=natural[1],
            density=last_int(density_text),
            natural_width=natural[0],
            natural_height=natural[1],
        )
    width, height, rotation = viewport
    return ScreenInfo(
        width=width,
        height=height,
        density=last_int(density_text),
        rotation=rotation,
        natural_width=natural[0],
        natural_height=natural[1],
    )


def parse_total_pss_mb(text: str) -> float | None:
    """Первый KB-столбец строки итога ``dumpsys meminfo`` → МБ.

    Предпочитаем ``TOTAL PSS:`` из блока App Summary (он учитывает своп),
    фолбэк — строка ``TOTAL`` основной таблицы.
    """
    match = re.search(r"TOTAL PSS:?\s+([\d,]+)", text)
    if match is None:
        match = re.search(r"^\s*TOTAL\s+([\d,]+)", text, re.MULTILINE)
    if match is None:
        return None
    return round(int(match.group(1).replace(",", "")) / 1024.0, 1)


def parse_heap_mb(text: str, label: str) -> float | None:
    """Первый (Pss Total) KB-столбец строки ``<label>`` таблицы meminfo → МБ."""
    match = re.search(rf"^\s*{re.escape(label)}\s+([\d,]+)", text, re.MULTILINE)
    if match is None:
        return None
    return round(int(match.group(1).replace(",", "")) / 1024.0, 1)


def parse_resumed_activity(text: str) -> str | None:
    """``topResumedActivity`` (Android 12+) → ``mResumedActivity`` (старые версии)."""
    for anchor in ("topResumedActivity", "mResumedActivity", "topActivity"):
        for line in text.splitlines():
            if anchor in line:
                match = re.search(r"([A-Za-z][\w.]+/[\w.$]+)", line)
                if match:
                    return match.group(1)
    return None


def parse_current_focus(text: str) -> str | None:
    for line in text.splitlines():
        if "mCurrentFocus" in line or "mFocusedApp" in line:
            match = re.search(r"([A-Za-z][\w.]+/[\w.$]+)", line)
            if match:
                return match.group(1)
    return None


def parse_installed(text: str, package: str) -> bool:
    """Вывод ``cmd package list packages <pkg>`` → установлен ли пакет.

    Реальный формат строк на API 34: ``package:<имя>``. Суффикс ``installed``
    встречается в некоторых сборках/старых adb — оба варианта поддерживаются.
    Совпадение только по полному имени: ``com.a.b`` не засчитывается как ``com.a``.
    """
    wanted = f"package:{package}"
    for line in text.splitlines():
        line = line.strip()
        if line == wanted or line == f"{wanted} installed":
            return True
    return False


def parse_packages(text: str) -> list[str]:
    """Вывод ``cmd package list packages`` → список имён пакетов (без дубликатов).

    Поддерживаются оба ходовых формата строк: ``package:com.example.app`` и
    ``package:com.example.app installed``. Строки, не похожие на пакет, отбрасываются:
    список пакетов уходит в веб-UI, где из него делают кнопки, поэтому мусор там не нужен.
    """
    names: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("package:"):
            continue
        name = line[len("package:") :].strip()
        if name.endswith(" installed"):
            name = name[: -len(" installed")].strip()
        if not name or name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


def split_crash_blocks(text: str, package: str) -> list[str]:
    """Блоки ``FATAL EXCEPTION`` / ``ANR`` из crash-буфера, относящиеся к пакету.

    Блок заканчивается следующим ``FATAL EXCEPTION``/``ANR`` или капом в
    ``CRASH_BLOCK_MAX_LINES`` строк. После капа поиск **продолжается**: иначе один
    длинный крэш чужого приложения в начале буфера лишал бы нас крэшей нашего пакета
    ниже по логу.
    """
    lines = [line for line in text.splitlines() if line.strip()]
    blocks: list[str] = []
    current: list[str] = []
    for line in lines:
        if "FATAL EXCEPTION" in line or "ANR in" in line:
            if current:
                blocks.append("\n".join(current))
            current = [line]
            continue
        if current:
            current.append(line)
            if len(current) >= CRASH_BLOCK_MAX_LINES:
                blocks.append("\n".join(current) + "\n… (блок обрезан по лимиту строк)")
                current = []
    if current:
        blocks.append("\n".join(current))
    return [block for block in blocks if package in block]


def normalize_log_level(level: str) -> str:
    cleaned = (level or "E").strip().upper()
    if cleaned not in LOG_LEVELS:
        raise AdbError(
            ErrorCode.INVALID_ARGS,
            f"неподдерживаемый уровень logcat: {level!r}",
            f"Допустимые значения: {', '.join(LOG_LEVELS)}",
        )
    return cleaned


def sanitize_input_text(text: str) -> str:
    """Валидация и экранирование текста для ``adb shell input text``.

    Пробелы кодируются как ``%s`` (так требует ``input text``), остальные
    символы проходят whitelist-фильтр: shell-метасимволы (``; & | < > $ ( ) * ?`)
    и кавычки запрещены, а сам токен дополнительно оборачивается в одинарные
    кавычки на стороне устройства.
    """
    if text is None:
        raise AdbError(ErrorCode.INVALID_ARGS, "text не может быть None")
    cleaned = str(text)
    if not cleaned.strip():
        raise AdbError(ErrorCode.INVALID_ARGS, "text пустой")
    if len(cleaned) > MAX_INPUT_TEXT_LEN:
        raise AdbError(
            ErrorCode.INVALID_ARGS,
            f"text длиннее {MAX_INPUT_TEXT_LEN} символов ({len(cleaned)})",
            "Разбейте ввод на несколько вызовов input_text.",
        )
    if not _INPUT_TEXT_ALLOWED.match(cleaned):
        bad = sorted({ch for ch in cleaned if not _INPUT_TEXT_ALLOWED.match(ch)})
        ascii_hint = any(ord(ch) > 127 for ch in cleaned)
        hint = (
            "adb 'input text' не поддерживает не-ASCII (кириллица, эмодзи и т.п.). "
            "Введите транслитерацию или используйте press_key/тапы по элементам."
            if ascii_hint
            else "Разрешённые символы: латиница, цифры, пробел и "
            ".,:;#@%()+_-=/ . Спецсимволы shell запрещены."
        )
        raise AdbError(
            ErrorCode.UNSUPPORTED_INPUT,
            f"символы не допускаются вводе: {', '.join(repr(ch) for ch in bad[:8])}",
            hint,
            {"rejected": bad},
        )
    return cleaned.replace(" ", "%s")


def classify_adb_error(
    stderr: str,
    *,
    context: str,
    fallback_code: str = ErrorCode.COMMAND_FAILED,
) -> AdbError:
    """Маппит stderr adb в структурированную ошибку с подсказкой."""
    text = (stderr or "").strip()
    lowered = text.lower()
    for pattern, code, hint in _ERROR_RULES:
        if re.search(pattern, lowered):
            return AdbError(code, f"{context}: {_shorten(text)}", hint, {"stderr": _shorten(text)})
    return AdbError(
        fallback_code,
        f"{context}: {_shorten(text) or 'пустой stderr'}",
        "Проверьте device_id и состояние устройства через list_devices().",
        {"stderr": _shorten(text)},
    )


def _shorten(value: str, limit: int = 300) -> str:
    value = " ".join((value or "").split())
    return value if len(value) <= limit else value[:limit] + "…"


#: Сообщения, которые при exit_code=0 всё равно означают, что команда не удалась.
_FATAL_STDERR_RE = re.compile(
    r"(error|exception|fail(?:ed|ure)?|denied|denial|not found|no such|inaccessible|refused|abort|invalid|inject|unauthorized|offline)"
)
#: Строки, которые Android печатает в stderr как предупреждение при успешной команде.
_BENIGN_STDERR_RE = re.compile(r"^(warning|warn|note|info)\b", re.IGNORECASE)


def _is_fatal_stderr(text: str) -> bool:
    """Отличает настоящую ошибку от безобидного ворнинга в stderr при ``exit_code == 0``.

    Приоритет: известные adb-ошибки (``_ERROR_RULES``) → ошибка; если каждая строка
    похожа на предупреждение → не ошибка; дальше только явные маркеры провала.
    """
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return False
    lowered = "\n".join(lines).lower()
    if any(re.search(pattern, lowered) for pattern, _, _ in _ERROR_RULES):
        return True
    if all(_BENIGN_STDERR_RE.match(line) for line in lines):
        return False
    return bool(_FATAL_STDERR_RE.search(lowered))


class AdbClient:
    """Асинхронный клиент adb: только параметризованные вызовы."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._devices: tuple[float, list[Device]] | None = None
        self._screens: dict[str, tuple[float, ScreenInfo]] = {}

    # --- низкоуровневый ход ---------------------------------------------------
    def _command_prefix(self) -> str:
        try:
            return str(self.settings.resolved_adb())
        except FileNotFoundError as exc:
            raise AdbError(
                ErrorCode.ADB_NOT_FOUND,
                "adb не найден в PATH",
                "Установите Android platform-tools или укажите --adb-path / "
                "ADB_MCP_ADB_PATH.",
            ) from exc

    async def _drain(
        self, stream: asyncio_subprocess.StreamReader, limit: int | None
    ) -> tuple[bytes, bool, int]:
        buf = bytearray()
        total = 0
        while True:
            chunk = await stream.read(_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if limit is None or len(buf) < limit:
                buf.extend(chunk)
        if limit is not None and total > limit:
            return bytes(buf[:limit]), True, total
        return bytes(buf), False, total

    async def execute(
        self,
        args: Sequence[str],
        *,
        device: str | None = None,
        timeout: float | None = None,
        limit: int | None = None,
    ) -> AdbResult:
        """Выполняет adb-команду. ``args`` — только список аргументов."""
        cmd = [self._command_prefix()]
        if device:
            cmd += ["-s", device]
        cmd += [str(arg) for arg in args]
        timeout = self.settings.default_timeout if timeout is None else timeout
        if limit is None:
            limit = self.settings.max_output_bytes

        try:
            proc = await create_subprocess_exec(
                *cmd,
                stdout=asyncio_subprocess.PIPE,
                stderr=asyncio_subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise AdbError(
                ErrorCode.ADB_NOT_FOUND,
                f"не удалось запустить adb: {cmd[0]}",
                "Установите platform-tools или укажите --adb-path.",
            ) from exc
        except OSError as exc:
            raise AdbError(
                ErrorCode.SPAWN_FAILED,
                f"не удалось запустить {cmd[0]}: {exc}",
                "Проверьте --adb-path и права на запуск бинаря.",
            ) from exc

        reader = asyncio.gather(
            self._drain(proc.stdout, limit),
            self._drain(proc.stderr, limit),
        )
        try:
            (stdout, out_trunc, _), (stderr, err_trunc, _) = await asyncio.wait_for(reader, timeout)
        except TimeoutError as exc:
            with contextlib.suppress(Exception):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), 2.0)
            with contextlib.suppress(Exception):
                reader.cancel()
            raise AdbError(
                ErrorCode.TIMEOUT,
                f"adb-команда не завершилась за {timeout:.1f} сек: {_shorten(' '.join(cmd[1:]), 160)}",
                "Увеличьте --timeout, повторите вызов или проверьте, не зависло ли устройство.",
            ) from exc

        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), 5.0)

        return AdbResult(
            exit_code=proc.returncode if proc.returncode is not None else -1,
            stdout=stdout,
            stderr=stderr,
            stdout_truncated=out_trunc,
            stderr_truncated=err_trunc,
            command=tuple(cmd),
        )

    async def shell(
        self,
        device: str,
        tokens: Sequence[str],
        *,
        timeout: float | None = None,
        limit: int | None = None,
        context: str = "shell-команда",
    ) -> AdbResult:
        """``adb -s <serial> shell <токены...>`` — токены передаются отдельными аргументами."""
        result = await self.execute(["shell", *[str(t) for t in tokens]], device=device, timeout=timeout, limit=limit)
        if not result.ok:
            raise classify_adb_error(result.error_text, context=context)
        warning = result.error_text.strip()
        if warning:
            # Часть команд Android пишет в stderr при exit_code=0 (warnings uiautomator/am/SELinux).
            # Валить из-за этого команду нельзя: она выполнена. Но игнорировать их тоже нельзя —
            # их видно в логах, а откровенно фатальные сообщения (см. _is_fatal_stderr) остаются ошибкой.
            if _is_fatal_stderr(warning):
                raise classify_adb_error(warning, context=context)
            logger.warning("%s: предупреждение в stderr (exit 0): %s", context, _shorten(warning, 200))
        return result

    async def exec_out(
        self,
        device: str,
        tokens: Sequence[str],
        *,
        timeout: float | None = None,
        limit: int | None = None,
        context: str = "exec-out",
    ) -> AdbResult:
        result = await self.execute(
            ["exec-out", *[str(t) for t in tokens]], device=device, timeout=timeout, limit=limit
        )
        if not result.ok:
            raise classify_adb_error(result.error_text, context=context)
        return result

    async def run_text(self, args: Sequence[str], *, timeout: float | None = None) -> AdbResult:
        """Команда adb без привязки к устройству (``adb devices`` и т.п.)."""
        return await self.execute(list(args), timeout=timeout)

    # --- устройства ------------------------------------------------------------
    async def list_devices(self, *, refresh: bool = False) -> list[Device]:
        now = time.monotonic()
        if not refresh and self._devices and now - self._devices[0] < _DEVICES_CACHE_TTL:
            return self._devices[1]
        result = await self.run_text(["devices", "-l"])
        if not result.ok:
            raise classify_adb_error(result.error_text, context="adb devices")
        devices = parse_devices(result.text)
        self._devices = (now, devices)
        return devices

    async def resolve_device(self, device_id: str | None) -> Device:
        """Проверяет device_id и возвращает готовое устройство (или структурированную ошибку)."""
        devices = await self.list_devices()
        if not devices:
            raise AdbError(
                ErrorCode.NO_DEVICES,
                "нет подключённых устройств",
                "Подключите устройство по USB (и разрешите USB debugging) либо запустите "
                "эмулятор: android emulator start --headless <AVD>, затем adb devices -l.",
            )
        wanted = (device_id or "").strip()
        if not wanted:
            ready = [d for d in devices if d.is_ready]
            if len(ready) == 1:
                return ready[0]
            raise AdbError(
                ErrorCode.AMBIGUOUS_DEVICE,
                f"подключено {len(devices)} устройств, device_id не указан",
                "Передайте device_id: " + ", ".join(f"{d.serial} ({d.state})" for d in devices),
                {"devices": [d.serial for d in devices]},
            )

        for device in devices:
            if device.serial == wanted:
                if device.state == "device":
                    return device
                if device.state == "unauthorized":
                    raise AdbError(
                        ErrorCode.DEVICE_UNAUTHORIZED,
                        f"устройство {device.serial} не авторизовано",
                        "Примите диалог «Allow USB debugging» на экране устройства.",
                    )
                if device.state == "offline":
                    raise AdbError(
                        ErrorCode.DEVICE_OFFLINE,
                        f"устройство {device.serial} в состоянии offline",
                        "Переподключите USB либо выполните 'adb kill-server' и 'adb start-server'.",
                    )
                raise AdbError(
                    ErrorCode.DEVICE_NOT_READY,
                    f"устройство {device.serial} в состоянии {device.state}",
                    "Дождитесь загрузки устройства и повторите вызов.",
                )
        raise AdbError(
            ErrorCode.DEVICE_NOT_FOUND,
            f"устройство {wanted!r} не найдено",
            "Доступные устройства: " + ", ".join(f"{d.serial} ({d.state})" for d in devices),
            {"available": [d.serial for d in devices]},
        )

    async def get_screen(self, device_id: str | None, *, refresh: bool = False) -> tuple[Device, ScreenInfo]:
        """Размеры экрана с кэшем TTL ``_SCREEN_CACHE_TTL``.

        Координаты возвращаются в **текущей ориентации**: ``adb shell wm size`` всегда отдаёт
        физический размер панели и про поворот молчит, поэтому активный viewport читаем из
        ``dumpsys display``. По этим размерам валидируются тапы и отсекаются офскрин-узлы
        UI-дампа, а после поворота экрана они меняются местами.
        """
        device = await self.resolve_device(device_id)
        cached = self._screens.get(device.serial)
        if cached is not None and not refresh and time.monotonic() - cached[0] < _SCREEN_CACHE_TTL:
            return device, cached[1]

        serial = device.serial
        size, density, viewport = await asyncio.gather(
            self.shell(serial, ["wm", "size"], context="wm size"),
            self.shell(serial, ["wm", "density"], context="wm density"),
            self._viewport_text(serial),
        )
        try:
            info = parse_screen_size(size.text, density.text, viewport)
        except AdbError as exc:
            if exc.code == ErrorCode.DEVICE_NOT_READY:
                raise
            raise AdbError(
                ErrorCode.PARSE_FAILED,
                f"не удалось разобрать размер экрана: {exc.message}",
                "Проверьте 'adb shell wm size' вручную.",
            ) from exc
        self._screens[serial] = (time.monotonic(), info)
        return device, info

    async def _viewport_text(self, serial: str) -> str:
        """``dumpsys display --short`` для текущего viewport'а; пустая строка, если данных нет."""
        try:
            result = await self.shell(
                serial,
                ["dumpsys", "display", "--short"],
                timeout=self.settings.default_timeout,
                limit=_DISPLAY_DUMP_LIMIT,
                context="dumpsys display",
            )
        except AdbError as exc:
            logger.warning("dumpsys display недоступен (%s): полагаемся на 'wm size'", exc.code)
            return ""
        return result.text

    async def _screen_for_actions(self, device_id: str | None, points: Sequence[tuple[int, int]]) -> ScreenInfo:
        """Экран для тапа/свайпа: если точка вышла за границы — размеры перечитываются один раз.

        Это спасает от повернутого экрана: законный тап в landscape не отклоняется
        из-за устаревшего кэша portrait-размеров.
        """
        _device, screen = await self.get_screen(device_id)
        try:
            for x, y in points:
                _validate_point(x, y, screen)
        except AdbError as exc:
            if exc.code != ErrorCode.INVALID_ARGS:
                raise
            _device, screen = await self.get_screen(device_id, refresh=True)
            for x, y in points:
                _validate_point(x, y, screen)
        return screen

    # --- UI --------------------------------------------------------------------
    async def dump_ui(self, device_id: str | None) -> tuple[Device, str]:
        """Сырой XML дамп UI: сначала ``/dev/tty``, затем фолбэк на файл в /sdcard."""
        device = await self.resolve_device(device_id)
        timeout = self.settings.ui_timeout
        limit = self.settings.ui_max_bytes

        first: AdbResult | None = None
        try:
            first = await self.exec_out(
                device.serial,
                ["uiautomator", "dump", "/dev/tty"],
                timeout=timeout,
                limit=limit,
                context="uiautomator dump /dev/tty",
            )
        except AdbError as exc:
            if not _is_recoverable(exc):
                raise
            first = None

        if first is not None and "<hierarchy" in first.text:
            return device, first.text

        last_error: AdbError | None = None
        remote_dump = _scoped_remote_path(REMOTE_DUMP_PATH, device.serial)
        try:
            file_dump = await self.shell(
                device.serial,
                ["uiautomator", "dump", remote_dump],
                timeout=timeout,
                context="uiautomator dump (fallback в файл)",
            )
        except AdbError as exc:
            if not _is_recoverable(exc):
                raise
            last_error = exc
            file_dump = None

        if file_dump is not None:
            raw = await self.exec_out(
                device.serial,
                ["cat", remote_dump],
                timeout=timeout,
                limit=limit,
                context="cat window dump",
            )
            with contextlib.suppress(Exception):
                await self.execute(
                    ["shell", "rm", "-f", remote_dump],
                    device=device.serial,
                    timeout=5.0,
                    limit=1024,
                )
            if "<hierarchy" in raw.text:
                return device, raw.text

        message = "uiautomator dump вернул пустой или некорректный XML"
        if first is not None:
            message += f"; stdout: {_shorten(first.text, 160)!r}"
        hint = (
            "Экран может быть защищён FLAG_SECURE (банки, DRM) либо окно не в фокусе. "
            "Вернитесь на обычный экран (press_key HOME) и повторите get_ui_tree."
        )
        raise AdbError(ErrorCode.UI_DUMP_FAILED, message, hint, {"last_error": last_error.code if last_error else None})

    async def screencap(self, device_id: str | None) -> tuple[Device, bytes]:
        """PNG со скриншотом: основной путь ``exec-out screencap -p`` (бинарь целой проверен)."""
        device = await self.resolve_device(device_id)
        limit = self.settings.binary_max_bytes
        try:
            result = await self.exec_out(
                device.serial,
                ["screencap", "-p"],
                timeout=self.settings.ui_timeout,
                limit=limit,
                context="screencap -p",
            )
            data = result.stdout
        except AdbError as exc:
            if not _is_recoverable(exc):
                raise
            data = b""

        if _looks_like_png(data):
            return device, data

        # Фолбэк: снять на устройство, забрать через pull, удалить с устройства.
        # Имена уникальны на каждый вызов: параллельные скриншоты разных устройств (или двух
        # запросов одного устройства по SSE) не должны перезаписывать друг друга.
        remote_shot = _scoped_remote_path(REMOTE_SHOT_PATH, device.serial)
        try:
            await self.shell(
                device.serial,
                ["screencap", "-p", remote_shot],
                timeout=self.settings.ui_timeout,
                context="screencap в файл",
            )
            work_dir = self.settings.work_dir
            work_dir.mkdir(parents=True, exist_ok=True)
            local = work_dir / f"screencap_fallback_{_temp_suffix(device.serial)}.png"
            pull = await self.execute(
                ["pull", remote_shot, str(local)],
                device=device.serial,
                timeout=self.settings.ui_timeout,
                limit=4096,
            )
            data = local.read_bytes() if local.exists() else b""
            with contextlib.suppress(Exception):
                await self.execute(["shell", "rm", "-f", remote_shot], device=device.serial, timeout=5.0, limit=1024)
            with contextlib.suppress(Exception):
                local.unlink()
            if not pull.ok and not _looks_like_png(data):
                raise AdbError(
                    ErrorCode.SCREENSHOT_FAILED,
                    f"adb pull не удался: {_shorten(pull.text or pull.error_text, 200)}",
                    "Проверьте доступность shared storage на устройстве.",
                )
        except AdbError as exc:
            if exc.code in {ErrorCode.SCREENSHOT_FAILED, ErrorCode.TIMEOUT}:
                raise
            raise AdbError(
                ErrorCode.SCREENSHOT_FAILED,
                f"не удалось получить скриншот: {exc.message}",
                exc.hint or "Проверьте, что экран разблокирован и не защищён FLAG_SECURE.",
            ) from exc

        if not _looks_like_png(data):
            raise AdbError(
                ErrorCode.SCREENSHOT_FAILED,
                "скриншот повреждён: вывод screencap не похож на PNG",
                "Экран, вероятно, защищён FLAG_SECURE — скриншоты таких окон запрещены системой.",
            )
        return device, data

    # --- взаимодействия --------------------------------------------------------
    async def tap(self, device_id: str | None, x: int, y: int) -> Device:
        device = await self.resolve_device(device_id)
        await self._screen_for_actions(device.serial, [(x, y)])
        await self.shell(device.serial, ["input", "tap", int(x), int(y)], context="input tap")
        return device

    async def swipe(
        self,
        device_id: str | None,
        start_x: int,
        start_y: int,
        end_x: int,
        end_y: int,
        duration_ms: int = 300,
    ) -> Device:
        device = await self.resolve_device(device_id)
        await self._screen_for_actions(device.serial, [(start_x, start_y), (end_x, end_y)])
        duration = max(50, min(int(duration_ms), 5000))
        await self.shell(
            device.serial,
            ["input", "swipe", int(start_x), int(start_y), int(end_x), int(end_y), duration],
            context="input swipe",
        )
        return device

    async def press_key(self, device_id: str | None, key: str) -> Device:
        device = await self.resolve_device(device_id)
        key_name = (key or "").strip().upper()
        keycode = KEYCODES.get(key_name)
        if keycode is None:
            raise AdbError(
                ErrorCode.INVALID_ARGS,
                f"неизвестная клавиша: {key!r}",
                "Допустимые значения: " + ", ".join(sorted(KEYCODES)),
                {"allowed": sorted(KEYCODES)},
            )
        await self.shell(device.serial, ["input", "keyevent", keycode], context="input keyevent")
        return device

    async def input_text(self, device_id: str | None, text: str) -> Device:
        device = await self.resolve_device(device_id)
        payload = sanitize_input_text(text)
        quoted = f"'{payload}'"
        try:
            await self.shell(device.serial, ["input", "text", quoted], context="input text")
        except AdbError as exc:
            if exc.code == ErrorCode.SHELL_EXCEPTION:
                raise AdbError(
                    ErrorCode.INPUT_FAILED,
                    "устройство не приняло текст (нет активного поля ввода)",
                    "Сначала сделайте tap_element по текстовому полю (класс Edit), затем повторите input_text.",
                    exc.details,
                ) from exc
            raise
        return device

    # --- приложения ------------------------------------------------------------
    async def is_installed(self, device: str, package: str) -> bool:
        result = await self.shell(
            device,
            ["cmd", "package", "list", "packages", package],
            context="cmd package list packages",
        )
        return parse_installed(result.text, package)

    async def list_packages(self, device: str, *, third_party_only: bool = False) -> list[str]:
        """Установленные пакеты устройства (``cmd package list packages``).

        Белый список ``--allowed-packages`` здесь **не** применяется: это сырой список
        с устройства. Фильтрация guardrail-ом — обязанность вызывающего слоя
        (веб-студия и MCP-тулзы работают через ``Settings.check_package``).
        """
        tokens = ["cmd", "package", "list", "packages"]
        if third_party_only:
            tokens.append("-3")
        result = await self.shell(
            device,
            tokens,
            context="cmd package list packages",
            timeout=self.settings.default_timeout,
            limit=400_000,
        )
        return parse_packages(result.text)

    async def pidof(self, device: str, package: str) -> int | None:
        result = await self.execute(["shell", "pidof", package], device=device, timeout=8.0, limit=2048)
        for token in result.text.split():
            if token.isdigit():
                return int(token)
        return None

    async def require_installed(self, device_id: str | None, package: str) -> tuple[Device, int]:
        """Гарантия: пакет установлен и запущен; возвращает устройство и PID."""
        device = await self.resolve_device(device_id)
        if not await self.is_installed(device.serial, package):
            raise AdbError(
                ErrorCode.PACKAGE_NOT_INSTALLED,
                f"пакет {package} не установлен на устройстве {device.serial}",
                "Проверьте имя пакета (см. launch_app) или установите APK.",
            )
        pid = await self.pidof(device.serial, package)
        if pid is None:
            raise AdbError(
                ErrorCode.NOT_RUNNING,
                f"пакет {package} сейчас не запущен",
                f"Запустите его через launch_app('{package}') и повторите вызов.",
            )
        return device, pid

    async def launch_app(self, device_id: str | None, package: str) -> LaunchResult:
        device = await self.resolve_device(device_id)
        if not await self.is_installed(device.serial, package):
            raise AdbError(
                ErrorCode.PACKAGE_NOT_INSTALLED,
                f"пакет {package} не установлен на {device.serial}",
                "Убедитесь в имени пакета; список пакетов можно получить через apps (или 'adb shell pm list packages').",
            )
        monkey = await self.execute(
            [
                "shell",
                "monkey",
                "-p",
                package,
                "-c",
                "android.intent.category.LAUNCHER",
                "1",
            ],
            device=device.serial,
            timeout=15.0,
            limit=4096,
        )
        if monkey.ok and "Events injected: 1" in monkey.text:
            return LaunchResult(package=package, component=None, method="monkey")

        resolved = await self.execute(
            ["shell", "cmd", "activity", "resolve-activity", "--brief", package],
            device=device.serial,
            timeout=10.0,
            limit=2048,
        )
        component = _last_component(resolved.text)
        if component is None:
            raise AdbError(
                ErrorCode.LAUNCH_FAILED,
                f"у пакета {package} нет launcher-активности",
                f"monkey: {_shorten(monkey.text or monkey.error_text, 200)}",
            )
        started = await self.execute(
            ["shell", "am", "start", "-n", component],
            device=device.serial,
            timeout=15.0,
            limit=4096,
        )
        if not started.ok or "Error" in started.text:
            raise AdbError(
                ErrorCode.LAUNCH_FAILED,
                f"не удалось запустить {component}: {_shorten(started.text or started.error_text, 200)}",
                "Проверьте, что активность экспортируется, или откройте приложение вручную и повторите.",
            )
        return LaunchResult(package=package, component=component, method="am start")

    async def force_stop_app(self, device_id: str | None, package: str) -> Device:
        device = await self.resolve_device(device_id)
        await self.shell(device.serial, ["am", "force-stop", package], context="am force-stop")
        return device

    async def current_activity(self, device: str) -> str | None:
        activities = await self.execute(
            ["shell", "dumpsys", "activity", "activities"], device=device, timeout=12.0, limit=200_000
        )
        found = parse_resumed_activity(activities.text)
        if found:
            return found
        windows = await self.execute(
            ["shell", "dumpsys", "window", "windows"], device=device, timeout=12.0, limit=120_000
        )
        return parse_current_focus(windows.text)

    # --- диагностика -----------------------------------------------------------
    async def get_logcat(
        self,
        device_id: str | None,
        package: str,
        *,
        level: str = "E",
        lines: int = 50,
    ) -> LogcatReport:
        device, pid = await self.require_installed(device_id, package)
        normalized = normalize_log_level(level)
        max_lines = self.settings.clamp_logcat_lines(lines)

        command = ["logcat", "-d", "-b", "main", f"--pid={pid}", "-v", "brief", f"*:{normalized}"]
        result = await self.execute(
            ["shell", *command], device=device.serial, timeout=self.settings.logcat_timeout, limit=400_000
        )
        used_fallback = False
        if not result.ok:
            used_fallback = True
            result = await self.execute(
                ["shell", "logcat", "-d", "-b", "main", "-v", "brief", f"*:{normalized}"],
                device=device.serial,
                timeout=self.settings.logcat_timeout,
                limit=400_000,
            )
            if not result.ok:
                raise classify_adb_error(result.error_text, context="logcat")

        entries = _clean_logcat(result.text)
        filtered = entries if not used_fallback else [e for e in entries if _entry_belongs_to_package(e, package)]
        truncated = result.stdout_truncated or len(filtered) > max_lines
        selected = filtered[-max_lines:]

        crash_entries: list[str] = []
        crash = await self.execute(
            ["shell", "logcat", "-d", "-b", "crash", "-v", "brief"],
            device=device.serial,
            timeout=self.settings.logcat_timeout,
            limit=200_000,
        )
        if crash.ok:
            crash_entries = split_crash_blocks(crash.text, package)
        fatal_found = any("FATAL EXCEPTION" in entry or "ANR in" in entry for entry in crash_entries) or any(
            "FATAL EXCEPTION" in entry for entry in selected
        )
        return LogcatReport(
            package=package,
            pid=pid,
            level=normalized,
            entries=selected,
            crash_entries=crash_entries[-3:],
            fatal_found=fatal_found,
            truncated=truncated,
        )

    async def get_app_metrics(self, device_id: str | None, package: str) -> AppMetrics:
        device, pid = await self.require_installed(device_id, package)
        meminfo = await self.shell(
            device.serial, ["dumpsys", "meminfo", package], timeout=15.0, limit=300_000, context="dumpsys meminfo"
        )
        if "No process found" in meminfo.text or not meminfo.text.strip():
            raise AdbError(
                ErrorCode.NOT_RUNNING,
                f"dumpsys meminfo не нашёл процесс {package}",
                f"Запустите приложение через launch_app('{package}') и повторите запрос.",
            )
        total_pss = parse_total_pss_mb(meminfo.text)
        if total_pss is None:
            raise AdbError(
                ErrorCode.PARSE_FAILED,
                "не удалось извлечь Total PSS из dumpsys meminfo",
                "Формат meminfo изменился на этой версии Android; запросите 'adb shell dumpsys meminfo' вручную.",
            )
        activity = await self.current_activity(device.serial)
        # topResumedActivity относится к устройству: если приложение ушло на задний
        # план, чужая активность не должна выдаваться за активность пакета.
        foreground = bool(activity and activity.startswith(f"{package}/"))
        return AppMetrics(
            package=package,
            total_pss_mb=total_pss,
            activity=activity if foreground else None,
            foreground=foreground,
            native_heap_mb=parse_heap_mb(meminfo.text, "Native Heap"),
            dalvik_heap_mb=parse_heap_mb(meminfo.text, "Dalvik Heap"),
            pid=pid,
        )

    def invalidate_caches(self) -> None:
        self._devices = None


def _looks_like_png(data: bytes) -> bool:
    return len(data) > 32 and data[:8] == PNG_MAGIC and b"IEND" in data[-32:]


#: Коды, которые можно попробовать обойти другим способом (фолбэк-путь команды).
_RECOVERABLE_CODES = frozenset(
    {
        ErrorCode.UI_DUMP_FAILED,
        ErrorCode.COMMAND_FAILED,
        ErrorCode.SHELL_EXCEPTION,
        ErrorCode.PARSE_FAILED,
        ErrorCode.SCREENSHOT_FAILED,
    }
)


def _is_recoverable(exc: AdbError) -> bool:
    """``True`` для «мягких» ошибок устройства; таймауты и проблемы устройства не обходятся фолбэком."""
    return exc.code in _RECOVERABLE_CODES


def _temp_suffix(serial: str) -> str:
    """Уникальный суффикс временного файла: ``serial_pid_abcdef12``.

    Один сервер параллельно обслуживает несколько устройств и несколько одновременных
    вызовов одного устройства (SSE) — фиксированное имя файла заставило бы вызовы
    перезаписывать друг друга.
    """
    safe = re.sub(r"[^0-9A-Za-z_.-]", "_", serial)[:24] or "dev"
    return f"{safe}_{os.getpid()}_{uuid.uuid4().hex[:8]}"


def _scoped_remote_path(template: str, serial: str) -> str:
    """``/sdcard/adb_mcp_window_dump.xml`` → ``/sdcard/adb_mcp_window_dump_<уникально>.xml``."""
    stem, _, ext = template.rpartition(".")
    return f"{stem}_{_temp_suffix(serial)}.{ext}" if ext else f"{template}_{_temp_suffix(serial)}"


def _validate_point(x: int, y: int, screen: ScreenInfo) -> None:
    for name, value in (("x", x), ("y", y)):
        if not isinstance(value, int):
            raise AdbError(ErrorCode.INVALID_ARGS, f"{name} должен быть целым числом", "Передайте координаты как int.")
    if not (0 <= x <= screen.width and 0 <= y <= screen.height):
        details: dict[str, object] = {"screen": {"width": screen.width, "height": screen.height}}
        hint = "Сделайте get_ui_tree или get_screenshot, чтобы уточнить координаты."
        if screen.rotation % 2 == 1:
            details["rotation_deg"] = screen.rotation * 90
            hint += (
                f" Экран повёрнут: доступная область {screen.width}x{screen.height}, "
                f"а не {screen.natural_width}x{screen.natural_height}."
            )
        raise AdbError(
            ErrorCode.INVALID_ARGS,
            f"координаты ({x}, {y}) вне экрана {screen.width}x{screen.height}",
            hint,
            details,
        )


def _clean_logcat(text: str) -> list[str]:
    entries: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("---------") or stripped.startswith("- - -"):
            continue
        if stripped.startswith("logcat version"):
            continue
        entries.append(stripped)
    return entries


#: Теги в форматах ``logcat -v``: brief (``E/Tag( 1234): msg``), tag (``E/Tag: msg``),
#: space (``E Tag: msg``), threadtime (``11-29 00:06:12.345 4211 4211 E Tag: msg``).
_TAG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^[VDWEIFA]/([^(:/]+)(?:\(\s*\d+\s*\))?\s*:"),
    re.compile(r"^\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}\s+\d+\s+\d+\s+[VDWEIFA]\s+([^:(]+)\s*:"),
    re.compile(r"^[VDWEIFA]\s*\(([^)]*)\)\s*:"),
    re.compile(r"^[VDWEIFA]\s+([^:(]+)\s*:"),
)


def _tag_of(entry: str) -> str:
    """Tag лог-строки в любом из ходовых форматов logcat; ``""`` если формат неизвестен."""
    for pattern in _TAG_PATTERNS:
        match = pattern.match(entry.strip())
        if match:
            return match.group(1).strip()
    return ""


#: Теги, под которыми Android пишет крэши и необработанные исключения любого процесса.
_CRASH_TAGS = frozenset({"AndroidRuntime", "System.err"})


def _entry_belongs_to_package(entry: str, package: str) -> bool:
    """Относится ли строка logcat к пакету (фильтрация фолбэка, когда ``--pid`` не сработал)."""
    tag = _tag_of(entry)
    return (
        package in entry
        or tag == package
        or tag.startswith(f"{package}.")
        or tag in _CRASH_TAGS
    )


def _last_component(text: str) -> str | None:
    for line in reversed([line.strip() for line in text.splitlines() if line.strip()]):
        if re.fullmatch(r"[A-Za-z][\w.]+/[\w.$]+", line):
            return line
    return None
