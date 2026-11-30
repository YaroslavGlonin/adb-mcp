# GUIDE.md — как устроен adb-mcp и как его запустить

Практическое руководство: чем пользоваться, какие команды выполнить, куда положить API-ключ,
как «закинуть промт» и где смотреть результат. Подробные описания тулзов и форматов ответов —
в [`README.md`](README.md); здесь — путь от нуля до работающего агента.

Содержание:

1. [Стек: какие фреймворки и зачем](#1-стек-какие-фреймворки-и-зачем)
2. [Архитектура одним взглядом](#2-архитектура-одним-взглядом)
3. [Шаг 0. Что должно быть установлено](#3-шаг-0-что-должно-быть-установлено)
4. [Шаг 1. Установка проекта](#4-шаг-1-установка-проекта)
5. [Шаг 2. Устройство / эмулятор](#5-шаг-2-устройство--эмулятор)
6. [Шаг 3. Запуск сервера и самопроверка без LLM](#6-шаг-3-запуск-сервера-и-самопроверка-без-llm)
7. [Шаг 4. Подключение MCP-клиента](#7-шаг-4-подключение-mcp-клиента)
8. [Шаг 5. Как «закинуть промт»: четыре способа](#8-шаг-5-как-закинуть-промт-четыре-способа)
9. [Шаг 6. Тесты и линтер](#9-шаг-6-тесты-и-линтер)
10. [Конфигурация: флаги и переменные окружения](#10-конфигурация-флаги-и-переменные-окружения)
11. [Частые проблемы и что делать](#11-частые-проблемы-и-что-делать)
12. [Особенности Windows](#12-особенности-windows)
13. [Что где лежит](#13-что-где-лежит)

---

## 1. Стек: какие фреймворки и зачем

Своего фреймворка здесь нет: MCP-сервер собран на стандартной библиотеке Python и трёх зависимостях
(`mcp`, `pydantic`, `Pillow`). Всё остальное — опциональные extras (`qa` для примеров-агентов,
`web` для веб-студии) и dev-группа (pytest/ruff/httpx).

| Технология | Версия | Где используется | Зачем |
|---|---|---|---|
| **Python** | 3.12+ (`requires-python = ">=3.12"`) | весь проект | `asyncio`, `subprocess`, `xml.etree`, `re` — вся транспортная логика на stdlib |
| **uv** | любой актуальный | `pyproject.toml`, `uv.lock` | менеджер окружения и зависимостей; `uv sync`, `uv run`, `[dependency-groups] dev` |
| **mcp** (официальный SDK) | `>=1.1.0,<3` (рабочая версия 2.3.0) | `src/adb_mcp/server.py` | MCP-протокол: описание тулзов, транспорт **stdio** (по умолчанию) и **SSE** (`--transport sse`). В 1.x класс называется `FastMCP`, в 2.x — `MCPServer`; в `server.py` есть совместимая обёртка, поэтому обе версии работают |
| **pydantic** | v2 | `src/adb_mcp/config.py` | модель `Settings`, валидация и клампы лимитов, разбор CLI/env |
| **Pillow** | `>=11.0` | `src/adb_mcp/server.py`, `src/adb_mcp/web/runner.py` | PNG → JPEG для скриншотов, ресайз кадра под лимит `--screenshot-max-height` |
| **pytest + pytest-asyncio** | `>=8.3`, `>=0.24` | `tests/` | 255 тестов (244 юнит + 11 на живом устройстве), `asyncio_mode = "auto"`, маркер `device` |
| **ruff** | `>=0.6` | `pyproject.toml` | линтер (`uv run ruff check .`); `E501`/`RUF001-003` отключены, потому что проект намеренно с русским текстом |
| **hatchling** | build-backend | `pyproject.toml` | сборка пакета и точка входа `adb-mcp = "adb_mcp.server:main"` |
| **openai** (extra `qa`) | `>=1.40` | только `examples/qa_agent.py` и `src/adb_mcp/web/runner.py` | клиент OpenAI-совместимого API для LLM-агента. В самом MCP-сервере его нет |
| **fastapi + uvicorn** (extra `web`) | `>=0.115`, `>=0.32` | только `src/adb_mcp/web/` | веб-студия `adb-mcp-web`: REST + SSE поверх тех же `AdbTools`. Базовый `uv sync` эти пакеты **не** ставит |
| **httpx** (dev) | `>=0.27` | `tests/test_web_app.py` | на нём работает `TestClient`; без extra `web` веб-тесты пропускаются |

Версии, зафиксированные в `uv.lock` и проверенные на живом эмуляторе: `mcp 2.3.0`, `pillow 13.0.0`,
`pydantic 2.14.4`, `pytest 9.2.0`, `pytest-asyncio 1.5.0`, `ruff 0.17.6`, `openai 3.60.0` (extra `qa`).

Чего здесь **нет** и почему:

- нет `ffmpeg` и `scrcpy`: скриншоты делаются `adb exec-out screencap -p` и перекладываются в JPEG
  Pillow'ом, запись экрана проекта не нужна;
- в самом MCP-сервере нет HTTP/ASGI-фреймворка: HTTP-часть SSE приносит `mcp` SDK. FastAPI + uvicorn
  появляются **только** в опциональном extra `web` (веб-студия `adb-mcp-web`), который базовый
  `uv sync` не устанавливает;
- нет `subprocess`-обёрток и `shell=True` — adb вызывается только списком аргументов (в веб-слое
  это проверяет тест через AST).

---

## 2. Архитектура одним взглядом

```text
prompt (ты) ──► LLM (OpenAI-совместимый API)
                    │  tool_calls
                    ▼
        MCP-клиент (Claude Desktop / OpenCode / examples/qa_agent.py)
                    │  stdio  или  SSE
                    ▼
   src/adb_mcp/server.py      12 тулзов, envelope {"ok":…}, ошибки с hint
                    │
      ├── ui_pruner.py        сжатие XML-дампа (−85…−95 %), кэш индексов #1…#N
      ├── adb_client.py       adb без shell=True: таймауты, капы, фолбэки, парсеры
      └── config.py           Settings: CLI → env → дефолты, guardrails пакетов
                    │
                    ▼
                  adb  ──►  устройство / эмулятор Android
```

Примеры (`examples/`) — это не часть сервера: `qa_agent.py` поднимает сервер дочерним процессом
и крутит цикл «модель → тулз → результат».

Вторая точка входа (опциональная, extra `web`) — веб-студия. Она **не** поднимает MCP-канал:
`src/adb_mcp/web/` вызывает те же методы `AdbTools` в своём процессе, поэтому guardrails, капы,
валидация и envelope ошибок общие для обоих входов:

```text
браузер (127.0.0.1:8080) ──► src/adb_mcp/web/app.py     REST + SSE
                              │   ручные действия: tap/swipe/key/text/launch/stop, UI-дерево, кадр
                              ├──► web/runner.py         цикл агента: LLM ⇄ 12 тулзов, шаги, SSE
                              │        └── openai SDK   (схемы тулзов = build_tool_schemas(AdbTools))
                              ├──► web/storage.py        runs/<run_id>/: run.json, steps.jsonl, report.md
                              └──► server.py: AdbTools   те же 12 методов, что регистрирует MCP
```

---

## 3. Шаг 0. Что должно быть установлено

| Нужен | Проверка | Если нет |
|---|---|---|
| **uv** | `uv --version` | `winget install astral-sh.uv` / `pip install uv` / [docs](https://docs.astral.sh/uv/) |
| **Python 3.12+** | `uv python list` (uv сам скачает нужную) | `uv python install 3.12` |
| **Android platform-tools (`adb`)** | `adb version` | установи Android SDK или скачай [platform-tools](https://developer.android.com/tools/releases/platform-tools); либо укажи путь: `--adb-path "C:\...\platform-tools\adb.exe"` / `ADB_MCP_ADB_PATH` |
| **Устройство или эмулятор** | `adb devices -l` | запусти эмулятор Android Studio (см. шаг 2) или телефон с USB-отладкой |

`ffmpeg`/`scrcpy` **не нужны**.

---

## 4. Шаг 1. Установка проекта

```bash
cd adb-mcp

uv sync                 # .venv + сервер + dev-зависимости (pytest, ruff)
uv sync --extra qa      # + openai SDK, если будешь гонять examples/qa_agent.py
uv sync --extra web     # + fastapi/uvicorn/openai, если нужна веб-студия adb-mcp-web (шаг 5, способ C)
```

`uv sync` ставит сам проект в editable-режим, поэтому доступны и модуль `adb_mcp`,
и команда `adb-mcp`. Ничего собирать не надо.

Проверка, что проект импортируется и MCP-слой собран (12 тулзов):

```bash
uv run python -c "import asyncio; from adb_mcp.config import build_settings; from adb_mcp.server import create_server; app,_=create_server(build_settings([])); print('tools:', len(asyncio.run(app.list_tools())))"
# tools: 12
```

---

## 5. Шаг 2. Устройство / эмулятор

```bash
adb devices -l
# emulator-5554  device product:sdk_gphone64_x86_64 model:sdk_gphone64_x86_64 device:emu64xa transport_id:1
```

Эмулятор с нуля (Android Studio AVD уже создан):

```bash
emulator -avd Pixel_8a_API_34 -no-snapshot-load -gpu swiftshader_indirect
```

Запуск без окна (для фоновых прогонов и CI): добавь `-no-window`.

Что должно быть на устройстве:

- состояние `device` (не `offline` / `unauthorized` — на телефоне нужно подтвердить «Allow USB debugging»);
- включённая отладка по USB или `adb tcpip 5555` для беспроводного подключения;
- для стабильных дампов полезно отключить анимации (по желанию):

```bash
adb shell settings put global window_animation_scale 0
adb shell settings put global transition_animation_scale 0
adb shell settings put global animator_duration_scale 0
# вернуть: ... put global <ключ> 1
```

- чтобы экран не гас (на погасшем экране `uiautomator dump` отвечает `null root node` →
  `ui_dump_failed`):

```bash
adb shell svc power stayon true
adb shell settings put system screen_off_timeout 2147483647
# разбудить погасший экран:
adb shell input keyevent 224
adb shell wm dismiss-keyguard
```

  Тесты с маркером `device` будят экран сами (фикстура `keep_device_awake` в
  `tests/test_device_integration.py`).

Если устройств несколько — `device_id` обязателен в каждом вызове, иначе сервер честно вернёт
`ambiguous_device` со списком serial-ов (в веб-студии роль `device_id` играет список устройств
на странице: способ C ниже).

---

## 6. Шаг 3. Запуск сервера и самопроверка без LLM

### stdio (то, что используют MCP-клиенты)

```bash
uv run adb-mcp --allowed-packages "com.android.*"
```

Сервер молча «висит» и ждёт JSON-RPC на stdin — это нормально, не «зависание». Логи идут в `stderr`
(stdio-канал не должен загрязняться), уровень: `--log-level DEBUG` или `-v`.

HTTP-адрес при этом не слушается: в браузере `http://127.0.0.1:8000/` откроет `Not Found`, потому
что `adb-mcp` поднимает HTTP только с `--transport sse` (и то — это поток MCP-клиента, а не
страница). Страница интерфейса в браузере — у `adb-mcp-web` (способ C ниже), сервер сам напомнит
об этом в стартовых логах.

### SSE (HTTP)

```bash
uv run adb-mcp --transport sse --host 127.0.0.1 --port 8000
# эндпоинт: http://127.0.0.1:8000/sse
```

Проверка, что SSE жив:

```bash
curl.exe -N --max-time 5 -i http://127.0.0.1:8000/sse
# HTTP/1.1 200 OK ... content-type: text/event-stream
# event: endpoint
# data: /messages/?session_id=...
```

Маршруты SSE-приложения (проверено на mcp 2.3): `GET /sse` и POST `/messages/`; корень `/` отвечает
404, `/mcp` и `/docs` отсутствуют. В браузере `/sse` будет «вечно грузиться»: это поток MCP-клиента,
а не страница интерфейса.

### Самопроверка сервера без модели (12 тулзов + живой adb)

Сохрани это в `check_server.py` и запусти `uv run python check_server.py`:

```python
import asyncio
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main() -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "adb_mcp.server", "--transport", "stdio", "--log-level", "WARNING"],
        env={"ADB_MCP_LOG_LEVEL": "WARNING"},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print("tools:", len(tools.tools), [t.name for t in tools.tools])
            result = await session.call_tool("list_devices", {})
            print("list_devices ->", result.content[0].text[:200])


asyncio.run(main())
```

Ожидаемый вывод:

```text
tools: 12 ['list_devices', 'get_ui_tree', 'tap_element', 'tap', 'swipe', 'input_text', 'press_key', 'get_screenshot', 'get_logcat', 'get_app_metrics', 'launch_app', 'force_stop_app']
list_devices -> {"ok":true,"data":{"devices":[{"serial":"emulator-5554","state":"device",...
```

Если тут `ok:false` — смотри `error.code` и `error.hint` в таблице «Ошибки» в `README.md`.

---

## 7. Шаг 4. Подключение MCP-клиента

### stdio (универсальный формат: Claude Desktop и большинство клиентов)

```json
{
  "mcpServers": {
    "adb-mcp": {
      "command": "uv",
      "args": [
        "run", "--directory", "C:/absolute/path/to/adb-mcp",
        "adb-mcp", "--allowed-packages", "com.android.*"
      ],
      "env": { "ADB_MCP_LOG_LEVEL": "INFO" }
    }
  }
}
```

Для клиентов, которым нужен готовый интерпретатор (без `uv`): Linux/macOS —
`.venv/bin/python`, Windows — `.venv\Scripts\python.exe`:

```json
{
  "mcpServers": {
    "adb-mcp": {
      "command": "C:/absolute/path/to/adb-mcp/.venv/Scripts/python.exe",
      "args": ["-m", "adb_mcp.server", "--allowed-packages", "com.android.*"]
    }
  }
}
```

### OpenCode

Быстрее всего добавить CLI (пишет в конфиг проекта, `--global` — в глобальный):

```sh
opencode mcp add adb-mcp -- uv run --directory C:/Users/<you>/Desktop/symbol_detect/adb-mcp adb-mcp --allowed-packages com.android.*
opencode mcp list
```

или руками в `opencode.json(c)`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "adb-mcp": {
        "type": "local",
        "command": ["uv", "run", "adb-mcp", "--allowed-packages", "com.android.*"],
        "cwd": "C:/Users/<you>/Desktop/symbol_detect/adb-mcp",
        "environment": { "ADB_MCP_LOG_LEVEL": "INFO" },
        "protocol": "legacy"
      }
    }
  }
}
```

`cwd` (или `uv run --directory <путь>` в `command`) обязателен, если OpenCode открыт в другом
каталоге: так сервер находит свой `.venv`. Переменные сервера передаются полем `environment`
(`{env:NAME}` подставляется из окружения), а не `env`.

`protocol: "legacy"` убирает пробинг новой ревизии протокола: сервер говорит классический
MCP-хендшейк через SDK `mcp`, и OpenCode не тратит на него лишние секунды startup-таймаута.
В OpenCode тулзы называются `adb-mcp_get_ui_tree`, `adb-mcp_tap_element`, … и по умолчанию
доступны через Code Mode (`tools["adb-mcp"].get_ui_tree({...})`); `"codemode": false` отдаёт их
нативным tool-calling модели. Инструкция сервера (подсказки про `get_ui_tree` и индексы)
попадает в системный промпт автоматически. Конфиг перечитывается на сохранении, перезапуск
OpenCode не нужен; состояние подключения видно в `/mcps` и `opencode mcp list`.

### SSE (HTTP-транспорт)

```json
{ "mcpServers": { "adb-mcp": { "type": "sse", "url": "http://127.0.0.1:8000/sse" } } }
```

Клиенты, которые ждут Streamable HTTP (например, OpenCode `type: "remote"`), к классическому SSE
не подключатся: для OpenCode используй `type: "local"` (stdio) выше либо свой Streamable-HTTP
мост. Для SSE-клиентов путь ровно `/sse`.

Куда класть конфиг зависит от клиента (у Claude Desktop это `claude_desktop_config.json`).
Путь в `command`/`args` должен быть абсолютным. После подключения в списке тулзов должно быть
ровно 12. Дальше промт пишется **обычно в чат клиента** — агент сам решает, какой тулз вызвать.

---

## 8. Шаг 5. Как «закинуть промт»: четыре способа

### Способ A. Промт в MCP-клиенте (без собственного кода)

Сервер подключён → пишешь задачу в чат:

```text
Открой Настройки, найди в списке строку Display, открой её, вернись назад
и открой Battery. Сделай скриншот и покажи, что написано на экране.
```

```text
Запусти com.android.settings, посмотри logcat уровня E для этого пакета
и верни метрики памяти (total PSS).
```

Полезные формулировки: называй **приложение и целевую строку** («строка Display в списке»),
а не координаты; проси «вернуться домой» в конце — так агент оставит устройство в чистом состоянии.
Избегай: «введи текст „Привет“» (Android `input text` не принимает кириллицу → `unsupported_input`),
«сними экран банковского приложения» (secure-экраны не дамбятся и не снимаются).

### Способ B. Промт через `examples/qa_agent.py` (свой QA-агент + отчёт)

Ключ и модель — из переменных окружения (в файлы проекта ключ не пишется):

```bash
export BASE_URL=https://api.openai.com/v1   # любой OpenAI-совместимый API
export API_KEY=***
export MODEL=gpt-4o-mini

uv run --extra qa examples/qa_agent.py \
  --scenario "Открой Настройки, найди строку Display, открой её и вернись домой" \
  --device emulator-5554 \
  --max-steps 15 \
  --server-arg=--allowed-packages=com.android.* \
  --out reports/qa.md -v
```

PowerShell:

```powershell
$env:BASE_URL="http://192.168.10.132:8080/v1"; $env:API_KEY="***"; $env:MODEL="qwen3.8-flash-next-iq3_xxs"; $env:PYTHONIOENCODING="utf-8"
uv run --extra qa examples/qa_agent.py --scenario "Открой Настройки, тапни Display, BACK, тапни Battery, скриншот, домой" --device emulator-5554 --max-steps 11 --out reports/qa.md -v
```

Флаги: `--scenario` (обязательный, сам промт), `--device` (пусто — агент сам вызовет `list_devices`;
можно задать через `ADB_MCP_DEVICE`), `--max-steps` (15), `--model` / `--base-url` / `--api-key`
(можно через env `MODEL` / `BASE_URL`+`OPENAI_BASE_URL` / `API_KEY`+`OPENAI_API_KEY`),
`--out` (Markdown-отчёт), `--server-arg=` (любой флаг adb-mcp, повторяется), `--no-screenshots`, `-v`.

Результат: отчёт `reports/qa.md` (таблица шагов, ошибки с подсказками, последнее сжатое UI-дерево,
суммарные prompt-токены) и JPEG-шаги в `reports/qa_screenshots/step_NN_<тулз>.jpg`
(папка = `<папка отчёта>/<имя отчёта>_screenshots`). Без `API_KEY` скрипт честно завершается
с объяснением, а не «притворяется» агентом.

Агентский системный промпт (его правит `build_system_prompt` в `examples/qa_agent.py`) навязывает
экономию шагов — это же рецепт правильного промта для любого клиента:

1. `tap_element(query="Display")` — найти и открыть элемент **одним** вызовом ( сервер сам снимает
   дамп и тапает центр совпавшего элемента); `index=#N` — когда дерево уже в руках;
2. `with_ui=true` у mutating-тулзов — свежее интерактивное дерево приходит в том же ответе,
   отдельный `get_ui_tree` после действия не нужен; **но только когда действие открывает
   новый экран**: каждый `with_ui` стоит ~3 с дампа, и на всех действиях подряд он дороже
   сэкономленных шагов (замер ниже);
3. `get_ui_tree` — только когда экрана ещё не видел; скриншот — только для визуальной проверки;
4. при ошибке читать `hint` и следовать ему, не повторять вызов вслепую;
5. `input_text` — только латиница/цифры;
6. цель достигнута → прекратить вызовы и описать результат.

### Сколько стоит шаг агента и что реально ускоряет (замеры на реальном телефоне, Android 16)

| Операция | Время |
|---|---|
| `adb shell uiautomator dump` | **2.7–3.9 с** (в среднем 3.2 с) — главный расход устройства |
| варианты дампа: `exec-out dump /dev/tty`, `--windows`, `--compressed` | 2.4–2.8 с — быстрее не выходит, узлы всё равно сериализуются на устройстве |
| `get_ui_tree` целиком (дамп + `prune_dump` + кэш) | 2.8–3.2 с; дамп и размеры экрана читаются **параллельно** (`asyncio.gather`) |
| `prune_dump` (28–68 KB → ~3.6 KB) | ≈ 0 с (160 узлов за миллисекунды) |
| `list_devices`, `get_screen` (кэш) | 0.02 с, 0.15 с |
| `tap_element(index=#N)` по свежему кэшу | 0.12–0.18 с |
| `tap_element(query=…)`, когда свежего дампа нет (сервер дампит сам) | 2.9–3.4 с |
| `tap_element(query=…)`, когда свежий дамп уже в кэше | **0.14 с** |
| действие с `with_ui=true` | 2.7–3.7 с вместо «действие + отдельный `get_ui_tree`» |
| `exec-out screencap -p` (снимок экрана) | 1.6 с |
| `dumpsys activity activities`, `dumpsys meminfo` | 0.7–0.8 с; `dumpsys window` 6.4 с и `dumpsys display` 5.9 с — поэтому сервер использует `wm size` и `dumpsys display --short` |
| ответ модели на один tool-call, reasoning включён | 3.39 с (167 токенов) |
| тот же запрос с `--thinking off` | **1.73 с** (54 токена) ≈ ×2 быстрее |
| префикс модели: 117 токенов / ~28K токенов (9 полных UI-деревьев) | 0.22 с / 0.66 с |

Отсюда следует, что «медленный агент» — это не adb, а **число шагов и размер префикса**:
в прогоне из 18 шагов 9 UI-дампов стоили ~27 с, LLM — ещё ~35 с, и между ними был зазор ровно
на один лишний дамп перед каждым тапом. Что дало ускорение в сервере и агенте:

1. `tap_element(query=…)` — вместо пары `get_ui_tree` + `tap_element(index)`;
2. `with_ui=true` — дерево в том же ответе, что и действие;
3. параллельные adb-вызовы внутри `get_ui_tree` и `tap_element`;
4. `--thinking off` по умолчанию (и `ADB_MCP_LLM_THINKING=on`, если размышления нужны).

Два прогона одного и того же сценария Авито (18 шагов, `qwen3.8-flash-next`, Redmi Note 13 Pro+):

| Прогон | Дампов | Время | Токенов промпта | Вывод |
|---|---|---|---|---|
| классика: `get_ui_tree` + `tap_element(index)` | 9 | **74.9 с** | 170 641 | базлайн |
| `with_ui` на каждом действии | 12 | 111.2 с | 234 238 | **медленнее базлайна**: +3 с дампа на каждое действие |

Рычаги независимы, и путать их нельзя: `with_ui` везде добавляет ~3 с на действие и проигрывает
базлайну, а `--thinking off` сокращает паузу модели вдвое (3.39 с → 1.73 с). Лишние полные
UI-деревья в истории тоже стоят времени: ~28K токенов префикса — это +0.44 с на каждый ответ модели.

Для клиента с vision-моделью есть отдельный путь: `get_screenshot` (0.15–1.6 с) вместо дампа
(3.2 с) — но координаты из картинки модель считает неточно (см. troubleshooting), поэтому
для тапов дамп остаётся надёжнее. Снимок в контекст модели всегда едет уменьшенным, поэтому
веб-студия дописывает к нему подпись с масштабом: «снимок 405x900 px, экран устройства
1080x2400 px: умножай координаты снимка на 2.67» — без неё тап по «глазу» улетает в левый
верхний угол экрана.

### Способ C. Промт через веб-студию `adb-mcp-web` (extra `web`)

MCP-клиент не нужен вообще: студия сама крутит цикл «модель → тулз → результат» и показывает экран
устройства, сжатое UI-дерево и шаги агента в браузере. Плюс ручное управление тем же набором тулзов.

```powershell
uv sync --extra web

$env:BASE_URL="http://192.168.10.132:8080/v1"; $env:API_KEY="sk-..."; $env:MODEL="qwen3.8-flash-next-iq3_xxs"
uv run adb-mcp-web --device emulator-5554 --max-steps 15 --work-dir . `
    --allowed-packages "com.android.*,com.google.android.*"
# веб-студия: http://127.0.0.1:8080   (OpenAPI: http://127.0.0.1:8080/api/docs)
# в белый список добавь пакет того приложения, которое тестируешь (напр. dev.yaroslav.*)
```

Как выбирается устройство (приоритет сверху вниз):

1. serial в списке на странице (выбранный вручную: студия сразу переснимает экран и обновляет
   UI-дерево; он же уходит в `?device=` у `GET /api/screen`, `GET /api/ui` и в `device` всех
   ручных действий);
2. `device` в теле `POST /api/runs`, если прогон запускаешь запросом, а не кнопкой;
3. `--device <serial>` или env `ADB_MCP_DEVICE` — серверный дефолт: страница предвыбирает его и
   подписывает первый пункт «авто (<serial>)» (видно и в `GET /api/config` → `default_device`).

Если устройств несколько, а серверный дефолт не задан, первый пункт списка подписан
«авто — выбери устройство (подключено N)», а запросы на «авто» честно дают `ambiguous_device`
с подсказкой про список и `--device`.

Что где на странице (одна страница, три колонки):

| Блок | Что делает |
|---|---|
| Экран | живой кадр (`POST /api/screen` → `<img src="/api/screen.jpg">`); клик мышью по картинке = `tap(x, y)`: превью уменьшено, поэтому координаты пересчитываются по настоящим размерам экрана устройства и не выходят за их пределы |
| Руки | HOME / BACK / ENTER / RECENTS, свайпы (up/down/left/right), поле ввода текста (только латиница), запуск и остановка пакета из списка (список уже отфильтрован guardrail'ом) |
| UI-дерево | тот же текст, что получает MCP-клиент: `#N`, `center=(cx,cy)`, подписи; кнопка «тап» у каждого `#N` |
| Прогон | поле «сценарий» = промт, «запустить QA-агента», «остановить», лента шагов в реальном времени (SSE), после финала — ссылки на `report.md` и снимки |
| Прогоны | таблица прошлых прогонов: состояние, шаги, длительность, отчёт |

Артефакты каждого прогона — `<work_dir>/runs/<run_id>/`: `run.json` (состояние, лимиты, модель,
шаги), `steps.jsonl` (по строке на шаг), `screenshots/step-NN.jpg`, `report.md`. Кадр для
интерфейса кэшируется в `<work_dir>/web/latest_<serial>.jpg`. `--work-dir .` кладёт это в папку проекта.

Ограничения, которые стоит знать заранее:

- студия слушает **`127.0.0.1:8080`** и предупреждает в логе, если ты явно прописал другой `--host`
  (управление устройством стало бы доступным всей сети);
- `API_KEY` читается только из окружения (`API_KEY` / `OPENAI_API_KEY`) или из поля формы; он **не**
  пишется в `run.json`, не попадает в логи и не отдаётся из `GET /api/config` (там только булев
  `has_api_key`); флага `--api-key` у `adb-mcp-web` нет;
- guardrail `--allowed-packages` действует и в списке пакетов, и в ручных `launch`/`stop`, и внутри
  цикла агента: запрещённый пакет возвращается как шаг с ошибкой `package_not_allowed`;
- `GET /api/packages` по умолчанию перечисляет **сторонние** пакеты (`pm list packages -3`). Если
  белый список покрывает лишь системные (`com.android.*`), список на странице окажется пустым —
  студия тогда подставляет установленные пакеты, которые guardrail пропускает. Тестируемое
  приложение всё равно нужно добавить в `--allowed-packages`, иначе `launch` вернёт 403;
- схема тулзов для модели строится из самих методов `AdbTools` (`build_tool_schemas`), а `device_id`
  из неё скрыт — модель не может указать чужой serial: устройство выбирает сервер (`--device` или
  env `ADB_MCP_DEVICE`), и его serial подставляется в каждый вызов тулза. Поэтому при двух
  подключённых устройствах **укажи `--device`**: без него прогон честно завершится с
  `ambiguous_device`, а страница предвыберет устройство из `GET /api/config` (`default_device`);

MCP-сервер и студия не мешают друг другу: можно держать `adb-mcp` в OpenCode и одновременно
`adb-mcp-web` на 8080 — это два процесса, оба вызывают один и тот же adb.

### Способ D. Свой цикл агента

Цикл в `examples/qa_agent.py` — это ~40 строк, которые можно скопировать:
`stdio_client(...)` → `session.list_tools()` → конвертация схем в формат OpenAI →
`client.chat.completions.create(model=…, tools=…, tool_choice="auto")` →
выполнить `session.call_tool(name, args)` → добавить результат в `messages` → повторять,
пока модель не вернет ответ без `tool_calls`.

### Практические детали живого прогона (проверено на телефоне, Android 16)

- `adb shell svc power stayon true` перед прогоном — иначе экран гаснет посреди дампов, и снимки
  получаются тёмными (`settings get global stay_on_while_plugged_in` обратно в `0` после теста);
- кириллицу агенту вводить не нужно, если запрос латиницей (`Kia Seltos`) — `input_text`
  принимает только ASCII;
- экраны Авито не помечены `FLAG_SECURE`: `screencap` пишет настоящий контент, а защищённые экраны
  банков и DRM-плееры дают чёрный кадр;
- сценарий стоит заканчивать явным требованием ответа («закончи ответом: цены обоих объявлений») —
  иначе `max_steps` съедается фильтрами и сортировкой, а цена так и не читается.

---

## 9. Шаг 6. Тесты и линтер

```bash
uv sync --extra web              # нужно, чтобы тесты веб-студии не пропускались
uv run pytest -q -m "not device" # 244 юнит-теста: устройство не нужно
uv run ruff check .              # линтер
uv run pytest -q                 # всё вместе, если устройство подключено
uv run pytest --collect-only -q  # сколько тестов в каждом файле
```

Интеграционные тесты (`-m device`, 11 штук) берут устройство из `ADB_MCP_TEST_DEVICE`
(иначе первый serial из `adb devices`) и пропускаются, если устройства нет:

```bash
export ADB_MCP_TEST_DEVICE=emulator-5554
uv run pytest -m device -q
```

---

## 10. Конфигурация: флаги и переменные окружения

Приоритет: **CLI → env → дефолты**. Полная таблица — в `README.md`; чаще всего нужны:

| Флаг | ENV | Дефолт |
|---|---|---|
| `--adb-path` | `ADB_MCP_ADB_PATH` | поиск в `PATH` |
| `--allowed-packages` | `ADB_MCP_ALLOWED_PACKAGES` | пусто (разрешено всё) |
| `--transport` | `ADB_MCP_TRANSPORT` | `stdio` |
| `--host` / `--port` | `ADB_MCP_HOST` / `ADB_MCP_PORT` | `127.0.0.1` / `8000` (у `adb-mcp-web` — `127.0.0.1` / `8080`) |
| `--log-level` / `-v` | `ADB_MCP_LOG_LEVEL` | `INFO` |
| `--timeout` / `--ui-timeout` | `ADB_MCP_TIMEOUT` / `ADB_MCP_UI_TIMEOUT` | 10 с / 20 с |
| `--screenshot-max-height` / `--screenshot-quality` | `ADB_MCP_SCREENSHOT_MAX_HEIGHT` / `ADB_MCP_SCREENSHOT_QUALITY` | 720 px / 75 |
| `--ui-max-nodes` | `ADB_MCP_UI_MAX_NODES` | 120 |
| `--save-screenshots` | `ADB_MCP_SAVE_SCREENSHOTS` | выключено |
| `--work-dir` | `ADB_MCP_WORK_DIR` | `<temp>/adb-mcp` |

Флаги **веб-студии** (`adb-mcp-web`): `--host/--port` (веб-сервер, не MCP SSE), `--device`
(env `ADB_MCP_DEVICE`) — устройство по умолчанию, `--model` / `--base-url` — значения по умолчанию
для прогонов, `--max-steps` (15, клампится в 1…60). Плюс все общие флаги adb-mcp.

Переменные **примеров и веб-студии**: `BASE_URL` / `OPENAI_BASE_URL`, `API_KEY` / `OPENAI_API_KEY`,
`MODEL` / `OPENAI_MODEL`, `ADB_MCP_DEVICE`. Ключ нигде не хранится в файлах проекта — только
окружение (у `examples/*.py` есть и `--api-key`, у `adb-mcp-web` — нет).

Ключ можно держать в gitignore-нутом `.env` и поднимать его в окружение перед запуском: сам
adb-mcp `.env` не читает (dotenv в зависимости не входит), поэтому файл поднимается вручную:

```powershell
Get-Content .env | ForEach-Object { if ($_ -match '^\s*([A-Za-z_]+)=(.*)$') { Set-Item "env:$($Matches[1])" $Matches[2] } }
```

Guardrails (обязательно включи, если агент работает не под твоим контролем):

```bash
uv run adb-mcp --allowed-packages "com.android.settings,com.example.*"
```

Пустой список = разрешено всё (режим разработки). Белый список действует на `launch_app`,
`force_stop_app`, `get_logcat`, `get_app_metrics`.

---

## 11. Частые проблемы и что делать

| Симптом / код | Причина | Что сделать |
|---|---|---|
| `adb_not_found` | `adb` не в `PATH` | `--adb-path "…\platform-tools\adb.exe"` или `ADB_MCP_ADB_PATH` |
| `no_devices` | `adb devices` пуст | запустить эмулятор / включить USB-отладку |
| `device_offline`, `device_unauthorized` | adb-состояние устройства | переподключить кабель, подтвердить отладку на экране телефона |
| `device_not_ready` | boot не завершён | подождать: `adb shell getprop sys.boot_completed` → `1` |
| `ambiguous_device` | несколько устройств | передавать `device_id` из `list_devices` |
| `ui_dump_failed` | экран анимирован/скроллится/secure | повторить вызов; отключить анимации (шаг 2); не дампить защищённые экраны |
| `ui_dump_failed` с `ERROR: null root node returned by UiTestAutomationBridge` | экран погас/уснул (`mWakefulness=Asleep`) | разбудить: `adb shell input keyevent 224` + `adb shell wm dismiss-keyguard`; для серий дампов — `adb shell svc power stayon true` |
| `screenshot_failed` | screencap пуст (DRM/secure) | этот контент снять нельзя |
| `stale_element` | индексы протухли (mutating-тулз или TTL 120 с) | вызвать `get_ui_tree` заново и взять новый `#N` (или `tap_element(query=…)` — он сам снимет дамп) |
| `element_not_found` | `tap_element(query=…)` не нашёл совпадений | смотреть `details.candidates` (первые подписи экрана): уточнить `query` или взять `#N` из `get_ui_tree`; `nth=2` — второй совпавший |
| `invalid_args` | координаты вне экрана, неизвестная клавиша, `index` и `query` вместе, `nth` больше числа совпадений | смотреть `details`/`hint`; размеры — текущей ориентации (`# screen 2400x1080 rotation 90°`) |
| `unsupported_input` | кириллица/эмодзи/длина > 200 | латиница и цифры; для остального нужен IME-хелпер |
| `package_not_allowed` | пакет вне белого списка | добавить в `--allowed-packages` |
| `permission_denied` (в веб-студии — 403) на `tap`/`swipe`/`input_text`/`press_key` реальном телефоне | MIUI/HyperOS запрещает adb-инжект событий: `SecurityException: Injecting input events requires … INJECT_EVENTS` | в параметрах разработчика включить «Отладка по USB (Настройки безопасности)» / `USB debugging (Security settings)` (нужен аккаунт Xiaomi, SIM и интернет), затем переподключить USB; без него работают только ненижективные тулзы (`list_devices`, `get_ui_tree`, `get_screenshot`, `get_logcat`, `get_app_metrics`, `launch_app`, `force_stop_app`), а `tap`/`tap_element`/`swipe`/`input_text`/`press_key` возвращают `permission_denied` |
| `not_running` | у приложения нет PID | сначала `launch_app(...)` |
| в браузере `http://127.0.0.1:8000/` → `Not Found` | по умолчанию транспорт `stdio`: HTTP не поднимается; SSE-канал — поток MCP-клиента, а не страница | подключить сервер в MCP-клиент; проверить поток `curl.exe -N --max-time 5 http://127.0.0.1:8000/sse`; интерфейс в браузере даёт `uv run adb-mcp-web` (порт 8080) |
| SSE: клиент не подключается | неверный путь | эндпоинт ровно `/sse` (не `/`), сервер должен слушать `--host`, который доступен клиенту |
| `uv run adb-mcp-web` падает: «для веб-студии нужны зависимости» | extra `web` не установлен | `uv sync --extra web` |
| веб-студия: `/api/screen.jpg` отдаёт 404 | кадр ещё не снимали (кэш пуст) | нажать «обновить экран» (`POST /api/screen`) |
| веб-студия: порт 8080 занят | на 8080 уже что-то слушает | `uv run adb-mcp-web --port 8090` (это веб-порт, не MCP-порт) |
| веб-студия: прогон сразу `finished` с `llm_error` | `API_KEY`/`BASE_URL` не подходят прокси (401/404) | `BASE_URL` обязан вести в OpenAI-совместимый `/v1`; ключ — только из env |
| веб-студия: `finished` с `missing_api_key` | ключа нет ни в env, ни в форме | задать `API_KEY` в окружении или вписать в поле формы |
| веб-студия: список пакетов пуст или `launch` → 403 | белый список не покрывает тестируемое приложение (по умолчанию перечисляются только сторонние пакеты) | добавить его пакет в `--allowed-packages`; кнопка «пакеты» при пустом стороннем списке показывает установленные |
| веб-студия: прогон `finished` с `ambiguous_device` (или все шаги агента с этой ошибкой) | подключено несколько устройств, а устройство не указано | `uv run adb-mcp-web --device emulator-5554 …` (или env `ADB_MCP_DEVICE`), либо выбрать устройство в списке на странице |
| веб-студия: порт всё ещё занят, хотя терминал закрыт | `uv run` поднимает uvicorn отдельным процессом `python` | `Get-NetTCPConnection -State Listen -LocalPort 8080` и остановить процесс-владелец порта (`OwningProcess`) |
| OpenCode не подключает сервер как `remote` | `remote` в OpenCode — это Streamable HTTP, а adb-mcp отдаёт классический SSE | подключай как `"type": "local"` (stdio) |
| OpenCode медленно/не поднимает локальный сервер | пробинг ревизии 2026-07-28 съедает startup-таймаут; `cwd` не указывает на проект | `"protocol": "legacy"` и `"cwd": "<путь к adb-mcp>"` |
| кириллица в выводе «квадратиками» | cp866 в консоли Windows | `$env:PYTHONIOENCODING="utf-8"` (сервер сам принудительно UTF-8) |

---

## 12. Особенности Windows

- `python` из `PATH` может быть заглушкой MS Store — используй `uv run python …` или `py`;
- для кириллицы в консоли и логах: `$env:PYTHONIOENCODING="utf-8"`;
- в PowerShell примеры из `README.md` с `export` заменяются на `$env:NAME="…"`,
  а перевод строки `\` — на обратный штрих `` ` `` (или пиши одной строкой);
- `adb` обычно лежит в `%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe` — если он не в `PATH`,
  укажи `--adb-path`.

---

## 13. Что где лежит

```text
adb-mcp/
├── pyproject.toml          # зависимости, extras: qa, web, dev-группа, точки входа, конфиг pytest/ruff
├── README.md               # тулзы, форматы ответов, коды ошибок, сжатие UI-дерева, веб-студия
├── GUIDE.md                # этот файл
├── uv.lock                 # зафиксированные версии
├── src/adb_mcp/
│   ├── config.py           # Settings, guardrails, CLI/env, клампы
│   ├── adb_client.py       # adb-транспорт, парсеры, фолбэки, размеры экрана
│   ├── ui_pruner.py        # сжатие дампа + кэш индексов #N
│   ├── server.py           # 12 MCP-тулзов, envelope, класс AdbTools, main()
│   └── web/                # опциональная веб-студия (extra web), MCP ей не нужен
│       ├── app.py          # FastAPI: REST + SSE, CLI adb-mcp-web, envelope ошибок
│       ├── runner.py       # цикл QA-агента: LLM ⇄ AdbTools, шаги, снимки, SSE
│       ├── storage.py      # runs/<run_id>/, снимки, report.md, валидация имён
│       └── static/index.html  # страница студии (HTML + встроенные CSS/JS, офлайн)
├── examples/
│   ├── qa_agent.py         # LLM-агент + Markdown-отчёт
│   └── sample_qa_report.md # образец отчёта реального прогона
├── video/                  # ассеты README: GIF живого прогона + скриншоты мини-студии
│                           # (mp4-запись экрана в .gitignore)
├── tests/                  # conftest + fixtures (реалистичные дампы) + 7 файлов тестов
├── reports/                # отчёты qa_agent.py и qa_screenshots/ (в .gitignore)
└── runs/                   # прогоны веб-студии при `--work-dir .` (в .gitignore)
```

Быстрые команды на каждый день:

```bash
uv run adb-mcp --allowed-packages "com.android.*"              # запустить сервер (stdio)
uv run --extra qa examples/qa_agent.py --scenario "…" -v       # прогнать агента с промтом
uv run pytest -q -m "not device" && uv run ruff check .        # проверка перед правками
```
