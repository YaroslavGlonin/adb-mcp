"""Тесты adb-слоя: параметризованные вызовы, таймауты, маппинг ошибок, guardrails.

Устройство не используется: ``asyncio.create_subprocess_exec`` подменяется фейком
из ``conftest.fake_spawn``.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from conftest import PNG_BYTES, FakeProcess

from adb_mcp import adb_client
from adb_mcp.adb_client import (
    CRASH_BLOCK_MAX_LINES,
    AdbClient,
    AdbError,
    ErrorCode,
    _is_fatal_stderr,
    _tag_of,
    classify_adb_error,
    parse_current_focus,
    parse_devices,
    parse_heap_mb,
    parse_installed,
    parse_resumed_activity,
    parse_screen_size,
    parse_total_pss_mb,
    parse_viewport,
    sanitize_input_text,
    split_crash_blocks,
)
from adb_mcp.config import Settings

DEVICES_ONE = (
    "List of devices attached\n"
    "emulator-5554          device product:sdk_gphone64_x86_64 "
    "model:sdk_gphone64_x86_64 device:emu64xa transport_id:1\n\n"
)
DEVICES_TWO = (
    "List of devices attached\n"
    "emulator-5554          device product:sdk_gphone64_x86_64 model:sdk_gphone64_x86_64 transport_id:1\n"
    "RZ8T12345678           device product:raven model:Pixel_6_Pro transport_id:2\n\n"
)


#: Имя подставного adb: относительный путь, чтобы не зависеть от нормализации Path в ОС.
FAKE_ADB = "adb-fake.exe"


def make_client(tmp_path: Path, **overrides) -> AdbClient:
    options: dict[str, object] = {
        "adb_path": Path(FAKE_ADB),
        "default_timeout": 1.0,
        "ui_timeout": 1.0,
        "logcat_timeout": 1.0,
        "max_output_bytes": 12_000,
        "work_dir": tmp_path,
    }
    options.update(overrides)
    return AdbClient(Settings(**options))


def devices_handler(stdout: str = DEVICES_ONE):
    return FakeProcess(stdout=stdout.encode())


# --- параметризованные вызовы -------------------------------------------------
async def test_shell_uses_only_argument_list_with_serial(tmp_path: Path, fake_spawn):
    spawn = fake_spawn(lambda cmd: FakeProcess(stdout=b"OK"))
    client = make_client(tmp_path)

    result = await client.shell("emulator-5554", ["input", "tap", 120, 640])

    assert result.ok
    assert result.text == "OK"
    assert spawn.calls == [[FAKE_ADB, "-s", "emulator-5554", "shell", "input", "tap", "120", "640"]]


async def test_swipe_is_parameterised_and_never_shell_true(tmp_path: Path, fake_spawn):
    spawn = fake_spawn(
        lambda cmd: (
            devices_handler()
            if "devices" in cmd
            else FakeProcess(stdout=b"Physical size: 1080x2400\n")
            if "size" in cmd
            else FakeProcess(stdout=b"Physical density: 420\n")
            if "density" in cmd
            else FakeProcess()
        )
    )
    client = make_client(tmp_path)

    await client.swipe("emulator-5554", 10, 2000, 10, 600, 400)

    command = spawn.calls[-1]
    assert command == [
        FAKE_ADB,
        "-s",
        "emulator-5554",
        "shell",
        "input",
        "swipe",
        "10",
        "2000",
        "10",
        "600",
        "400",
    ]
    assert all(isinstance(part, str) for part in command)
    assert not any(any(char in part for char in ";|&`$") for part in command)


async def test_exec_out_binary_is_not_truncated_by_text_cap(tmp_path: Path, fake_spawn):
    settings_client = make_client(tmp_path, max_output_bytes=100)
    fake_spawn(
        lambda cmd: FakeProcess(stdout=PNG_BYTES)
        if "screencap" in cmd
        else devices_handler()
    )

    _device, data = await settings_client.screencap("emulator-5554")

    assert data == PNG_BYTES


# --- таймауты ------------------------------------------------------------------
async def test_timeout_kills_process_and_reports_hint(tmp_path: Path, fake_spawn):
    spawn = fake_spawn(lambda cmd: FakeProcess(stdout=b"", delay=0.3))
    client = make_client(tmp_path, default_timeout=0.05)

    with pytest.raises(AdbError) as exc_info:
        await client.shell("emulator-5554", ["dumpsys", "window"])

    assert exc_info.value.code == ErrorCode.TIMEOUT
    assert "timeout" in exc_info.value.message or "сек" in exc_info.value.message
    assert "kill-server" in exc_info.value.hint or "--timeout" in exc_info.value.hint
    assert spawn.processes[0].killed is True


async def test_ui_dump_uses_ui_timeout_not_default(tmp_path: Path, fake_spawn):
    calls: list[list[str]] = []

    def handler(cmd):
        calls.append(cmd)
        if "devices" in cmd:
            return devices_handler()
        if "wm" in cmd:
            return FakeProcess(stdout=b"Physical size: 1080x2400\n")
        if "density" in cmd:
            return FakeProcess(stdout=b"Physical density: 420\n")
        return FakeProcess(stdout=b"", delay=0.4)

    fake_spawn(handler)
    client = make_client(tmp_path, default_timeout=5.0, ui_timeout=0.05)

    with pytest.raises(AdbError) as exc_info:
        await client.dump_ui("emulator-5554")

    assert exc_info.value.code == ErrorCode.TIMEOUT


# --- структурированные ошибки --------------------------------------------------
@pytest.mark.parametrize(
    ("stderr", "expected_code", "hint_fragment"),
    [
        (b"adb: device unauthorized.\nThis adb server's $ADB_VENDOR_KEYS is not set", ErrorCode.DEVICE_UNAUTHORIZED, "USB debugging"),
        (b"adb: device offline", ErrorCode.DEVICE_OFFLINE, "kill-server"),
        (b"adb: error: failed to get device for full status: device not found", ErrorCode.DEVICE_NOT_FOUND, "list_devices"),
        (b"cmd: Can't find service: window", ErrorCode.DEVICE_NOT_READY, "boot_completed"),
        (b"ERROR: could not get idle state.", ErrorCode.UI_DUMP_FAILED, "FLAG_SECURE"),
        (b"adb: shell SecurityException: InjectEvents is not allowed", ErrorCode.PERMISSION_DENIED, "USB debugging"),
    ],
)
async def test_stderr_maps_to_structured_error(tmp_path: Path, fake_spawn, stderr, expected_code, hint_fragment):
    fake_spawn(lambda cmd: FakeProcess(stderr=stderr, exit_code=1))
    client = make_client(tmp_path)

    with pytest.raises(AdbError) as exc_info:
        await client.shell("emulator-5554", ["input", "tap", 1, 2])

    error = exc_info.value
    assert error.code == expected_code
    assert hint_fragment.lower() in error.hint.lower()
    assert error.details.get("stderr")


def test_is_fatal_stderr_separates_warnings_from_failures():
    assert _is_fatal_stderr("Warning: Activity not started, intent has been delivered to running top instance") is False
    assert _is_fatal_stderr("WARNING: linker: lib.so has text relocations") is False
    assert _is_fatal_stderr("") is False
    assert _is_fatal_stderr("ERROR: null root node") is True
    assert _is_fatal_stderr("SecurityException: InjectEvents is not allowed") is True
    assert _is_fatal_stderr("avc: denied { search } for uid=2000") is True


async def test_shell_treats_device_warnings_as_success(tmp_path: Path, fake_spawn):
    """exit_code=0 + предупреждение в stderr — команда выполнена, а не провалилась."""

    spawn = fake_spawn(
        lambda cmd: devices_handler()
        if "devices" in cmd
        else FakeProcess(stderr=b"WARNING: classifier data not loaded\n", stdout=b"OK")
    )
    client = make_client(tmp_path)

    result = await client.shell("emulator-5554", ["input", "tap", 10, 20])

    assert result.ok
    assert result.text == "OK"
    assert len(spawn.calls) == 1


async def test_shell_still_fails_on_error_in_stderr_with_zero_exit(tmp_path: Path, fake_spawn):
    fake_spawn(lambda cmd: FakeProcess(stderr=b"Error: injection failed\n", exit_code=0))
    client = make_client(tmp_path)

    with pytest.raises(AdbError) as exc_info:
        await client.shell("emulator-5554", ["input", "tap", 10, 20])

    assert exc_info.value.code in {ErrorCode.COMMAND_FAILED, ErrorCode.PERMISSION_DENIED}


def test_adb_error_payload_shape():
    error = AdbError(ErrorCode.DEVICE_OFFLINE, "устройство offline", "переподключите USB", {"a": 1})
    payload = error.to_dict()
    assert payload == {
        "code": "device_offline",
        "message": "устройство offline",
        "hint": "переподключите USB",
        "details": {"a": 1},
    }
    assert "device_offline" in str(error)


def test_classify_adb_error_generic_fallback():
    error = classify_adb_error("что-то пошло не так", context="wm size")
    assert error.code == ErrorCode.COMMAND_FAILED
    assert "wm size" in error.message
    assert "list_devices" in error.hint


async def test_adb_binary_missing_gives_actionable_error(tmp_path: Path, fake_spawn):
    fake_spawn(lambda cmd: FakeProcess(), error=FileNotFoundError("adb"))
    client = make_client(tmp_path)

    with pytest.raises(AdbError) as exc_info:
        await client.run_text(["devices", "-l"])

    assert exc_info.value.code == ErrorCode.ADB_NOT_FOUND
    assert "adb" in exc_info.value.hint


def test_settings_without_adb_in_path_reports_hint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    client = AdbClient(Settings(adb_path=None))
    with pytest.raises(AdbError) as exc_info:
        client._command_prefix()
    assert exc_info.value.code == ErrorCode.ADB_NOT_FOUND
    assert "ADB_MCP_ADB_PATH" in exc_info.value.hint


# --- кап объёма вывода ---------------------------------------------------------
async def test_output_is_capped_and_marked(tmp_path: Path, fake_spawn):
    fake_spawn(lambda cmd: FakeProcess(stdout=b"x" * 40_000))
    client = make_client(tmp_path, max_output_bytes=1000)

    result = await client.execute(["shell", "dumpsys", "window"], device="emulator-5554")

    assert result.stdout_truncated is True
    assert len(result.stdout) == 1000


# --- устройства ----------------------------------------------------------------
def test_parse_devices_formats():
    devices = parse_devices(DEVICES_TWO)
    assert [d.serial for d in devices] == ["emulator-5554", "RZ8T12345678"]
    assert devices[0].state == "device"
    assert devices[0].model == "sdk_gphone64_x86_64"
    assert devices[1].product == "raven"
    assert all(d.is_ready for d in devices)
    assert parse_devices("* daemon not running; starting now at tcp:5037\n* daemon started successfully\nList of devices attached\n\n") == []


async def test_resolve_device_single_device_when_id_empty(tmp_path: Path, fake_spawn):
    fake_spawn(lambda cmd: devices_handler())
    client = make_client(tmp_path)
    device = await client.resolve_device("")
    assert device.serial == "emulator-5554"


async def test_resolve_device_no_devices(tmp_path: Path, fake_spawn):
    fake_spawn(lambda cmd: FakeProcess(stdout=b"List of devices attached\n\n"))
    client = make_client(tmp_path)
    with pytest.raises(AdbError) as exc_info:
        await client.resolve_device("")
    assert exc_info.value.code == ErrorCode.NO_DEVICES
    assert "emulator" in exc_info.value.hint


async def test_resolve_device_ambiguous(tmp_path: Path, fake_spawn):
    fake_spawn(lambda cmd: FakeProcess(stdout=DEVICES_TWO.encode()))
    client = make_client(tmp_path)
    with pytest.raises(AdbError) as exc_info:
        await client.resolve_device("")
    assert exc_info.value.code == ErrorCode.AMBIGUOUS_DEVICE
    assert "RZ8T12345678" in exc_info.value.hint


async def test_resolve_device_unknown_serial(tmp_path: Path, fake_spawn):
    fake_spawn(lambda cmd: devices_handler())
    client = make_client(tmp_path)
    with pytest.raises(AdbError) as exc_info:
        await client.resolve_device("RZ0000000")
    assert exc_info.value.code == ErrorCode.DEVICE_NOT_FOUND
    assert exc_info.value.details["available"] == ["emulator-5554"]


async def test_resolve_device_unauthorized_state(tmp_path: Path, fake_spawn):
    fake_spawn(
        lambda cmd: FakeProcess(
            stdout=b"List of devices attached\nemulator-5554          unauthorized transport_id:1\n\n"
        )
    )
    client = make_client(tmp_path)
    with pytest.raises(AdbError) as exc_info:
        await client.resolve_device("emulator-5554")
    assert exc_info.value.code == ErrorCode.DEVICE_UNAUTHORIZED


# --- input_text ----------------------------------------------------------------
def test_sanitize_input_text_escapes_spaces():
    assert sanitize_input_text("hello world") == "hello%sworld"
    assert sanitize_input_text("user@example.com") == "user@example.com"


@pytest.mark.parametrize("text", ["привет", "Hello 2026!", "a;b|c&d", "quote'in", "brackets[1]", "star*x", "dollar$1"])
def test_sanitize_input_text_rejects_unsafe(text):
    with pytest.raises(AdbError) as exc_info:
        sanitize_input_text(text)
    assert exc_info.value.code == ErrorCode.UNSUPPORTED_INPUT


def test_sanitize_input_text_non_ascii_hint_mentions_adb_limitation():
    with pytest.raises(AdbError) as exc_info:
        sanitize_input_text("Привет")
    assert "ASCII" in exc_info.value.hint or "кириллиц" in exc_info.value.hint.lower()


def test_sanitize_input_text_length_and_empty():
    with pytest.raises(AdbError) as exc_info:
        sanitize_input_text("a" * 201)
    assert exc_info.value.code == ErrorCode.INVALID_ARGS
    with pytest.raises(AdbError):
        sanitize_input_text("   ")


async def test_input_text_wraps_token_and_maps_shell_exception(tmp_path: Path, fake_spawn):
    spawn = fake_spawn(
        lambda cmd: devices_handler()
        if "devices" in cmd
        else FakeProcess(stderr=b"Exception occurred while executing 'text': java.lang.NullPointerException", exit_code=255)
    )
    client = make_client(tmp_path)

    with pytest.raises(AdbError) as exc_info:
        await client.input_text("emulator-5554", "hello world")

    assert spawn.calls[-1][-1] == "'hello%sworld'"
    assert exc_info.value.code == ErrorCode.INPUT_FAILED
    assert "tap_element" in exc_info.value.hint


# --- парсинг выводных форматов -------------------------------------------------
MEMINFO_SAMPLE = """
Applications Memory Usage (in Kilobytes):
Uptime: 56534 Realtime: 56534

** MEMINFO in pid 987 [com.android.settings] **
                   Pss  Private  Private  SwapPss      Rss     Heap     Heap     Heap
                 Total    Dirty    Clean    Dirty    Total     Size    Alloc     Free
                ------   ------   ------   ------   ------   ------   ------   ------
  Native Heap     7812     7268      532     9045     8772    26080    20557     1451
  Dalvik Heap     3613     3416      172      157     4268     8350     4175     4175
 Dalvik Other     1268     1216       52      254     1460
        Ashmem       12        4        0        0      608
       .so mmap     2196       80      120      130    27728
                ------   ------   ------   ------   ------
         TOTAL    38114     8000      900     9200   133000

App Summary
                       Pss: Private Dirty
                 Total    Dirty    Clean
                ------   ------   ------
        TOTAL PSS:   38378  HEAP SIZE:  28907
"""


def test_parse_total_pss_mb_prefers_app_summary():
    assert parse_total_pss_mb(MEMINFO_SAMPLE) == pytest.approx(37.5, abs=0.1)


def test_parse_total_pss_mb_fallback_on_total_row():
    sample = MEMINFO_SAMPLE.split("App Summary")[0]
    assert parse_total_pss_mb(sample) == pytest.approx(37.2, abs=0.2)


def test_parse_total_pss_mb_returns_none_when_absent():
    assert parse_total_pss_mb("No process found") is None


def test_parse_heap_mb_reads_first_column_of_named_row():
    assert parse_heap_mb(MEMINFO_SAMPLE, "Native Heap") == pytest.approx(7.6, abs=0.1)
    assert parse_heap_mb(MEMINFO_SAMPLE, "Dalvik Heap") == pytest.approx(3.5, abs=0.1)
    assert parse_heap_mb(MEMINFO_SAMPLE, "OpenGL Heap") is None


def test_parse_resumed_activity_modern_and_legacy():
    modern = "    topResumedActivity=ActivityRecord{4c1d625 u0 com.android.settings/.Settings t182}"
    legacy = "    mResumedActivity: ActivityRecord{9f1e0d0 u0 com.example.app/.MainActivity t123}"
    assert parse_resumed_activity(modern) == "com.android.settings/.Settings"
    assert parse_resumed_activity(legacy) == "com.example.app/.MainActivity"
    assert parse_resumed_activity("nothing") is None


def test_parse_current_focus():
    line = "  mCurrentFocus=Window{a1b2c3 u0 com.example.app/com.example.app.MainActivity}"
    assert parse_current_focus(line) == "com.example.app/com.example.app.MainActivity"


def test_parse_installed():
    # реальный вывод `cmd package list packages com.android.settings` на API 34
    real = "package:com.android.settings\npackage:com.android.settings.auto_generated_rro_product__\n"
    assert parse_installed(real, "com.android.settings") is True
    assert parse_installed(real, "com.android.settings.auto_generated_rro_product__") is True
    # префикс не считается установкой
    assert parse_installed(real, "com.android.setting") is False
    # старый/альтернативный формат с суффиксом
    assert parse_installed("package:com.example.app installed\n", "com.example.app") is True
    assert parse_installed("package:com.other not installed\n", "com.example.app") is False
    assert parse_installed("", "com.example.app") is False


CRASH_SAMPLE = """
--------- beginning of crash
E AndroidRuntime: FATAL EXCEPTION: main
E AndroidRuntime: Process: com.example.app, PID: 4211
E AndroidRuntime: java.lang.IllegalStateException: bad state
E AndroidRuntime: 	at com.example.app.MainActivity.onCreate(MainActivity.kt:42)
E AndroidRuntime: FATAL EXCEPTION: main
E AndroidRuntime: Process: com.other.app, PID: 99
E AndroidRuntime: java.lang.NullPointerException
"""


def test_split_crash_blocks_filters_by_package():
    blocks = split_crash_blocks(CRASH_SAMPLE, "com.example.app")
    assert len(blocks) == 1
    assert "IllegalStateException" in blocks[0]
    assert "com.other.app" not in blocks[0]


def test_split_crash_blocks_keeps_looking_after_a_long_foreign_crash():
    """Длинный крэш чужого процесса не должен обрывать поиск крэша нашего пакета ниже по логу."""

    noise = "\n".join(f"E AndroidRuntime: \tat com.other.app.Frame{i}(F.kt:{i})" for i in range(CRASH_BLOCK_MAX_LINES + 5))
    sample = (
        "E AndroidRuntime: FATAL EXCEPTION: main\n"
        "E AndroidRuntime: Process: com.other.app, PID: 99\n"
        f"{noise}\n"
        "E AndroidRuntime: FATAL EXCEPTION: main\n"
        "E AndroidRuntime: Process: com.example.app, PID: 4211\n"
        "E AndroidRuntime: java.lang.NullPointerException: real bug\n"
    )

    blocks = split_crash_blocks(sample, "com.example.app")

    assert len(blocks) == 1
    assert "NullPointerException: real bug" in blocks[0]
    assert "обрезан" not in blocks[0]


def test_split_crash_blocks_marks_truncated_block():
    noise = "\n".join(f"E AndroidRuntime: \tat com.example.app.Frame{i}(F.kt:{i})" for i in range(CRASH_BLOCK_MAX_LINES + 3))
    sample = (
        "E AndroidRuntime: FATAL EXCEPTION: main\n"
        "E AndroidRuntime: Process: com.example.app, PID: 4211\n"
        f"{noise}\n"
    )

    blocks = split_crash_blocks(sample, "com.example.app")

    assert len(blocks) == 1
    assert "обрезан" in blocks[0]


async def test_is_installed_uses_list_packages_subcommand(tmp_path: Path, fake_spawn):
    """На API 34 `cmd package list <pkg>` — ошибка, нужен `cmd package list packages <pkg>`."""
    spawn = fake_spawn(
        lambda cmd: devices_handler()
        if "devices" in cmd
        else FakeProcess(stdout=b"package:com.example.app\npackage:com.example.app.overlay\n")
    )
    client = make_client(tmp_path)

    assert await client.is_installed("emulator-5554", "com.example.app") is True
    command = next(call for call in spawn.calls if "package" in call)
    assert command[-4:] == ["package", "list", "packages", "com.example.app"]

    assert await client.is_installed("emulator-5554", "com.example.ap") is False


# --- high-level операции -------------------------------------------------------
async def test_get_logcat_filters_by_pid_and_flags_fatal(tmp_path: Path, fake_spawn):
    spawn = fake_spawn(_logcat_handler())
    client = make_client(tmp_path)

    report = await client.get_logcat("emulator-5554", "com.example.app", level="E", lines=10)

    assert report.pid == 4211
    assert report.level == "E"
    assert any("FATAL EXCEPTION" in entry for entry in report.entries)
    assert report.fatal_found is True
    assert any("--pid=4211" in " ".join(cmd) for cmd in spawn.calls)
    assert not any("system_server" in entry for entry in report.entries)


def _logcat_handler():
    def handler(cmd):
        joined = " ".join(cmd)
        if "devices" in cmd:
            return devices_handler()
        if "cmd package list" in joined:
            return FakeProcess(stdout=b"package:com.example.app\n")
        if "pidof" in joined:
            return FakeProcess(stdout=b"4211\n")
        if "-b main" in joined:
            return FakeProcess(
                stdout=(
                    b"--------- beginning of main\n"
                    b"E AndroidRuntime: FATAL EXCEPTION: main\n"
                    b"E com.example.app: network timeout\n"
                )
            )
        if "-b crash" in joined:
            return FakeProcess(stdout=CRASH_SAMPLE.encode())
        return FakeProcess()

    return handler


async def test_get_logcat_when_app_not_running(tmp_path: Path, fake_spawn):
    def handler(cmd):
        joined = " ".join(cmd)
        if "devices" in cmd:
            return devices_handler()
        if "cmd package list" in joined:
            return FakeProcess(stdout=b"package:com.example.app\n")
        if "pidof" in joined:
            return FakeProcess(stdout=b"", exit_code=1)
        return FakeProcess()

    fake_spawn(handler)
    client = make_client(tmp_path)

    with pytest.raises(AdbError) as exc_info:
        await client.get_logcat("emulator-5554", "com.example.app")

    assert exc_info.value.code == ErrorCode.NOT_RUNNING
    assert "launch_app" in exc_info.value.hint


async def test_get_logcat_package_not_installed(tmp_path: Path, fake_spawn):
    def handler(cmd):
        joined = " ".join(cmd)
        if "devices" in cmd:
            return devices_handler()
        if "cmd package list" in joined:
            return FakeProcess(stdout=b"package:com.example.app null\n")
        return FakeProcess()

    fake_spawn(handler)
    client = make_client(tmp_path)

    with pytest.raises(AdbError) as exc_info:
        await client.get_logcat("emulator-5554", "com.example.app")

    assert exc_info.value.code == ErrorCode.PACKAGE_NOT_INSTALLED


async def test_get_logcat_falls_back_without_pid_flag(tmp_path: Path, fake_spawn):
    def handler(cmd):
        joined = " ".join(cmd)
        if "devices" in cmd:
            return devices_handler()
        if "cmd package list" in joined:
            return FakeProcess(stdout=b"package:com.example.app\n")
        if "pidof" in joined:
            return FakeProcess(stdout=b"4211\n")
        if "--pid=" in joined:
            return FakeProcess(stderr=b"logcat: unrecognized option '--pid=4211'", exit_code=1)
        if "-b main" in joined:
            return FakeProcess(stdout=b"E com.example.app: fallback error\nE system_server: noise\n")
        if "-b crash" in joined:
            return FakeProcess(stdout=b"")
        return FakeProcess()

    fake_spawn(handler)
    client = make_client(tmp_path)

    report = await client.get_logcat("emulator-5554", "com.example.app", level="E", lines=10)

    assert report.entries == ["E com.example.app: fallback error"]


def test_tag_of_parses_real_logcat_formats():
    """`logcat -v brief` пишет `E/Tag( pid):`, а не `E (Tag)` — старый парсер тег не находил."""

    assert _tag_of("E/AndroidRuntime(  4211): FATAL EXCEPTION: main") == "AndroidRuntime"
    assert _tag_of("W/System.err( 4211): warn") == "System.err"
    assert _tag_of("E/com.example.app( 4211): network timeout") == "com.example.app"
    assert _tag_of("E/AndroidRuntime: FATAL EXCEPTION: main") == "AndroidRuntime"
    assert _tag_of("E AndroidRuntime: FATAL EXCEPTION: main") == "AndroidRuntime"
    assert _tag_of("11-29 00:06:12.345  4211  4211 E AndroidRuntime: boom") == "AndroidRuntime"
    assert _tag_of("--------- beginning of crash") == ""


async def test_get_logcat_fallback_keeps_crash_tag_in_brief_format(tmp_path: Path, fake_spawn):
    """Фолбэк-фильтрация ловит крэш, записанный в реальном формате `-v brief`."""

    def handler(cmd):
        joined = " ".join(cmd)
        if "devices" in cmd:
            return devices_handler()
        if "cmd package list" in joined:
            return FakeProcess(stdout=b"package:com.example.app\n")
        if "pidof" in joined:
            return FakeProcess(stdout=b"4211\n")
        if "--pid=" in joined:
            return FakeProcess(stderr=b"logcat: unrecognized option '--pid=4211'", exit_code=1)
        if "-b main" in joined:
            return FakeProcess(
                stdout=(
                    b"E/AndroidRuntime(  4211): FATAL EXCEPTION: main\n"
                    b"E/AndroidRuntime(  4211): Process: com.example.app, PID: 4211\n"
                    b"E/system_server(   999): unrelated noise\n"
                )
            )
        if "-b crash" in joined:
            return FakeProcess(stdout=b"")
        return FakeProcess()

    fake_spawn(handler)
    client = make_client(tmp_path)

    report = await client.get_logcat("emulator-5554", "com.example.app", level="E", lines=10)

    assert len(report.entries) == 2
    assert all("AndroidRuntime" in entry for entry in report.entries)
    assert report.fatal_found is True


async def test_get_app_metrics_parses_pss_and_activity(tmp_path: Path, fake_spawn):
    def handler(cmd):
        joined = " ".join(cmd)
        if "devices" in cmd:
            return devices_handler()
        if "cmd package list" in joined:
            return FakeProcess(stdout=b"package:com.example.app\n")
        if "pidof" in joined:
            return FakeProcess(stdout=b"4211\n")
        if "dumpsys meminfo" in joined:
            return FakeProcess(stdout=MEMINFO_SAMPLE.encode())
        if "dumpsys activity" in joined:
            return FakeProcess(stdout=b"    topResumedActivity=ActivityRecord{1 u0 com.example.app/.Main t5}\n")
        return FakeProcess()

    fake_spawn(handler)
    client = make_client(tmp_path)

    metrics = await client.get_app_metrics("emulator-5554", "com.example.app")

    assert metrics.total_pss_mb == pytest.approx(37.5, abs=0.1)
    assert metrics.activity == "com.example.app/.Main"
    assert metrics.foreground is True
    assert metrics.pid == 4211
    assert metrics.native_heap_mb == pytest.approx(7.6, abs=0.1)


async def test_get_app_metrics_does_not_borrow_other_package_activity(tmp_path: Path, fake_spawn):
    """topResumedActivity другого пакета не выдаётся за активность запрашиваемого."""

    def handler(cmd):
        joined = " ".join(cmd)
        if "devices" in cmd:
            return devices_handler()
        if "cmd package list" in joined:
            return FakeProcess(stdout=b"package:com.example.app\n")
        if "pidof" in joined:
            return FakeProcess(stdout=b"4211\n")
        if "dumpsys meminfo" in joined:
            return FakeProcess(stdout=MEMINFO_SAMPLE.encode())
        if "dumpsys activity" in joined:
            return FakeProcess(
                stdout=b"    topResumedActivity=ActivityRecord{1 u0 com.google.android.apps.nexuslauncher/.Nexus t7}\n"
            )
        return FakeProcess()

    fake_spawn(handler)
    metrics = await make_client(tmp_path).get_app_metrics("emulator-5554", "com.example.app")

    assert metrics.activity is None
    assert metrics.foreground is False
    assert metrics.total_pss_mb == pytest.approx(37.5, abs=0.1)


async def test_launch_app_uses_monkey_then_reports(tmp_path: Path, fake_spawn):
    spawn = fake_spawn(
        lambda cmd: (
            devices_handler()
            if "devices" in cmd
            else FakeProcess(stdout=b"package:com.example.app\n")
            if "cmd package list" in " ".join(cmd)
            else FakeProcess(stdout=b"monkey aborted\nEvents injected: 1\n")
        )
    )
    client = make_client(tmp_path)

    result = await client.launch_app("emulator-5554", "com.example.app")

    assert result.method == "monkey"
    assert "monkey" in " ".join(spawn.calls[-1])


async def test_launch_app_falls_back_to_am_start(tmp_path: Path, fake_spawn):
    def handler(cmd):
        joined = " ".join(cmd)
        if "devices" in cmd:
            return devices_handler()
        if "cmd package list" in joined:
            return FakeProcess(stdout=b"package:com.example.app\n")
        if "monkey" in joined:
            return FakeProcess(stdout=b"** No activities found to run, monkey aborted.\n", exit_code=1)
        if "resolve-activity" in joined:
            return FakeProcess(stdout=b"com.example.app\ncom.example.app/.Main\n")
        if "am start" in joined:
            return FakeProcess(stdout=b"Starting: Intent { cmp=com.example.app/.Main }\n")
        return FakeProcess()

    fake_spawn(handler)
    client = make_client(tmp_path)

    result = await client.launch_app("emulator-5554", "com.example.app")

    assert result.method == "am start"
    assert result.component == "com.example.app/.Main"


async def test_launch_app_missing_package(tmp_path: Path, fake_spawn):
    fake_spawn(
        lambda cmd: devices_handler()
        if "devices" in cmd
        else FakeProcess(stdout=b"package:com.example.app null\n")
    )
    client = make_client(tmp_path)

    with pytest.raises(AdbError) as exc_info:
        await client.launch_app("emulator-5554", "com.example.app")
    assert exc_info.value.code == ErrorCode.PACKAGE_NOT_INSTALLED


async def test_press_key_validates_keycodes(tmp_path: Path, fake_spawn):
    spawn = fake_spawn(lambda cmd: devices_handler() if "devices" in cmd else FakeProcess())
    client = make_client(tmp_path)

    await client.press_key("emulator-5554", "home")
    assert spawn.calls[-1][-1] == "KEYCODE_HOME"

    with pytest.raises(AdbError) as exc_info:
        await client.press_key("emulator-5554", "SCROLL")
    assert exc_info.value.code == ErrorCode.INVALID_ARGS
    assert "HOME" in exc_info.value.hint


VIEWPORT_INTERNAL = (
    "DisplayViewport{type=INTERNAL, valid=true, isActive=true, displayId=0, "
    "uniqueId='local:4619827259835644672', physicalPort=0, orientation=0, "
    "logicalFrame=Rect(0, 0 - 1080, 2400), physicalFrame=Rect(0, 0 - 1080, 2400), "
    "deviceWidth=1080, deviceHeight=2400}"
)
VIEWPORT_PORTRAIT = f"  mViewports=[{VIEWPORT_INTERNAL}]\n"
VIEWPORT_LANDSCAPE = VIEWPORT_PORTRAIT.replace("orientation=0", "orientation=1").replace(
    "1080, 2400", "2400, 1080"
).replace("deviceWidth=1080, deviceHeight=2400", "deviceWidth=2400, deviceHeight=1080")
VIEWPORT_EXTERNAL = (
    "DisplayViewport{type=EXTERNAL, valid=true, isActive=false, displayId=1, "
    "uniqueId='local:2', physicalPort=1, orientation=2, "
    "logicalFrame=Rect(0, 0 - 3840, 2160), physicalFrame=Rect(0, 0 - 3840, 2160), "
    "deviceWidth=3840, deviceHeight=2160}"
)


def test_parse_viewport_reads_rotated_logical_size():
    assert parse_viewport(VIEWPORT_PORTRAIT) == (1080, 2400, 0)
    assert parse_viewport(VIEWPORT_LANDSCAPE) == (2400, 1080, 1)
    assert parse_viewport("mViewports=[]") is None
    assert parse_viewport("") is None


def test_parse_viewport_prefers_active_display():
    """Несколько дисплеев: берём активный, а не первый в списке ``mViewports``."""
    combined = f"  mViewports=[{VIEWPORT_EXTERNAL}, {VIEWPORT_INTERNAL}]\n"
    assert parse_viewport(combined) == (1080, 2400, 0)


def test_parse_screen_size_prefers_viewport_over_wm_size():
    info = parse_screen_size("Physical size: 1080x2400\n", "Physical density: 420\n", VIEWPORT_LANDSCAPE)
    assert (info.width, info.height, info.rotation, info.density) == (2400, 1080, 1, 420)
    assert (info.natural_width, info.natural_height) == (1080, 2400)

    # без dumpsys display фолбэк остаётся физическим размером
    fallback = parse_screen_size("Physical size: 1080x2400\nOverride size: 1080x2340\n", "Physical density: 420\n")
    assert (fallback.width, fallback.height, fallback.rotation) == (1080, 2340, 0)


async def test_tap_rejects_offscreen_coordinates(tmp_path: Path, fake_spawn):
    def handler(cmd):
        if "devices" in cmd:
            return devices_handler()
        if "wm size" in " ".join(cmd):
            return FakeProcess(stdout=b"Physical size: 1080x2400\n")
        if "wm density" in " ".join(cmd):
            return FakeProcess(stdout=b"Physical density: 420\n")
        return FakeProcess()

    fake_spawn(handler)
    client = make_client(tmp_path)

    with pytest.raises(AdbError) as exc_info:
        await client.tap("emulator-5554", 1200, 500)
    assert exc_info.value.code == ErrorCode.INVALID_ARGS
    assert exc_info.value.details["screen"] == {"width": 1080, "height": 2400}


async def test_tap_uses_active_viewport_after_rotation(tmp_path: Path, fake_spawn):
    """После поворота ``wm size`` остаётся портретным: берём активный viewport из dumpsys display."""

    viewports = iter([VIEWPORT_PORTRAIT] + [VIEWPORT_LANDSCAPE] * 4)

    def handler(cmd):
        joined = " ".join(cmd)
        if "devices" in cmd:
            return devices_handler()
        if "wm size" in joined:
            return FakeProcess(stdout=b"Physical size: 1080x2400\n")
        if "wm density" in joined:
            return FakeProcess(stdout=b"Physical density: 420\n")
        if "dumpsys display" in joined:
            return FakeProcess(stdout=next(viewports).encode())
        return FakeProcess()

    spawn = fake_spawn(handler)
    client = make_client(tmp_path)

    _device, portrait = await client.get_screen("emulator-5554", refresh=True)
    assert (portrait.width, portrait.height) == (1080, 2400)

    await client.tap("emulator-5554", 1000, 500)  # portrait — законный тап
    await client.tap("emulator-5554", 2000, 500)  # landscape: кэш портретный → перечитаем viewport

    _device, landscape = await client.get_screen("emulator-5554", refresh=True)
    assert (landscape.width, landscape.height) == (2400, 1080)
    assert (landscape.natural_width, landscape.natural_height) == (1080, 2400)

    taps = [call for call in spawn.calls if "input" in call and "tap" in call]
    assert [call[-2:] for call in taps] == [["1000", "500"], ["2000", "500"]]


async def test_screen_size_cache_expires(tmp_path: Path, fake_spawn, monkeypatch):
    def handler(cmd):
        joined = " ".join(cmd)
        if "devices" in cmd:
            return devices_handler()
        if "wm size" in joined:
            return FakeProcess(stdout=b"Physical size: 1080x2400\n")
        if "wm density" in joined:
            return FakeProcess(stdout=b"Physical density: 420\n")
        return FakeProcess()

    spawn = fake_spawn(handler)
    client = make_client(tmp_path)

    def size_reads() -> int:
        return sum(1 for call in spawn.calls if "wm size" in " ".join(call))

    await client.get_screen("emulator-5554")
    await client.get_screen("emulator-5554")
    assert size_reads() == 1

    monkeypatch.setattr(adb_client, "_SCREEN_CACHE_TTL", 0.0)
    await client.get_screen("emulator-5554")
    assert size_reads() == 2


async def test_screencap_fallback_uses_unique_temp_paths(tmp_path: Path, fake_spawn):
    """Параллельные скриншоты разных устройств не должны перезаписывать общий временный файл."""

    def handler(cmd):
        joined = " ".join(cmd)
        if "devices" in cmd:
            return devices_handler(DEVICES_TWO)
        if "exec-out screencap" in joined:
            return FakeProcess(stdout=b"\x00\x01not a png")
        if "screencap" in cmd:
            return FakeProcess()
        if "pull" in cmd:
            Path(cmd[-1]).write_bytes(PNG_BYTES)
            return FakeProcess(stdout=b"pulled 1 file\n")
        return FakeProcess()

    spawn = fake_spawn(handler)
    client = make_client(tmp_path)

    for serial in ("emulator-5554", "RZ8T12345678", "emulator-5554"):
        _device, data = await client.screencap(serial)
        assert data == PNG_BYTES

    pulls = [call for call in spawn.calls if "pull" in call]
    remote_paths = [call[-2] for call in pulls]
    local_paths = [call[-1] for call in pulls]
    assert len(set(remote_paths)) == 3, remote_paths
    assert len(set(local_paths)) == 3, local_paths
    assert "emulator-5554" in remote_paths[0] and "RZ8T12345678" in remote_paths[1]
    assert all(path.startswith(str(tmp_path)) for path in local_paths)


async def test_screencap_falls_back_to_pull_when_binary_corrupted(tmp_path: Path, fake_spawn):
    def handler(cmd):
        if "devices" in cmd:
            return devices_handler()
        if "exec-out screencap" in " ".join(cmd):
            return FakeProcess(stdout=b"\x00\x01not a png")
        if "screencap" in cmd:
            return FakeProcess()
        if "pull" in cmd:
            Path(cmd[-1]).write_bytes(PNG_BYTES)
            return FakeProcess(stdout=b"pulled 1 file\n")
        return FakeProcess()

    fake_spawn(handler)
    client = make_client(tmp_path)

    _device, data = await client.screencap("emulator-5554")

    assert data == PNG_BYTES


async def test_screencap_reports_secure_window_failure(tmp_path: Path, fake_spawn):
    def handler(cmd):
        if "devices" in cmd:
            return devices_handler()
        if "exec-out screencap" in " ".join(cmd):
            return FakeProcess(stdout=b"")
        if "screencap" in cmd:
            return FakeProcess(stderr=b"SecurityException: permission denied", exit_code=1)
        return FakeProcess()

    fake_spawn(handler)
    client = make_client(tmp_path)

    with pytest.raises(AdbError) as exc_info:
        await client.screencap("emulator-5554")

    assert exc_info.value.code == ErrorCode.SCREENSHOT_FAILED
    assert "FLAG_SECURE" in exc_info.value.hint or "скриншот" in exc_info.value.message


async def test_dump_ui_falls_back_to_sdcard_file(tmp_path: Path, fake_spawn):
    xml = "<hierarchy rotation=\"0\"><node index=\"0\" text=\"ok\" bounds=\"[0,0][10,10]\"/></hierarchy>"

    def handler(cmd):
        joined = " ".join(cmd)
        if "devices" in cmd:
            return devices_handler()
        if "dump /dev/tty" in joined:
            return FakeProcess(stderr=b"ERROR: could not get idle state.", exit_code=1)
        if "uiautomator dump /sdcard" in joined:
            return FakeProcess(stdout=b"UI hierchary dumped to: /sdcard/adb_mcp_window_dump.xml\n")
        if "cat /sdcard/adb_mcp_window_dump" in joined:
            return FakeProcess(stdout=xml.encode())
        return FakeProcess()

    spawn = fake_spawn(handler)
    client = make_client(tmp_path)

    _device, raw = await client.dump_ui("emulator-5554")
    _device, raw_again = await client.dump_ui("emulator-5554")

    assert "text=\"ok\"" in raw and "text=\"ok\"" in raw_again
    dump_paths = [call[-1] for call in spawn.calls if "uiautomator dump /sdcard" in " ".join(call)]
    assert len(dump_paths) == 2
    assert dump_paths[0] != dump_paths[1], "файл дампа должен быть уникальным на каждый вызов"


def test_module_uses_only_parameterised_subprocess_exec():
    source = Path(adb_client.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls: list[str] = []
    shell_true_nodes: list[ast.stmt] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            calls.append(name)
            if any(keyword.arg == "shell" for keyword in node.keywords):
                shell_true_nodes.append(node)
    # запрещённые способы запуска команд
    for forbidden in ("system", "popen", "run", "Popen", "create_subprocess_shell", "eval"):
        assert forbidden not in calls, forbidden
    assert not shell_true_nodes, "shell=True запрещён"
    # единственный разрешённый способ
    assert "create_subprocess_exec" in calls
