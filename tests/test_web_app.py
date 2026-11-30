"""Тесты веб-студии: REST API, SSE, хранилище прогонов, guardrails и цикл QA-агента.

Устройство и LLM подставные: ``asyncio.create_subprocess_exec`` подменяется фейком из
``conftest.fake_spawn``, OpenAI-клиент — скриптованным объектом. API-ключ в тестах —
это «секрет», который специально ищут в ответах API и в файлах прогона: его там быть
не должно.
"""

from __future__ import annotations

import ast
import copy
import io
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import FakeProcess

pytest.importorskip("httpx")
pytest.importorskip("fastapi")

from fastapi.testclient import TestClient
from PIL import Image

from adb_mcp.config import Settings
from adb_mcp.server import TOOLS, AdbTools
from adb_mcp.web.app import STATIC_DIR, LLMSettings, create_app
from adb_mcp.web.runner import RunManager, build_device_tools, build_tool_schemas
from adb_mcp.web.storage import (
    RunStorage,
    StorageError,
    validate_run_id,
    validate_screenshot_name,
)

FAKE_ADB = "adb-fake.exe"
API_SECRET = "sk-DO-NOT-LEAK-9f3a"
BASE_URL = "http://llm.test/v1"

DEVICES_ONE = (
    "List of devices attached\n"
    "emulator-5554          device product:sdk_gphone64_x86_64 model:Pixel_8a transport_id:1\n\n"
)
DEVICES_TWO = (
    "List of devices attached\n"
    "emulator-5554          device product:sdk_gphone64_x86_64 model:Pixel_8a transport_id:1\n"
    "RZ8T00ABCD             device product:zircon model:2309 transport_id:2\n\n"
)
PACKAGE_LIST = (
    b"package:com.android.settings\n"
    b"package:com.android.camera\n"
    b"package:com.example.bank installed\n"
)
SCREEN_WIDTH, SCREEN_HEIGHT = 240, 520


def png_bytes(width: int = SCREEN_WIDTH, height: int = SCREEN_HEIGHT) -> bytes:
    """Настоящий PNG: ``_render_jpeg`` должен уметь его перекодировать."""
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (12, 34, 56)).save(buffer, format="PNG")
    return buffer.getvalue()


def make_settings(tmp_path: Path, **overrides) -> Settings:
    options: dict[str, object] = {
        "adb_path": Path(FAKE_ADB),
        "default_timeout": 2.0,
        "ui_timeout": 2.0,
        "logcat_timeout": 2.0,
        "work_dir": tmp_path,
        # веб-студия по умолчанию слушает 127.0.0.1:8080 — см. WEB_HOST_DEFAULT/WEB_PORT_DEFAULT
        "host": "127.0.0.1",
        "port": 8080,
    }
    options.update(overrides)
    return Settings(**options)


def default_handler(cmd: list[str]) -> FakeProcess:
    """Один готовый эмулятор 1080x2400: устройства, экран, пакеты, запуск приложений."""
    joined = " ".join(cmd)
    if "devices" in cmd:
        return FakeProcess(stdout=DEVICES_ONE.encode())
    if "wm size" in joined:
        return FakeProcess(stdout=b"Physical size: 1080x2400\n")
    if "wm density" in joined:
        return FakeProcess(stdout=b"Physical density: 420\n")
    if "dumpsys display" in joined:
        return FakeProcess(stdout=b"")
    if "screencap" in joined:
        return FakeProcess(stdout=png_bytes())
    if "list packages" in joined:
        return FakeProcess(stdout=PACKAGE_LIST)
    if "monkey" in joined:
        return FakeProcess(stdout=b"Events injected: 1\n")
    if "resolve-activity" in joined:
        return FakeProcess(stdout=b"com.android.settings/com.android.settings.Settings\n")
    return FakeProcess()


@pytest.fixture
def adb(fake_spawn):
    return fake_spawn(default_handler)


@pytest.fixture
def adb_with_ui(fake_spawn, tiny_dump: str):
    """Тот же эмулятор, но с реальным UI-дампом для get_ui_tree."""

    def handler(cmd: list[str]) -> FakeProcess:
        joined = " ".join(cmd)
        if "dump /dev/tty" in joined:
            return FakeProcess(stderr=b"ERROR: could not get idle state.", exit_code=1)
        if "uiautomator dump /sdcard" in joined:
            return FakeProcess(stdout=b"UI hierchary dumped to: /sdcard/adb_mcp_window_dump.xml\n")
        if "cat /sdcard/adb_mcp_window_dump" in joined:
            return FakeProcess(stdout=tiny_dump.encode())
        return default_handler(cmd)

    return fake_spawn(handler)


@pytest.fixture
def adb_two(fake_spawn):
    """Два подключённых устройства: без явного serial цель не выбрать."""

    def handler(cmd: list[str]) -> FakeProcess:
        if "devices" in cmd:
            return FakeProcess(stdout=DEVICES_TWO.encode())
        return default_handler(cmd)

    return fake_spawn(handler)


def build_client(
    tmp_path: Path,
    *,
    allowed_packages: list[str] | None = None,
    api_key: str = API_SECRET,
    max_steps: int = 5,
) -> TestClient:
    settings = make_settings(tmp_path, allowed_packages=allowed_packages or [])
    app = create_app(
        settings,
        llm=LLMSettings(base_url=BASE_URL, model="test-model", api_key=api_key),
        default_max_steps=max_steps,
    )
    return TestClient(app)


@pytest.fixture
def client_fixture(tmp_path, adb) -> TestClient:
    """Студия без белого списка (разрешено всё)."""
    with build_client(tmp_path) as client:
        yield client


@pytest.fixture
def guardrail_client(tmp_path, adb) -> TestClient:
    """Студия с белым списком из одного пакета."""
    with build_client(tmp_path, allowed_packages=["com.android.settings"]) as client:
        yield client


@pytest.fixture
def nokey_client(tmp_path, adb) -> TestClient:
    """Студия без API-ключа в окружении."""
    with build_client(tmp_path, api_key="") as client:
        yield client


@pytest.fixture
def two_device_client(tmp_path, adb_two) -> TestClient:
    """Студия, за которой стоят два устройства."""
    with build_client(tmp_path) as client:
        yield client


# ------------------------------------------------------------------ fake LLM
def tool_call(name: str, arguments: dict, call_id: str = "call_1") -> SimpleNamespace:
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
    )


def llm_message(content: str = "", calls: tuple[SimpleNamespace, ...] = ()) -> SimpleNamespace:
    return SimpleNamespace(content=content, tool_calls=list(calls))


class FakeLLM:
    """OpenAI-клиент по контракту: один подготовленный ответ на каждый шаг цикла."""

    def __init__(self, replies: list[SimpleNamespace], *, delay: float = 0.0) -> None:
        self.replies = list(replies)
        self.requests: list[dict] = []
        self.delay = delay
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs) -> SimpleNamespace:
        #: снимок, а не ссылка: ``messages`` цикл агента меняет на следующем шаге
        self.requests.append({key: copy.deepcopy(value) for key, value in kwargs.items()})
        if self.delay:
            time.sleep(self.delay)
        if not self.replies:
            raise AssertionError("агент запросил больше ответов LLM, чем запланировано")
        return SimpleNamespace(choices=[SimpleNamespace(message=self.replies.pop(0))])


@pytest.fixture
def install_llm(monkeypatch: pytest.MonkeyPatch):
    def install(replies: list[SimpleNamespace], *, delay: float = 0.0) -> FakeLLM:
        fake = FakeLLM(replies, delay=delay)
        monkeypatch.setattr(RunManager, "_make_client", lambda self, api_key, base_url: fake)
        return fake

    return install


def start_run(client: TestClient, scenario: str = "Вернись на домашний экран", **body) -> str:
    response = client.post("/api/runs", json={"scenario": scenario, **body})
    assert response.status_code == 201, response.text
    return response.json()["data"]["run_id"]


def wait_for_run(client: TestClient, run_id: str, timeout: float = 12.0) -> dict:
    """Ждёт терминального состояния прогона (цикл живёт в event loop TestClient)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        record = client.get(f"/api/runs/{run_id}").json()["data"]
        if record["state"] in ("completed", "failed", "cancelled"):
            return record
        time.sleep(0.05)
    raise AssertionError(f"прогон {run_id} не завершился за {timeout} с")


# ---------------------------------------------------------------- статика/UI
def test_index_page_is_self_contained(client_fixture: TestClient) -> None:
    """UI работает офлайн: ни CDN, ни внешних скриптов и стилей."""
    response = client_fixture.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    html = response.text
    assert "мини-студия" in html
    assert "<script src=" not in html
    assert "<link" not in html
    assert 'src="http' not in html and "href=\"http" not in html
    assert "EventSource" in html  # шаги прогона стримятся по SSE


def test_static_page_is_shipped_with_package() -> None:
    page = STATIC_DIR / "index.html"
    assert page.is_file(), "static/index.html обязан входить в пакет"
    assert len(page.read_text(encoding="utf-8")) > 4000


def test_static_page_builds_query_strings_without_stray_ampersand() -> None:
    """Путь + параметр устройства: `?` обязан появляться первым.

    Регрессия: `/api/screen` + `&device=…` давало 404 (путь `/api/screen&device=…`).
    """
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for literal in re.findall(r'"(/api/[^"]*)"', html):
        if "&" in literal:
            assert "?" in literal and literal.index("?") < literal.index("&"), literal
    assert "deviceParam()" not in html, "deviceParam обязан получать путь: сепаратор выбирается по нему"
    assert 'deviceParam("/api/screen")' in html
    assert 'deviceParam("/api/packages' in html
    assert 'deviceParam("/api/ui' in html
    # если белый список только системный, страница переключается на установленные пакеты
    assert "third_party=false" in html
    assert "guardrail_active" in html
    # при двух устройствах страница предвыбирает то, которое задал сервер (--device / ADB_MCP_DEVICE)
    assert "default_device" in html
    # и честно предупреждает в списке, если устройство выбрать нечем
    assert 'авто — выбери устройство (подключено ' in html


def test_static_page_maps_clicks_to_device_coordinates() -> None:
    """Клик по превью → координаты экрана устройства, а не уменьшенной картинки.

    Регрессия: масштаб брался из `img.naturalWidth` (превью 405×900 вместо экрана 1220×2712),
    поэтому тап улетал в левый верхний угол устройства.
    """
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    handler = html.split('$("screen").addEventListener("click"', 1)[1].split("});", 1)[0]
    assert "state.screen" in handler, "масштаб берётся из настоящих размеров экрана"
    assert "* screen.w" in handler and "* screen.h" in handler, "умножаем на размеры устройства"
    assert "* img.naturalWidth" not in handler and "* img.naturalHeight" not in handler, (
        "превью (naturalWidth) не может быть эталоном координат"
    )
    assert "clientWidth" in handler and "clientHeight" in handler
    assert "screen.w - 1" in handler and "screen.h - 1" in handler, "координаты не выходят за экран"


# ------------------------------------------------------------------- конфиг
def test_config_never_exposes_api_key(client_fixture: TestClient, tmp_path: Path) -> None:
    response = client_fixture.get("/api/config")
    assert response.status_code == 200
    assert API_SECRET not in response.text
    data = response.json()["data"]
    assert data["has_api_key"] is True
    assert "api_key" not in data
    assert data["base_url"] == BASE_URL
    assert data["model"] == "test-model"
    assert data["host"] == "127.0.0.1"
    assert data["port"] == 8080
    assert data["runs_dir"] == str(tmp_path / "runs")
    assert len(data["tools"]) == 12


def test_config_reports_guardrail_state(guardrail_client: TestClient) -> None:
    data = guardrail_client.get("/api/config").json()["data"]
    assert data["guardrail_active"] is True
    assert data["allowed_packages"] == ["com.android.settings"]


def test_health_reports_devices_and_runs_dir(client_fixture: TestClient, tmp_path: Path) -> None:
    data = client_fixture.get("/api/health").json()["data"]
    assert data["adb_ok"] is True
    assert data["adb_path"].endswith(FAKE_ADB)
    assert data["devices"][0]["serial"] == "emulator-5554"
    assert data["runs_dir"] == str(tmp_path / "runs")


def test_devices_endpoint_uses_mcp_tool(client_fixture: TestClient) -> None:
    payload = client_fixture.get("/api/devices").json()
    assert payload["ok"] is True
    assert payload["data"]["devices"][0]["ready"] is True


# --------------------------------------------------------------- ручные действия
def test_tap_endpoint_validates_coordinates(client_fixture: TestClient, adb) -> None:
    negative = client_fixture.post("/api/actions/tap", json={"x": -5, "y": 40})
    assert negative.status_code == 400
    assert negative.json()["error"]["code"] == "invalid_args"

    offscreen = client_fixture.post("/api/actions/tap", json={"x": 9000, "y": 9000})
    assert offscreen.status_code == 400
    assert offscreen.json()["error"]["code"] == "invalid_args"
    assert not any("input tap 9000" in " ".join(call) for call in adb.calls), "офскрин-тап дошёл до adb"

    ok = client_fixture.post("/api/actions/tap", json={"x": 300, "y": 700})
    assert ok.status_code == 200
    assert ok.json()["ok"] is True
    assert ok.json()["meta"]["cache_invalidated"] is True


def test_key_action_reports_unknown_key(client_fixture: TestClient) -> None:
    response = client_fixture.post("/api/actions/key", json={"key": "MACRO"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_args"
    assert "MACRO" in response.json()["error"]["message"]


def test_text_action_rejects_cyrillic(client_fixture: TestClient) -> None:
    response = client_fixture.post("/api/actions/text", json={"text": "привет"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unsupported_input"


def test_swipe_and_tap_element_actions(client_fixture: TestClient, adb) -> None:
    swipe = client_fixture.post(
        "/api/actions/swipe",
        json={"start_x": 540, "start_y": 1600, "end_x": 540, "end_y": 600, "duration_ms": 400},
    )
    assert swipe.status_code == 200
    assert swipe.json()["data"]["detail"]["duration_ms"] == 400

    stale = client_fixture.post("/api/actions/tap_element", json={"index": 3})
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "stale_element"


def test_manual_launch_respects_allowed_packages(guardrail_client: TestClient, adb) -> None:
    allowed = guardrail_client.post("/api/actions/launch", json={"package_name": "com.android.settings"})
    assert allowed.status_code == 200
    assert allowed.json()["data"]["detail"]["method"] == "monkey"

    blocked = guardrail_client.post("/api/actions/launch", json={"package_name": "com.example.bank"})
    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == "package_not_allowed"
    assert not any("com.example.bank" in " ".join(call) for call in adb.calls), "adb не должен касаться пакета"

    stop = guardrail_client.post("/api/actions/stop", json={"package_name": "com.example.bank"})
    assert stop.status_code == 403


def test_launch_rejects_malformed_package_name(guardrail_client: TestClient) -> None:
    response = guardrail_client.post("/api/actions/launch", json={"package_name": "settings; rm -rf /"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_args"


def test_packages_endpoint_hides_guardrail_violations(guardrail_client: TestClient) -> None:
    data = guardrail_client.get("/api/packages").json()["data"]
    assert data["packages"] == ["com.android.settings"]
    assert data["hidden_by_guardrail"] == 2


def test_packages_endpoint_without_guardrail_lists_all(client_fixture: TestClient) -> None:
    data = client_fixture.get("/api/packages?third_party=false").json()["data"]
    assert data["packages"] == ["com.android.settings", "com.android.camera", "com.example.bank"]
    assert data["hidden_by_guardrail"] == 0


# ------------------------------------------------------------------ экран
def test_screen_endpoints_keep_frames_inside_work_dir(client_fixture: TestClient, tmp_path: Path) -> None:
    data = client_fixture.post("/api/screen").json()["data"]
    assert data["output_size"] == [SCREEN_WIDTH, SCREEN_HEIGHT]
    frame = tmp_path / "web" / "latest_emulator-5554.jpg"
    assert frame.is_file()
    assert frame.read_bytes()[:2] == b"\xff\xd8"

    image = client_fixture.get("/api/screen.jpg?device=emulator-5554")
    assert image.status_code == 200
    assert image.headers["content-type"].startswith("image/jpeg")

    traversal = client_fixture.get("/api/screen.jpg?device=..%2F..%2F..%2Fsecret")
    assert traversal.status_code == 404
    assert traversal.json()["ok"] is False
    assert traversal.json()["error"]["code"] == "not_found"
    assert list((tmp_path / "web").glob("*secret*")) == []
    assert not (tmp_path.parent / "secret.jpg").exists()


def test_screen_ui_tree_endpoint(tmp_path, adb_with_ui) -> None:
    with build_client(tmp_path) as client:
        response = client.get("/api/ui")
        assert response.status_code == 200
        text = response.json()["data"]["text"]
        assert "#1 [" in text and "center=(" in text
        assert "adb_mcp_window_dump" not in text


# ------------------------------------------------------------ run_id traversal
def test_run_and_screenshot_paths_are_validated(client_fixture: TestClient) -> None:
    for path in (
        "/api/runs/%2E%2E%2Fsecret",
        "/api/runs/%2E%2E%2F%2E%2E",
        "/api/runs/20261129-101010-ab12/screenshot/%2E%2E%2F%2E%2Frun.json",
        "/api/runs/abc/report",
    ):
        response = client_fixture.get(path)
        assert response.status_code in (400, 404), path
        assert response.json()["ok"] is False


def test_storage_validators_reject_traversal() -> None:
    for run_id in ("../x", "..", "a/b", "x" * 65, "", "2026 11 29", "..\\windows", "../.."):
        with pytest.raises(StorageError):
            validate_run_id(run_id)
    for name in ("../step.jpg", "step.png", "step-01.exe", "a/b.jpg", ""):
        with pytest.raises(StorageError):
            validate_screenshot_name(name)
    assert validate_run_id("20261129-101010-ab12") == "20261129-101010-ab12"
    assert validate_screenshot_name("step-01.jpg") == "step-01.jpg"


# --------------------------------------------------------------- хранилище
def test_storage_lifecycle_writes_steps_and_report(tmp_path: Path) -> None:
    storage = RunStorage(tmp_path / "runs")
    record = storage.create_run(
        scenario="Открыть Настройки",
        device="emulator-5554",
        model="m",
        base_url="http://x/v1",
        max_steps=4,
        vision=False,
    )
    run_id = record["run_id"]
    storage.update_run(run_id, state="running")
    step = storage.append_step(
        run_id,
        {
            "index": 1,
            "kind": "tool",
            "tool": "launch_app",
            "args": {"package_name": "com.android.settings"},
            "ok": True,
            "duration_ms": 120,
            "summary": {"method": "monkey"},
        },
    )
    assert step["summary"] == '{"method": "monkey"}'
    assert storage.save_screenshot(run_id, "step-01.jpg", b"\xff\xd8fake") == "step-01.jpg"
    storage.finish_run(run_id, state="completed", steps_used=1)

    loaded = storage.load_run(run_id)
    assert loaded["state"] == "completed"
    assert loaded["steps_used"] == 1
    assert loaded["screenshot_count"] == 1
    assert loaded["steps"][0]["tool"] == "launch_app"

    report = Path(storage.build_report(run_id))
    text = report.read_text(encoding="utf-8")
    assert "launch_app" in text and "screenshots/step-01.jpg" in text

    listed = storage.list_runs()
    assert listed[0]["run_id"] == run_id
    assert "steps" not in listed[0]


def test_storage_rejects_unknown_run_and_bad_state(tmp_path: Path) -> None:
    storage = RunStorage(tmp_path / "runs")
    with pytest.raises(StorageError):
        storage.load_run("20261129-101010-ab12")
    record = storage.create_run(
        scenario="s", device=None, model="m", base_url="u", max_steps=2, vision=False
    )
    with pytest.raises(StorageError):
        storage.finish_run(record["run_id"], state="running", steps_used=0)


# ------------------------------------------------------------------ агент
def test_agent_run_records_steps_screenshot_and_report(
    client_fixture: TestClient, install_llm, tmp_path: Path
) -> None:
    fake = install_llm(
        [
            llm_message("иду домой", [tool_call("press_key", {"key": "HOME"})]),
            llm_message("Домашний экран виден. task_complete"),
        ]
    )
    run_id = start_run(client_fixture, "Вернуться на домашний экран", max_steps=5)
    record = wait_for_run(client_fixture, run_id)

    assert record["state"] == "completed"
    assert record["error"] is None
    assert record["device"] == "emulator-5554"
    tools = [step["tool"] for step in record["steps"] if step["kind"] == "tool"]
    texts = [step["assistant_text"] for step in record["steps"] if step["kind"] == "message"]
    assert tools == ["press_key"]
    assert texts and "task_complete" in texts[0]

    # после действия обязан появиться снимок экрана
    assert record["screenshot_count"] == 1
    shot = tmp_path / "runs" / run_id / "screenshots" / "step-01.jpg"
    assert shot.is_file() and shot.read_bytes()[:2] == b"\xff\xd8"
    image = client_fixture.get(f"/api/runs/{run_id}/screenshot/step-01.jpg")
    assert image.status_code == 200 and image.content[:2] == b"\xff\xd8"

    # отчёт и шаги на диске
    report = client_fixture.get(f"/api/runs/{run_id}/report")
    assert report.status_code == 200 and "press_key" in report.text
    # отчёт строится уже по терминальному состоянию: без «running» и без пустой длительности
    assert "**Состояние**: completed" in report.text
    assert "**Состояние**: running" not in report.text
    assert "None с" not in report.text
    steps_file = (tmp_path / "runs" / run_id / "steps.jsonl").read_text(encoding="utf-8")
    assert '"tool": "press_key"' in steps_file

    # LLM-вызовы: схемы тулзов и системный промпт со сценарием
    assert len(fake.requests) == 2
    assert fake.requests[0]["model"] == "test-model"
    assert {item["function"]["name"] for item in fake.requests[0]["tools"]} == {name for name, _ in TOOLS}
    assert "домашний экран" in fake.requests[0]["messages"][0]["content"]
    tool_messages = [m for m in fake.requests[1]["messages"] if m.get("role") == "tool"]
    assert len(tool_messages) == 1
    assert "press_key" in tool_messages[0]["content"]

    # vision по умолчанию выключен: картинок в контексте модели нет
    assert "image_url" not in json.dumps(fake.requests[1]["messages"])


def test_agent_run_passes_resolved_device_to_adb(
    two_device_client: TestClient, install_llm, fake_spawn
) -> None:
    """device_id скрыт из схемы, поэтому serial подставляет сервер (регрессия ambiguous_device)."""
    install_llm(
        [
            llm_message("", [tool_call("press_key", {"key": "HOME"})]),
            llm_message("Домашний экран. task_complete"),
        ]
    )
    run_id = start_run(two_device_client, "Вернись на домашний экран", device="emulator-5554")
    record = wait_for_run(two_device_client, run_id)

    assert record["state"] == "completed" and record["device"] == "emulator-5554"
    steps = [step for step in record["steps"] if step["kind"] == "tool"]
    assert [step["tool"] for step in steps] == ["press_key"]
    assert steps[0]["ok"] is True, steps[0]["error"]

    # в шагах записан запрос модели: device_id в них не появляется...
    assert "device_id" not in steps[0]["args"]
    # ... но adb вызывается с конкретным serial
    keyevents = [" ".join(call) for call in fake_spawn.current().calls if "keyevent" in " ".join(call)]
    assert keyevents and all("-s emulator-5554" in call for call in keyevents)


def test_agent_run_without_device_fails_when_ambiguous(
    two_device_client: TestClient, install_llm
) -> None:
    """Два устройства и не указан serial: прогон честно падает, а не выбирает наугад."""
    install_llm([llm_message("", [tool_call("press_key", {"key": "HOME"})])])
    run_id = start_run(two_device_client, "Нажать HOME")
    record = wait_for_run(two_device_client, run_id)

    assert record["state"] == "failed"
    assert record["error"]["code"] == "ambiguous_device"
    # подсказка объясняет веб-путь: список устройств на странице или --device
    assert "--device" in record["error"]["hint"]
    assert record["device"] is None
    assert record["steps"] == []
    report = Path(two_device_client.app.state.storage.report_path(run_id)).read_text(encoding="utf-8")
    assert "**Состояние**: failed" in report and "ambiguous_device" in report


def test_manual_action_hint_points_at_the_device_picker(two_device_client: TestClient) -> None:
    """Ошибка ambiguous_device в ответе UI объясняет, где выбрать устройство."""
    response = two_device_client.post("/api/actions/key", json={"key": "HOME"})
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "ambiguous_device"
    assert "выбери устройство" in error["hint"] and "--device" in error["hint"]


def test_agent_stream_replays_steps_over_sse(client_fixture: TestClient, install_llm) -> None:
    install_llm([llm_message("", [tool_call("press_key", {"key": "BACK"})]), llm_message("task_complete")])
    run_id = start_run(client_fixture, "Нажать BACK")
    wait_for_run(client_fixture, run_id)

    events = client_fixture.get(f"/api/runs/{run_id}/events")
    assert events.status_code == 200
    assert events.headers["content-type"].startswith("text/event-stream")
    body = events.text
    assert "event: status" in body
    assert "event: step" in body
    assert "event: done" in body
    assert '"state": "completed"' in body or '"state":"completed"' in body


def test_agent_cannot_launch_forbidden_package(guardrail_client: TestClient, install_llm, adb) -> None:
    install_llm(
        [
            llm_message("", [tool_call("launch_app", {"package_name": "com.example.bank"})]),
            llm_message("пакет запрещён guardrail-ом. task_complete"),
        ]
    )
    run_id = start_run(guardrail_client, "Открыть банковское приложение")
    record = wait_for_run(guardrail_client, run_id)

    tool_steps = [step for step in record["steps"] if step["kind"] == "tool"]
    assert tool_steps[0]["ok"] is False
    assert tool_steps[0]["error"]["code"] == "package_not_allowed"
    assert record["state"] == "completed", "отказ guardrail не должен ронять прогон"
    assert not any("com.example.bank" in " ".join(call) for call in adb.calls)


def test_agent_drops_unknown_tool_and_unknown_args(client_fixture: TestClient, install_llm, adb) -> None:
    install_llm(
        [
            llm_message("", [tool_call("get_shell_output", {"command": "wm size"})]),
            llm_message("", [tool_call("press_key", {"key": "BACK", "device_id": "evil", "size": 9})]),
            llm_message("task_complete"),
        ]
    )
    run_id = start_run(client_fixture, "Навести порядок")
    record = wait_for_run(client_fixture, run_id)

    tool_steps = [step for step in record["steps"] if step["kind"] == "tool"]
    assert tool_steps[0]["error"]["code"] == "unknown_tool"
    assert tool_steps[1]["ok"] is True
    assert tool_steps[1]["args"] == {"key": "BACK"}
    assert not any("device_id" in " ".join(call) for call in adb.calls)


def test_agent_stops_at_step_limit(client_fixture: TestClient, install_llm) -> None:
    install_llm([llm_message("", [tool_call("press_key", {"key": "HOME"})])])
    run_id = start_run(client_fixture, "Бесконечный сценарий", max_steps=1)
    record = wait_for_run(client_fixture, run_id)
    assert record["steps_used"] == 1
    assert record["error"]["code"] == "step_limit"


def test_agent_reports_llm_failure(client_fixture: TestClient, monkeypatch) -> None:
    def explode(self, api_key, base_url):
        raise RuntimeError("401 unauthorized")

    monkeypatch.setattr(RunManager, "_make_client", explode)
    run_id = start_run(client_fixture, "Что-нибудь")
    record = wait_for_run(client_fixture, run_id)
    assert record["state"] == "failed"
    assert record["error"]["code"] == "llm_error"
    assert "401" in record["error"]["message"]

    # в отчёте на диске — то же состояние и код, а не «running»
    report = Path(client_fixture.app.state.storage.report_path(run_id)).read_text(encoding="utf-8")
    assert "**Состояние**: failed" in report
    assert "llm_error" in report and "401" in report


def test_agent_run_without_api_key_is_rejected(nokey_client: TestClient) -> None:
    response = nokey_client.post("/api/runs", json={"scenario": "Что-нибудь"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "missing_api_key"

    with_key = nokey_client.post("/api/runs", json={"scenario": "Что-нибудь", "api_key": API_SECRET})
    assert with_key.status_code == 201
    run_id = with_key.json()["data"]["run_id"]
    assert API_SECRET not in nokey_client.get(f"/api/runs/{run_id}").text
    assert API_SECRET not in nokey_client.get("/api/config").text
    on_disk = (nokey_client.app.state.settings.work_dir / "runs" / run_id / "run.json").read_text(encoding="utf-8")
    assert API_SECRET not in on_disk
    nokey_client.post(f"/api/runs/{run_id}/cancel", json={})


def test_agent_key_from_form_is_not_logged_or_saved(
    client_fixture: TestClient, install_llm, tmp_path: Path, caplog
) -> None:
    install_llm([llm_message("task_complete")])
    run_id = start_run(client_fixture, "Тихий прогон", api_key="***")
    record = wait_for_run(client_fixture, run_id)
    assert record["state"] == "completed"
    files = list((tmp_path / "runs" / run_id).rglob("*"))
    for path in files:
        if path.is_file() and path.suffix in {".json", ".jsonl", ".md"}:
            assert "super-secret-key" not in path.read_text(encoding="utf-8"), path
    assert "super-secret-key" not in caplog.text


def test_run_rejects_empty_scenario(client_fixture: TestClient) -> None:
    response = client_fixture.post("/api/runs", json={"scenario": ""})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_args"


def test_cancel_unknown_run(client_fixture: TestClient) -> None:
    response = client_fixture.post("/api/runs/20261129-101010-ab12/cancel", json={})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_cancel_active_run(client_fixture: TestClient, install_llm) -> None:
    install_llm([llm_message("", [tool_call("press_key", {"key": "HOME"})])] * 12, delay=0.15)
    run_id = start_run(client_fixture, "Долгий прогон", max_steps=12)
    time.sleep(0.4)
    response = client_fixture.post(f"/api/runs/{run_id}/cancel", json={})
    assert response.status_code == 200
    record = wait_for_run(client_fixture, run_id)
    assert record["state"] == "cancelled"
    assert record["error"]["code"] == "cancelled"
    assert Path(client_fixture.app.state.storage.report_path(run_id)).is_file()


def test_runs_listing_shows_finished_runs(client_fixture: TestClient, install_llm) -> None:
    install_llm([llm_message("task_complete")])
    run_id = start_run(client_fixture, "Короткий прогон")
    wait_for_run(client_fixture, run_id)
    runs = client_fixture.get("/api/runs").json()["data"]["runs"]
    assert runs[0]["run_id"] == run_id
    assert runs[0]["state"] == "completed"


def test_openapi_documents_the_studio(client_fixture: TestClient) -> None:
    schema = client_fixture.get("/api/openapi.json")
    assert schema.status_code == 200
    paths = schema.json()["paths"]
    for path in (
        "/api/config",
        "/api/devices",
        "/api/packages",
        "/api/ui",
        "/api/screen",
        "/api/actions/tap",
        "/api/actions/tap_element",
        "/api/actions/swipe",
        "/api/actions/key",
        "/api/actions/text",
        "/api/actions/launch",
        "/api/actions/stop",
        "/api/runs",
        "/api/runs/{run_id}",
        "/api/runs/{run_id}/cancel",
        "/api/runs/{run_id}/report",
        "/api/runs/{run_id}/screenshot/{name}",
        "/api/runs/{run_id}/events",
    ):
        assert path in paths, path


# ------------------------------------------------ schemas и безопасност
def test_tool_schemas_match_adb_tools(tmp_path: Path) -> None:
    tools = AdbTools(make_settings(tmp_path))
    schemas = build_tool_schemas(tools)
    names = [item["function"]["name"] for item in schemas]
    assert names == [name for name, _ in TOOLS]
    for item in schemas:
        parameters = item["function"]["parameters"]
        assert "device_id" not in parameters["properties"], "устройство выбирает сервер"
        assert item["function"]["description"]
    assert schemas[0]["function"]["parameters"]["properties"] == {}
    assert set(schemas[3]["function"]["parameters"]["required"]) == {"x", "y"}

    # все тулзы, кроме list_devices, привязаны к устройству: serial подставляет сервер
    device_tools = build_device_tools(tools)
    assert device_tools == {name for name, _ in TOOLS} - {"list_devices"}


def test_system_prompt_carries_guardrail_and_scenario(tmp_path: Path) -> None:
    from adb_mcp.web.runner import build_system_prompt

    prompt = build_system_prompt(
        "Открыть Настройки", Settings(allowed_packages=["com.android.settings"]), 7
    )
    assert "com.android.settings" in prompt
    assert "Открыть Настройки" in prompt
    assert "7" in prompt


def test_system_prompt_offers_fast_paths(tmp_path: Path) -> None:
    """Промпт веб-агента учит экономить шаги: тап по тексту и with_ui."""
    from adb_mcp.web.runner import build_system_prompt

    prompt = build_system_prompt("s", Settings(), 5)
    assert "tap_element(query=" in prompt
    assert "with_ui=true" in prompt
    assert "hint" in prompt


def test_web_schemas_expose_query_and_with_ui(tmp_path: Path) -> None:
    tools = AdbTools(make_settings(tmp_path))
    properties = {
        item["function"]["name"]: item["function"]["parameters"]
        for item in build_tool_schemas(tools)
    }
    tap_element = properties["tap_element"]
    assert {"query", "nth", "with_ui"} <= set(tap_element["properties"])
    assert tap_element["properties"]["with_ui"]["type"] == "boolean"
    for name in ("tap", "swipe", "input_text", "press_key", "launch_app"):
        assert "with_ui" in properties[name]["properties"], name
        assert "with_ui" not in properties[name].get("required", []), name
    #: быстрый путь законен: ``tap_element`` вызывается либо с index, либо с query
    assert "index" not in properties["tap_element"].get("required", [])


def test_agent_taps_by_query_without_index(tmp_path, adb_with_ui, install_llm) -> None:
    """Веб-агент может тапать по тексту: без ``index`` вызов проходит и работает."""
    with build_client(tmp_path) as client:
        install_llm(
            [
                llm_message("Открою форму входа", (tool_call("tap_element", {"query": "Sign in"}, "call_1"),)),
                llm_message("Форма входа открыта\ntask_complete"),
            ]
        )
        run_id = start_run(client, "Открой форму входа")
        record = wait_for_run(client, run_id)

        steps = [step for step in record["steps"] if step["kind"] == "tool"]
        assert [step["tool"] for step in steps] == ["tap_element"]
        assert steps[0]["args"] == {"query": "Sign in"}
        assert steps[0]["ok"] is True
        assert "Sign in" in json.dumps(steps[0]["summary"], ensure_ascii=False)
        assert any("input tap" in " ".join(call) for call in adb_with_ui.calls), "тап ушёл на устройство"


def test_vision_run_tells_the_model_the_screenshot_scale(tmp_path, fake_spawn, install_llm) -> None:
    """vision=True: модель получает уменьшенный JPEG и обязана знать масштаб снимка.

    Иначе координаты, снятые «глазом» с превью 405x900, уходят в экран 1080x2400
    в левый верхний угол.
    """

    def handler(cmd: list[str]) -> FakeProcess:
        if "screencap" in " ".join(cmd):
            return FakeProcess(stdout=png_bytes(1080, 2400))  # настоящий экран телефона
        return default_handler(cmd)

    fake_spawn(handler)
    with build_client(tmp_path) as client:
        llm = install_llm(
            [
                llm_message("Смотрю экран", (tool_call("get_screenshot", {}, "call_1"),)),
                llm_message("Экран описан\ntask_complete"),
            ]
        )
        run_id = start_run(client, "Проверь экран визуально", vision=True)
        record = wait_for_run(client, run_id)
        assert record["state"] == "completed", json.dumps(record.get("error"), ensure_ascii=False)

        def image_messages(request_index: int) -> list[list[dict]]:
            return [
                message["content"]
                for message in llm.requests[request_index]["messages"]
                if isinstance(message.get("content"), list)
                and any(part.get("type") == "image_url" for part in message["content"])
            ]

        images = image_messages(1)
        assert images, "vision=True: снимок должен попасть в контекст модели"
        caption = images[0][0]["text"]
        assert "экран устройства 1080x2400" in caption, f"размер экрана: {caption}"
        assert "снимок 405x900 px" in caption, f"размер уменьшенного снимка: {caption}"
        assert "умножай координаты снимка на 2.67" in caption, f"масштаб: {caption}"
        assert not image_messages(0), "до первого тулза картинок нет"


def test_coerce_tames_llm_argument_types() -> None:
    """Модель шлёт ``"false"`` и ``"2"`` строками: boolean не должен становиться True."""
    from adb_mcp.web.runner import AgentError, _coerce

    assert _coerce("with_ui", "false", "boolean") is False
    assert _coerce("with_ui", "off", "boolean") is False
    assert _coerce("with_ui", "true", "boolean") is True
    assert _coerce("with_ui", False, "boolean") is False
    assert _coerce("nth", "2", "integer") == 2
    assert _coerce("query", "  Поиск ", "string") == "  Поиск "
    with pytest.raises(AgentError):
        _coerce("nth", "первый", "integer")


def test_llm_thinking_env_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    from adb_mcp.web.runner import ENV_LLM_THINKING, llm_thinking_requested

    monkeypatch.delenv(ENV_LLM_THINKING, raising=False)
    assert llm_thinking_requested() is False, "по умолчанию агент работает без размышлений"
    for value in ("on", "true", "1", "yes"):
        monkeypatch.setenv(ENV_LLM_THINKING, value)
        assert llm_thinking_requested() is True
    for value in ("off", "", "no"):
        monkeypatch.setenv(ENV_LLM_THINKING, value)
        assert llm_thinking_requested() is False


def test_agent_requests_llm_without_reasoning_by_default(client_fixture: TestClient, install_llm) -> None:
    llm = install_llm([llm_message(content="готово\ntask_complete")])
    run_id = start_run(client_fixture, "Вернись на домашний экран")
    assert wait_for_run(client_fixture, run_id)["state"] == "completed"

    kwargs = llm.requests[0]
    assert kwargs["extra_body"]["chat_template_kwargs"]["thinking"] is False
    assert kwargs["extra_body"]["chat_template_kwargs"]["enable_thinking"] is False
    assert kwargs["tool_choice"] == "auto"


def test_agent_falls_back_when_llm_rejects_no_think_kwargs(client_fixture: TestClient, monkeypatch) -> None:
    """Провайдер без ``chat_template_kwargs`` не должен ломать прогон."""

    class StrictLLM(FakeLLM):
        def _create(self, **kwargs) -> SimpleNamespace:
            self.requests.append(kwargs)
            if "extra_body" in kwargs:
                raise TypeError("provider does not accept chat_template_kwargs")
            return SimpleNamespace(choices=[SimpleNamespace(message=self.replies.pop(0))])

    llm = StrictLLM([llm_message(content="готово\ntask_complete")])
    monkeypatch.setattr(RunManager, "_make_client", lambda self, api_key, base_url: llm)

    run_id = start_run(client_fixture, "Вернись на домашний экран")
    record = wait_for_run(client_fixture, run_id)
    assert record["state"] == "completed"
    assert record.get("error") in (None, "")
    assert "extra_body" in llm.requests[0]
    assert "extra_body" not in llm.requests[1]


def test_web_modules_never_spawn_shell_processes() -> None:
    """Веб-слой не имеет права вызывать shell: только ``AdbClient`` с параметризованным exec."""
    web_dir = Path(__file__).resolve().parent.parent / "src" / "adb_mcp" / "web"
    #: Имена, которые имеют смысл только в паре с subprocess/os.
    forbidden_calls = {"system", "popen", "Popen", "check_output", "check_call", "spawn"}
    sources = sorted(web_dir.glob("*.py"))
    assert sources, "модули веб-слоя не найдены"
    for path in sources:
        source = path.read_text(encoding="utf-8")
        assert "subprocess" not in source, f"{path.name} не должен работать с subprocess"
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            assert name not in forbidden_calls, f"{name}() в {path.name}"
            for keyword in node.keywords:
                if keyword.arg == "shell":
                    raise AssertionError(f"shell= в {path.name}")
