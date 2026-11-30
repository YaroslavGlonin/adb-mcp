# adb-mcp

## Живой прогон: один промт → готовый ответ

В веб-студии (`uv run adb-mcp-web`, реальный телефон Redmi Note 13 Pro+, Android 16) ввели промт
(дословно, вместе с опечаткой в названии приложения):

> найди приложение wildberies, открой, найди мне зимнюю куртку, отсортируй по популярности,
> посмотри первых 10 карточек и скажи сколько мне денег готовить

Агент сам нашёл иконку приложения и открыл её, ввёл запрос в поиск (латиницей — `input_text`
принимает только ASCII), открыл сортировку, листал карточки свайпами и читал цены из UI-дерева.
**19 шагов, 139 с, `stale_element` — ни одного.** Единственная ошибка — `package_not_installed` на
попытке запустить угаданный пакет `ru.wildberries`: подсказка `hint` вернула агента к тапу по
иконке, найденной в дереве. Ответ модели (`qwen3.8-flash-next-iq3_xxs`, `vision` выключен — агент
ходил по сжатому UI-дереву, а не по картинке):

> Реалистичный бюджет на одну нормальную зимнюю куртку из топа: **5 000–7 500 ₽** (с запасом ~8 000 ₽).
> Если брать «топ по отзывам» — #3 Modjimoda за 819 ₽ (но демисезонная) и #8 ТВОЕ за 2 458 ₽ —
> самые выгодные.
>
> Примечания:
> - Все цены указаны со скидкой акции «Чёрная пятница» + кешбэк WB; стартовая цена в 2–4 раза выше,
>   поэтому итог считать по текущей цене.

Запись экрана телефона (ускорена ×5: 2:28 → 0:30, GIF 400 px):

![QA-агент adb-mcp на реальном телефоне: поиск зимней куртки на Wildberries (ускорено ×5)](video/agent_walkthrough.gif)

Как выглядел этот прогон в браузере — два скриншота мини-студии (ручной режим и лента шагов агента)
в разделе «Веб-студия `adb-mcp-web`» ниже.

---

Лёгкий и надёжный **MCP-сервер для управления Android-устройствами через ADB**: 12 тулзов,
рассчитанных на LLM-агента (агент ходит по интерфейсу индексами `#N`, а не координатами),
агрессивное сжатие UI-дерева (обычно **−85…−95 %** байтов), структурированные ошибки с подсказками
и белые списки пакетов.

- Python 3.12, транспорт **stdio** (по умолчанию) и **SSE** (`--transport sse`);
- никакой `shell=True`: только параметризованные списки аргументов → нет инъекций через аргументы;
- таймауты на каждую adb-команду, капы на размер вывода, кэш элементов устройства;
- координаты тапов — в текущей ориентации экрана (viewport из `dumpsys display`, а не `wm size`);
- работает с `mcp` 1.x и 2.x (`FastMCP` / `MCPServer`) — совместимость внутри `server.py`;
- опциональная **веб-студия** `adb-mcp-web` (extra `web`): ручное управление устройством и запуск
  QA-агента в браузере — на тех же тулзах и с теми же guardrails.

> Пошаговый запуск, стек, подключение к MCP-клиенту и как «закинуть промт» — в [GUIDE.md](GUIDE.md).
> Здесь ниже — описания тулзов, форматы ответов, коды ошибок и детали сжатия UI-дерева.

---

## Быстрый старт

```bash
# 1. зависимости (uv сам создаст .venv и поставит проект как editable)
uv sync                 # сервер + тесты
uv sync --extra qa      # + openai SDK для examples/qa_agent.py
uv sync --extra web     # + fastapi/uvicorn/openai для веб-студии adb-mcp-web

# 2. устройство должно быть видно adb
adb devices -l
# emulator-5554  device product:sdk_gphone64_x86_64 model:sdk_gphone64_x86_64 device:emu64xa transport_id:1

# 3. запуск сервера
uv run adb-mcp --allowed-packages "com.android.*,com.example.*"
uv run adb-mcp --transport sse --host 127.0.0.1 --port 8000
```

### Конфиг MCP-клиента (stdio)

```json
{
  "mcpServers": {
    "adb-mcp": {
      "command": "uv",
      "args": [
        "run", "--directory", "/absolute/path/to/adb-mcp",
        "adb-mcp", "--allowed-packages", "com.android.*"
      ],
      "env": { "ADB_MCP_LOG_LEVEL": "INFO" }
    }
  }
}
```

Вариант без `uv` (уже активированный `.venv`):

```json
{
  "mcpServers": {
    "adb-mcp": {
      "command": "/absolute/path/to/adb-mcp/.venv/bin/python",
      "args": ["-m", "adb_mcp.server", "--allowed-packages", "com.android.*"]
    }
  }
}
```

### Конфиг MCP-клиента (SSE)

```bash
uv run adb-mcp --transport sse --host 127.0.0.1 --port 8000
```

```json
{
  "mcpServers": {
    "adb-mcp": { "type": "sse", "url": "http://127.0.0.1:8000/sse" }
  }
}
```

> **Почему в браузере ничего не открывается.** `adb-mcp` — это MCP-сервер. По умолчанию транспорт
> `stdio`: JSON-RPC по stdin/stdout MCP-клиента, HTTP-порт вообще не поднимается (`--host`/`--port`
> не действуют). На SSE-канале маршруты ровно такие (проверено): `GET /` → 404,
> `GET /sse` → бесконечный `text/event-stream` (браузер просто «висит»), POST `/messages/`,
> `/mcp` и `/docs` отсутствуют. Страница интерфейса в браузере — у веб-студии:
> `http://127.0.0.1:8080/` (раздел «Веб-студия» ниже). При старте сервер печатает эту подсказку
> в логи (`transport_hint`).

> `device_id` везде опционален: если устройство одно, можно передать `""` — сервер выберет его сам.
> Если устройств несколько, тулз вернёт `ambiguous_device` со списком serial-ов.

---

## Тулзы (ровно 12)

| Тулз | Аргументы | Что делает / что возвращает |
|------|-----------|----------------------------|
| `list_devices` | — | `[{"serial","state","model","product","ready"}]`, состояние adb-устройств |
| `get_ui_tree` | `device_id=""`, `only_interactive=False` | Сжатое UI-дерево: 1 строка = 1 элемент, индексы `#1…#N`, центр `[cx,cy]`, заголовок `# screen 2400x1080 rotation 90°`, статистика сжатия. Кэширует индексы для `tap_element` |
| `tap_element` | `device_id=""`, `index=0`, `query=""`, `nth=1`, `with_ui=False` | Тап по элементу `#N` из последнего `get_ui_tree` **или по тексту**: `query` — подстрока в text/content-desc/resource-id, сервер сам снимает дамп, ранжирует совпадения (кликабельные → точные → короткие подписи) и тапает центр; `nth` — какой по счёту совпавший элемент |
| `tap` | `device_id=""`, `x`, `y`, `with_ui=False` | Тап по сырым координатам (когда индекс неизвестен) |
| `swipe` | `device_id=""`, `start_x`, `start_y`, `end_x`, `end_y`, `duration_ms=300`, `with_ui=False` | Жест прокрутки/свайпа |
| `input_text` | `device_id=""`, `text`, `with_ui=False` | Ввод текста (белый список ASCII-символов, кап 200) |
| `press_key` | `device_id=""`, `key="BACK"`, `with_ui=False` | Кнопка: `HOME, BACK, ENTER, RECENTS, POWER, MENU, TAB, DELETE, VOLUME_UP, VOLUME_DOWN` |
| `get_screenshot` | `device_id=""`, `max_height=None`, `quality=None` | JPEG в base64 + размеры `source_size`/`output_size`; по умолчанию — значения сервера (`--screenshot-max-height` 720 / `--screenshot-quality` 75), кламп 120…4096 и 30…95; опционально сохраняет файл |
| `get_logcat` | `device_id=""`, `package_name`, `level="E"`, `lines=50` | Логи пакета по `--pid` + отдельный блок FATAL/crash из crash-буфера |
| `get_app_metrics` | `device_id=""`, `package_name` | `total_pss_mb`, native/dalvik heap, `pid`, `foreground` + `activity` (только когда пакет на переднем плане); если процесс не запущен — `not_running` |
| `launch_app` | `device_id=""`, `package_name`, `with_ui=False` | Запуск: `monkey` → фолбэк `am start` на резолвленный LAUNCHER-активность |
| `force_stop_app` | `device_id=""`, `package_name` | `am force-stop` |

Формат ответа: компактный JSON-«конверт».

```json
{"ok": true,  "data": {...}, "meta": {"cache_invalidated": false, "truncated": false, "approx_chars": 412}}
{"ok": false, "error": {"code": "stale_element", "message": "...", "hint": "вызови get_ui_tree(...)", "details": {...}}}
```

Тулз `get_ui_tree` отдаёт готовый **текст** (не JSON) — он и есть самый «дешёвый» по токенам ответ.

### Два быстрых пути: агент делает вдвое меньше шагов

Каждый шаг агента — это дамп экрана (~3 с на реальном телефоне) плюс ответ модели (~1–3 с),
поэтому сокращать нужно не время adb, а **число шагов**.

| Быстрый путь | Как экономит |
|---|---|
| `tap_element(query="Поиск")` | сервер ищет подстроку в `text`/`content-desc`/`resource-id` (регистр не важен, кликабельные и точные совпадения — раньше) и тапает центр. Один вызов вместо `get_ui_tree` + `tap_element(index)`; `nth=2` берёт второй совпавший. Если ничего не найдено — `element_not_found` с полем `details.candidates` (первые подписи экрана) |
| тот же `query` по свежему дереву | если дамп уже есть в кэше (был `get_ui_tree` или `with_ui`), поиск идёт по нему и **дамп не снимается**: 0.14 с вместо 2.9–3.4 с на реальном телефоне. В `detail.source` видно, откуда узлы: `cached_tree` или `fresh_dump` |
| `with_ui=true` у `tap`/`tap_element`/`swipe`/`input_text`/`press_key`/`launch_app` | свежее интерактивное дерево (те же `#N` и `center=(cx,cy)`) приходит **в том же ответе**: следующий тап модель делает сразу, отдельный `get_ui_tree` не нужен. Дерево заодно обновляет кэш индексов — то есть следующий `query`-тап будет бесплатным |

Дамп экрана и чтение размеров экрана внутри сервера идут параллельно (`asyncio.gather`),
а не последовательно. Любой mutating-тулз сбрасывает кэш, поэтому `query` после действия
снова снимает свежий дамп — «протухшее» дерево не тапается.

Осторожно с `with_ui`: он стоит ~3 с дампа, и на каждом действии он дороже экономии шагов
(замер — ниже в разделе про QA-агента: 111.2 с вместо 74.9 с). Ставьте его только там, где
следующий шаг модели нужен по только что открывшемуся экрану.

---

## Сжатие UI-дерева: до и после

Сырой `uiautomator dump` экрана Настроек Pixel 8a (API 34): **85 узлов, 30 583 байта**.
Из них осмысленных элементов — 13. Ответ `get_ui_tree(only_interactive=True)`:

```text
# только интерактивные элементы; tap_element(device_id, index) по #N
# device emulator-5554
# screen 1080x2400
#1 [Box] "Search settings" id=com.android.settings:id/search_action_bar center=(540,173) bounds=[42,105][1038,242] clickable
#2 [Btn] center=(126,173) bounds=[53,105][200,242]
#3 [Scroll] id=com.android.settings:id/main_content_scrollable_container center=(540,1310) bounds=[0,284][1080,2337] scrollable
#4 [Box] "Battery" center=(540,379) bounds=[0,284][1080,474] clickable
#5 [Box] "Storage" center=(540,589) bounds=[0,474][1080,705] clickable
#6 [Box] "Sound & vibration" center=(540,820) bounds=[0,705][1080,936] clickable
#7 [Box] "Display" center=(540,1051) bounds=[0,936][1080,1167] clickable
#8 [Box] "Wallpaper & style" center=(540,1282) bounds=[0,1167][1080,1398] clickable
#9 [Box] "Accessibility" center=(540,1513) bounds=[0,1398][1080,1629] clickable
#10 [Box] "Security & privacy" center=(540,1744) bounds=[0,1629][1080,1860] clickable
#11 [Box] "Location" center=(540,1975) bounds=[0,1860][1080,2091] clickable
#12 [Box] "Safety & emergency" center=(540,2206) bounds=[0,2091][1080,2322] clickable
# kept 13 / raw nodes 85 | удалено: 11 контейнеров, 9 декоративных, 5 невидимых
# размер: raw 30583 B → 1360 B (-95.6%)
```

`get_ui_tree()` (полный режим) на том же экране: **30583 B → 3073 B (−90.0 %), 32 элемента**.

Как это достигается:

- выкидываются невидимые и офскрин-узлы, `drawing-order`/`hint`/`index`-шум и служебный хвост adb;
- пустые контейнеры (`FrameLayout`/`LinearLayout`/`ViewGroup` без `text`/`content-desc` и без интерактивности)
  удаляются, а полезные дети «всплывают» к ближайшему значимому предку; `scrollable`-обёртки сохраняются;
- кликабельный контейнер с единственным текстовым потомком схлопывается в один элемент
  (одна строка списка = одна строка ответа, тап по всей строке);
- в режиме `only_interactive=True` кликабельная строка без собственного текста получает подпись
  содержательного потомка (`"Battery"`, `"Display"`), поэтому агенту не нужны скриншоты, чтобы понять список;
- `password="true"` никогда не отдаётся как текст; `resource-id` сам по себе контейнер не «спасает»;
- кап `--ui-max-nodes` (120) с явной пометкой в ответе, если дерево огромно.

На тестовых фикстурах (`tests/fixtures/`): `8914 B → 1199 B (−86.5 %)`, `24205 B → 2917 B (−87.9 %)`,
`13040 B → 2041 B (−84.3 %)`.

---

## Координаты, размеры экрана и поворот

- Размеры экрана сервер берёт из **активного viewport'а** (`dumpsys display --short`):
  `DisplayViewport{… isActive=true, orientation=1, logicalFrame=Rect(0, 0 - 2400, 1080)}`.
  `adb shell wm size` отдаёт **физический** размер панели и про поворот молчит (на повернутом
  Pixel 8a он по-прежнему `1080x2400`), поэтому как источник истины viewport надёжнее.
- `ScreenInfo(width, height, density, rotation, natural_width, natural_height)`: `width/height` —
  рабочая система координат для тапов и офскрин-фильтра, `natural_*` — физический размер из `wm size`.
  Если `dumpsys display` недоступен или не парсится — фолбэк на `wm size` с предупреждением в логе.
- Кэш размеров живёт **10 с** (`_SCREEN_CACHE_TTL`); `get_ui_tree` перечитывает их вместе со свежим
  дампом, а `tap`/`swipe` перечитывают один раз, если точка оказалась «вне экрана» — иначе законный
  тап в ландшафте отклонялся бы из-за портретного кэша.
- Ориентация видна агенту в заголовке выдачи: `# screen 2400x1080 rotation 90°`.
- Координаты проверяет сервер, а не устройство: `adb shell input tap 2200 500` на портретном экране
  молча возвращает код 0, поэтому вне экрана тулз честно отдаёт `invalid_args` с `details.screen`.
- Скриншот, UI-дерево и тапы живут в одной системе координат — это проверяет интеграционный тест
  `test_screen_size_comes_from_active_viewport_not_wm_size` (PNG-размер == размеры экрана, ни один
  узел дампа не выходит за границы).

---

## Ошибки: код + подсказка для LLM

Никаких traceback-ов в ответе: каждая ошибка — компактный JSON с `code`, `message`, `hint`.

| `code` | Когда возникает | Что делает подсказка |
|--------|-----------------|----------------------|
| `adb_not_found` | `adb` не найден в PATH и не задан `--adb-path` | указать путь/установить platform-tools |
| `spawn_failed` | процесс adb не запустился | проверить путь к adb и права |
| `timeout` | команда не уложилась в таймаут | увеличить `--timeout` / `--ui-timeout`, проверить устройство |
| `no_devices` | `adb devices` пуст | запустить устройство/эмулятор, `adb wait-for-device` |
| `ambiguous_device` | устройств несколько | передать `device_id` из `list_devices` |
| `device_not_found` | такого `device_id` нет | список доступных serial-ов в подсказке |
| `device_offline` / `device_unauthorized` | adb-состояние устройства | переподключить/подтвердить отладку на экране телефона |
| `device_not_ready` | boot ещё не завершён | подождать `sys.boot_completed=1` |
| `permission_denied` | `input`/`pm` запрещены (например API-ограничения) | что разрешено на этом устройстве |
| `command_failed` / `shell_exception` | adb вернул ненулевой rc / Java-exception | stdout/stderr в `details` |
| `ui_dump_failed` | `uiautomator dump` не удался (экран анимируется/secure) | повторить, отключить анимации, не дампит secure-экраны |
| `screenshot_failed` | screencap пуст (DRM/secure-экран) | не снимать защищённый контент |
| `unsupported_input` | в тексте не-ASCII или слишком длинно | только латиница/цифры, кап 200 |
| `invalid_args` | неверный `key`, `index`, `nth`, координаты вне экрана, `index`+`query` вместе | допустимые значения прямо в подсказке |
| `package_not_allowed` | пакет вне белого списка | как добавить пакет в `--allowed-packages` |
| `package_not_installed` | пакета нет на устройстве | проверить имя пакета |
| `not_running` | приложение не запущено (для logcat/metrics) | `launch_app(...)` |
| `stale_element` | индексы протухли (TTL 120 с или mutating-тулз) | вызвать `get_ui_tree(...)` заново |
| `element_not_found` | `tap_element(query=…)` не нашёл элемент на экране | в `details.candidates` — подписи первых элементов: взять `#N` из `get_ui_tree` или уточнить `query` |
| `launch_failed` | ни `monkey`, ни `am start` не сработали | есть ли у пакета LAUNCHER-активность |
| `parse_failed` | вывод `dumpsys` не распарсился | сырой фрагмент в `details` |

`invalid_args` и лимиты проверяются **до** вызова adb — лишние команды не выполняются.

---

## Guardrails и безопасность

```bash
uv run adb-mcp --allowed-packages "com.android.settings,com.example.*"
# или
export ADB_MCP_ALLOWED_PACKAGES="com.android.settings,com.example.*"
```

- Пустой список → разрешено всё (режим разработки).
- Совпадение: точное или wildcard `*`, регистронезависимо (`com.android.*` покрывает `com.android.settings`).
- Белый список применяется к `launch_app`, `force_stop_app`, `get_logcat` **и** `get_app_metrics`
  (defense-in-depth: чтение `dumpsys` чужого пакета тоже считается доступом).
- Имя пакета валидируется регуляркой (`com.example.app`), поэтому аргументы не могут стать командой.
- `shell=True` не используется нигде: adb вызывается списком аргументов (`ast`-тест
  `test_module_uses_only_parameterised_subprocess_exec` это проверяет).
- `input_text` фильтруется: whitelist `^[A-Za-z0-9 .,:;#@%()+_\-=/]+$`, кап 200 символов,
  пробелы кодируются как `%s`; кириллица/эмодзи → `unsupported_input` (adb `input text` на них падает).
- Капы вывода: `--max-output-bytes` 12 000 B (текст), `--ui-max-bytes` 1.5 MB (дампы),
  48 MB (бинарные данные). `meta.truncated=true` честно сообщает о отсечении.
- `adb shell` часто пишет предупреждения в `stderr` при коде 0 (`Warning: ...`, подсказки `monkey`).
  Сервер различает фатальные строки (`Error:`, `Exception`, `adb:`) и безобидные предупреждения:
  предупреждение не валит команду, оно уходит в лог `warning`; настоящая ошибка при коде 0 — ошибка.
- Фолбэки (UI-дамп в файл, `screencap` через файл) используют уникальные имена в `/sdcard`
  (`<serial>_<pid>_<uuid>`), чтобы параллельные вызовы не перезаписывали чужой временный файл.
- Тяжёлая обработка картинок (Pillow) выполняется вне event loop (`asyncio.to_thread`), чтобы
  большой скриншот не блокировал другие тулзы.
- Логи сервера идут в `stderr` (stdio-транспорт не должен быть загрязнён), уровень — `--log-level` / `-v`,
  кодировка — всегда UTF-8 (`configure_logging`), чтобы русские сообщения не ломались от кодовой страницы консоли.

---

## Конфигурация

| Флаг | ENV | По умолчанию |
|------|-----|--------------|
| `--adb-path` | `ADB_MCP_ADB_PATH` | поиск в `PATH` |
| `--allowed-packages` | `ADB_MCP_ALLOWED_PACKAGES` | пусто (всё разрешено) |
| `--timeout` / `--ui-timeout` | `ADB_MCP_TIMEOUT` / `ADB_MCP_UI_TIMEOUT` | 10 с / 20 с |
| `--max-output-bytes` | `ADB_MCP_MAX_OUTPUT_BYTES` | 12 000 |
| `--ui-max-bytes` | `ADB_MCP_UI_MAX_BYTES` | 1 500 000 |
| `--ui-max-nodes` | `ADB_MCP_UI_MAX_NODES` | 120 |
| `--logcat-max-lines` | `ADB_MCP_LOGCAT_MAX_LINES` | 50 |
| `--screenshot-max-height` / `--screenshot-quality` | `ADB_MCP_SCREENSHOT_MAX_HEIGHT` / `ADB_MCP_SCREENSHOT_QUALITY` | 720 / 75 |
| `--save-screenshots` | `ADB_MCP_SAVE_SCREENSHOTS` | выключено |
| `--work-dir` | `ADB_MCP_WORK_DIR` | `<temp>/adb-mcp` |
| `--transport` | `ADB_MCP_TRANSPORT` | `stdio` |
| `--host` / `--port` | `ADB_MCP_HOST` / `ADB_MCP_PORT` | `127.0.0.1` / `8000` |
| `--log-level` / `-v` | `ADB_MCP_LOG_LEVEL` | `INFO` |

Приоритет: **CLI → env → дефолты**.

У `adb-mcp-web` (веб-студия, extra `web`) те же флаги, но `--host`/`--port` задают **веб-сервер**
по умолчанию `127.0.0.1:8080`, а не SSE-транспорт MCP; добавлены `--device`, `--model`,
`--base-url`, `--max-steps`. Флаг `--transport` ей не нужен: MCP-канал не поднимается.

Скриншоты: base64 JPEG в ответе (при `max_height=720, quality=75` это ~40–90 KB текста).
Аргументы тулза `max_height`/`quality` по умолчанию не заданы — применяются значения сервера
(`--screenshot-max-height` / `--screenshot-quality`); переданные аргументы переопределяют их
и клампятся в 120…4096 px и 30…95 %.
`--save-screenshots` дополнительно пишет `screenshot_<serial>_NNN.jpg` в `--work-dir`.

---

## Пример QA-агента (LLM + adb-mcp)

`examples/qa_agent.py` поднимает adb-mcp как stdio-сервер дочерним процессом, отдаёт модели
описания 12 тулзов и крутит цикл «вызов тулза → результат → следующий шаг», пишется Markdown-отчёт.

```bash
export BASE_URL=https://openrouter.ai/api/v1   # любой OpenAI-совместимый API
export API_KEY=***
export MODEL=openai/gpt-4o-mini

uv run --extra qa examples/qa_agent.py \
  --scenario "Открой Настройки, найди строку Display, открой её и вернись на домашний экран" \
  --device emulator-5554 \
  --max-steps 15 \
  --server-arg=--allowed-packages=com.android.* \
  --out reports/qa.md -v
```

Что делает агент (системный промпт навязывает экономию шагов):

1. `tap_element(query="Display")` — найти и открыть элемент **одним** вызовом; `tap_element(index=#N)` — когда дерево уже в руках;
2. `with_ui=true` у mutating-тулзов — следующая навигация идёт по дереву из того же ответа, отдельный `get_ui_tree` не нужен;
3. `get_ui_tree` — только когда экрана ещё не видел; скриншот — только для визуальной проверки;
4. при ошибке читает `hint` и следует ему.

По умолчанию агент просит модель **без размышлений** (`--thinking off`): на reasoning-моделях
это примерно вдвое быстрее на шаг. `--thinking on` — вернуть reasoning-режим.

### Сколько стоит один шаг агента (замеры на реальном телефоне, Android 16)

| Операция | Время |
|---|---|
| `adb shell uiautomator dump` | **2.7–3.9 с** — главный расход устройства (`exec-out dump /dev/tty` ≈ 2.4 с, `--compressed` 2.79 с, быстрее не выходит) |
| `get_ui_tree` целиком (дамп + сжатие + кэш) | 2.8–3.2 с; дамп и размеры экрана (`wm size`, `dumpsys display --short`, 0.15 с) снимаются **параллельно** |
| `prune_dump` (28–68 KB → ~3.6 KB) | ≈ 0 с |
| `list_devices` / `get_screen` | 0.02 с / 0.15 с |
| `tap_element(index=#N)` по свежему кэшу | 0.12–0.18 с |
| `tap_element(query=…)`, свежего дампа нет — сервер дампит сам | 2.9–3.4 с |
| `tap_element(query=…)`, свежий дамп уже в кэше | **0.14 с** |
| действие с `with_ui=true` (действие + свежее дерево) | 2.7–3.7 с вместо «действие 0.2 с + отдельный `get_ui_tree` 3 с» |
| ответ модели на один tool-call, reasoning включён | 3.39 с (completion 167 токенов) |
| тот же запрос, `--thinking off` | **1.73 с** (54 токена) ≈ ×2 быстрее |
| префикс 117 токенов (пустая история) | 0.22 с |
| префикс ~28K токенов (9 полных UI-деревьев в истории) | 0.66 с |

Итог по шагам: «навигация» классическим путём = два вызова тулзов и **два** ответа модели
(`get_ui_tree` 2.6 с + `tap` 0.15 с + 2 × 1.7 с) ≈ 6–7 с. Быстрым путём это один вызов
и один ответ модели: 4.5–5 с, а если дерево уже свежее (после `with_ui`) — **~1.9 с**.

Важный вывод из живых прогонов (один сценарий на 18 шагов на Redmi Note 13 Pro+, одна и та же
модель): **`with_ui` на каждом действии дороже, чем экономия шагов** — 111.2 с и 234K токенов
промпта против 74.9 с и 170K при классическом «`get_ui_tree` + `tap_element(index)`». Ставить
его стоит только там, где следующий шаг выбирается по следующему открывшемуся экрану. Тот же
замер показал и цену длинного префикса: 9 полных UI-деревьев в истории — это +0.44 с на каждый
ответ модели (0.22 с → 0.66 с), поэтому лишние дампы в истории агенту не нужны.

Отчёт (`reports/qa.md`): таблица шагов с итогами, список ошибок с подсказками, последнее сжатое
UI-дерево, сохранённые JPEG-скриншоты (`reports/qa_screenshots/`), суммарные токены промпта.
Без `API_KEY` скрипт честно завершается с объяснением, а не «притворяется» агентом.

### Реальный прогон (образец в `examples/sample_qa_report.md`)

Сценарий: «открой Настройки → тапни Display → BACK → тапни Battery → скриншот → logcat → метрики → домой»,
`--max-steps 15`, `--allowed-packages com.android.*`, модель с tool-calling через OpenAI-совместимый API:

| Шаг | Тулз | Итог |
|-----|------|------|
| 1 | `list_devices` | `emulator-5554 (device)` |
| 2 | `launch_app` | `monkey → com.android.settings/.Settings` |
| 3 | `get_ui_tree(only_interactive=True)` | 13 элементов, `30583 B → 1383 B (−95.5 %)` |
| 4 | `tap_element(index=7)` | `text="Display"`, центр `[540, 1049]` |
| 5 | `get_ui_tree` | страница Display: 27 элементов, `20313 B → 2670 B (−86.9 %)` |
| 6 | `press_key(BACK)` | назад к списку |
| 7-8 | `get_ui_tree` + `tap_element(index=4)` | `text="Battery"`, центр `[540, 378]` |
| 9 | `get_screenshot` + `get_logcat` + `get_app_metrics` (модель вызвала их одним ходом) | JPEG `[324,720]` 16 712 B; `fatal_found=false`; `total_pss_mb=65.1`, `activity=com.android.settings/.SubSettings`, `foreground=true` |
| 10-11 | `get_ui_tree` + `press_key(HOME)` | экран Battery → домашний экран |

**14 шагов, 14 успешных, ни одного `stale_element`** — агент сам держал индексы свежими,
тапал по подписям (`Display`, `Battery`), а не по координатам, и в выводе описал содержимое
экрана Battery (100 % / Charged, Battery Saver Off, переключатель `switch_widget`).

---

## Веб-студия `adb-mcp-web` (extra `web`)

Вторая точка входа — одностраничная **«мини-студия»** в браузере: слева живой кадр экрана и
руки (тап по картинке, свайпы, BACK/HOME/ENTER, ввод текста, запуск/остановка пакета),
посередине сжатое UI-дерево с кнопкой «тап» у каждого `#N`, справа запуск QA-агента по сценарию
с лентой шагов и ссылкой на `report.md`.

![Ручной режим мини-студии: кадр экрана устройства (здесь emulator-5554), тап по картинке, тап по `x,y`, BACK/HOME/ENTER/RECENTS/POWER, свайпы, ввод текста, запуск и остановка пакета](video/web_studio_manual.png)

![QA-агент мини-студии: промт из начала этого README, состояние `completed · шагов 19`, ссылка на `report.md`, лента шагов (ответ модели и `get_ui_tree` с ценами карточек) и список прогонов](video/web_studio_agent.png)

Скриншоты сняты в узком окне: при ширине ≤ 1150 px колонки складываются в одну (в этом же режиме
страница работает на телефоне), на широком экране те же панели стоят в три колонки. Кадр устройства
в первом скриншоте — настоящий, снят кнопкой «снять экран» (`POST /api/screen`), а лента шагов во
втором — replay реального прогона `runs/20261130-173128-da78/`.

MCP-сервер для неё **не нужен**: веб-слой вызывает те же методы `AdbTools` прямо в процессе
(тот же цикл, что в `examples/qa_agent.py`, но без MCP-канала). Значит guardrail
`--allowed-packages`, капы вывода, валидация координат и envelope ошибок
`{"ok": false, "error": {code, message, hint, details}}` здесь ровно те же, что у MCP-тулзов.

```bash
uv sync --extra web

$env:BASE_URL="http://192.168.10.132:8080/v1"   # любой OpenAI-совместимый API
$env:API_KEY="***"
$env:MODEL="qwen3.8-flash-next-iq3_xxs"

uv run adb-mcp-web --device emulator-5554 --allowed-packages "com.android.*" --max-steps 15
# веб-студия: http://127.0.0.1:8080  (OpenAPI: /api/docs)
```

`adb-mcp-web` принимает все флаги adb-mcp (`--allowed-packages`, `--work-dir`, `--ui-max-nodes`,
`--verbose`, …); `--host`/`--port` здесь задают **веб-сервер** (по умолчанию `127.0.0.1:8080`),
а не SSE-транспорт MCP. Флагов `--api-key` нет: ключ берётся из `API_KEY`/`OPENAI_API_KEY`
или из поля формы. `--model`/`--base-url`/`--max-steps` задают значения по умолчанию для прогонов.

| Эндпоинт | Что делает |
|---|---|
| `GET /` | страница студии (чистый HTML + встроенные CSS/JS, работает офлайн, без CDN) |
| `GET /api/health`, `GET /api/config` | виден ли adb и устройства; guardrail, лимиты, модель, `has_api_key` |
| `GET /api/devices`, `GET /api/packages?third_party=` | `list_devices`; пакеты **только из белого списка** (`hidden_by_guardrail` показывает, сколько скрыто) |
| `GET /api/ui?only_interactive=` | `get_ui_tree` — те же `#N` и `center=(cx,cy)`, что видит MCP-клиент |
| `POST /api/screen` → `GET /api/screen.jpg` | кадр экрана (PNG → JPEG, клампится `--screenshot-max-height`) |
| `POST /api/actions/tap`, `tap_element`, `swipe`, `key`, `text`, `launch`, `stop` | ручные действия теми же 12 тулзами (`device_id` выбирает сервер) |
| `POST /api/runs` | старт QA-агента: `{scenario, device, max_steps, model, base_url, api_key, vision}` |
| `GET /api/runs`, `GET /api/runs/{id}` | список прогонов и детали (шаги из `steps.jsonl`) |
| `POST /api/runs/{id}/cancel` | отменить прогон |
| `GET /api/runs/{id}/report`, `.../screenshot/{name}` | `report.md` и снимки шагов |
| `GET /api/runs/{id}/events` | SSE-поток: `status`, `thinking`, `step`, `log`, `done` (с replay записанных шагов) |

Устройство выбирается по приоритету: serial из списка на странице (он же уходит в `?device=` и в тело
ручных действий) → `device` в `POST /api/runs` → серверный дефолт `--device` / `ADB_MCP_DEVICE`
(`GET /api/config` → `default_device`; страница предвыбирает его и подписывает первый пункт
«авто (<serial>)»). При нескольких устройствах без серверного дефолта первый пункт подписан
«авто — выбери устройство (подключено N)», а запросы на «авто» дают `ambiguous_device` с подсказкой
про список и `--device`.

Артефакты прогона — `<work_dir>/runs/<run_id>/` (`run.json`, `steps.jsonl`,
`screenshots/step-NN.jpg`, `report.md`). Снимок экрана для `<img>` кэдрируется в
`<work_dir>/web/latest_<serial>.jpg`. По умолчанию `work_dir` — временной каталог, так что для
артефактов в проекте передавайте `--work-dir .`.

`GET /api/packages` по умолчанию отдаёт **сторонние** пакеты (`adb shell pm list packages -3`),
`?third_party=false` — все установленные. Если белый список покрывает только системные пакеты
(например `com.android.*`), сторонний список окажется пустым: страница студии в этом случае
подставляет установленные пакеты, которые guardrail всё равно пропускает. В белый список нужно
включать пакеты тех приложений, которые реально тестируются: `--allowed-packages
"com.android.*,com.google.android.*,com.yourcompany.*"` — иначе и `launch`, и `GET /api/packages`
упрётся в `package_not_allowed`/пустой список (`hidden_by_guardrail` показывает, сколько скрыто).

`vision` по умолчанию выключен: модель ходит по сжатому UI-дереву, снимки нужны только интерфейсу
(checkbox «снимки экранов агенту» включает их передачу). Схемы function-calling строятся из
сигнатур и docstring-ов самих методов `AdbTools` (`build_tool_schemas`), поэтому описание тулзов
в студии не может разойтись с MCP-описанием; `device_id` из схемы скрыт — модель не может
указать чужой serial: устройство, выбранное сервером (`--device`, `ADB_MCP_DEVICE` или параметр
`device` запроса), подставляется в каждый вызов тулза. При двух подключённых устройствах и
неуказанном `--device` прогон честно завершится с `ambiguous_device`.

Что гарантируют тесты `tests/test_web_app.py` (49 тестов, фейковые adb и LLM):

- API-ключа нет ни в `GET /api/config` (только булев `has_api_key`), ни в `run.json`, ни в логах;
- `run_id`, имена снимков и serial в имени файла кадра валидируются: `../`, `/`, `..\`, `:` и
  абсолютные пути отбиваются на уровне 400/404, файл вне `work_dir` не создаётся;
- guardrail действует в трёх местах: список пакетов, ручные `launch`/`stop`, цикл агента
  (запретный пакет возвращается как шаг с `package_not_allowed`, adb до него не добирается);
- офскрин-тап и неизвестный ключ не доходят до adb; `input_text` с кириллицей → `unsupported_input`;
- цикл агента доходит до `report.md` и снимков, упирается в `max_steps` (`step_limit`), честно
  отчитывается об отказе LLM (`llm_error`) и об отсутствии ключа (`missing_api_key`);
- быстрый путь законен: `tap_element(query="…")` без `index` проходит валидацию аргументов и
  доходит до `adb input tap`, а аргументы модели приводятся к типам схемы (`"false"` → `False`);
- клик по превью экрана пересчитывается в пиксели экрана устройства (не в пиксели уменьшенной
  картинки) и не выходит за границы экрана; при `vision=True` подпись к снимку сообщает модели
  размер превью, размер экрана и коэффициент пересчёта;
- `report.md` описывает уже терминальное состояние прогона (не «running») с длительностью и кодом
  ошибки; страница студии склеивает query-параметры корректно (`?device=`, а не `&device=`);
- serial подключённого устройства подставляет сервер: при двух устройствах каждый шаг агента всё
  равно уходит на нужный `adb -s <serial>`, а без указанного устройства прогон честно падает с
  `ambiguous_device`, а не выбирает цель наугад; и страница, и ответы API подсказывают, где выбрать
  устройство (подпись «авто — выбери устройство (подключено N)», `hint` про список и `--device`);
- ни один модуль веб-слоя не использует `subprocess`/`shell=True` (AST-проверка).

---

## Тесты

```bash
uv sync --extra web                # нужно для тестов веб-студии (иначе 49 тестов пропускаются)
uv run pytest -q -m "not device"   # юнит-тесты: устройство не нужно
uv run pytest -m device -q         # интеграционные: нужен живой adb-девайс
uv run ruff check .                # линтер
```

Интеграционные тесты берут устройство из `ADB_MCP_TEST_DEVICE` (иначе первый serial из `adb devices`)
и пропускаются, если устройства нет. Пример с эмулятором Android Studio:

```bash
 emulator -avd Pixel_8a_API_34 -no-snapshot-load -no-window -gpu swiftshader_indirect &
export ADB_MCP_TEST_DEVICE=emulator-5554
uv run pytest -m device -q
```

Что покрыто (255 тестов: 244 юнит + 11 на устройстве):

- `test_ui_pruner.py` — координаты из `bounds`, фильтрация контейнеров/декоративных/невидимых,
  схлопывание клик-строк, заимствование подписей, индексы `#1…#N`, кэш и TTL, кап узлов,
  пароли не утекают, сжатие > 70 %, честная статистика байтов в последней строке,
  офскрин-фильтр и строка `# screen … rotation 90°` в ландшафте;
- `test_adb_client.py` — парсеры (`adb devices -l`, `dumpsys meminfo`, activities, logcat в форматах
  threadtime/brief, crash-блоки с капом 25 строк и продолжением поиска), viewport из `dumpsys display`
  (включая выбор активного дисплея), размеры экрана и их TTL-кэш, размеры тапов после поворота,
  фолбэки UI-дампа и screencap (уникальные пути), маппинг adb-текстов в коды ошибок,
  `stderr`-предупреждение при коде 0, таймауты, `monkey → am start`;
- `test_config.py` — guardrails и wildcard, клампы лимитов (в т. ч. `None` → значения сервера),
  приоритет CLI над env, `resolved_adb`;
- `test_server_tools.py` — все 12 тулзов зарегистрированы со схемами, каждый тулз на фейковом
  клиенте: кэш индексов и `stale_element`, JPEG/ресайз/сохранение скриншота, дефолты скриншота
  из настроек сервера и их переопределение аргументами, `get_ui_tree` требует свежие размеры экрана,
  guardrails, конверты ошибок, вызов через `app.call_tool`, тап по `query`/`nth` (`element_not_found`
  с `details.candidates`, `INVALID_ARGS` на `index`+`query`) и cache-first: `source=cached_tree`
  без нового дампа, `fresh_dump` — когда кэша нет;
- `test_qa_agent.py` — разбор ответов тулзов, построение схем для OpenAI, отчёт (без сети),
  флаг `--thinking` и промпт, который знает цену `with_ui`;
- `test_web_app.py` (extra `web`) — REST/SSE веб-студии, хранилище прогонов и цикл QA-агента:
  ключ не светится в API/файлах/логах, `run_id` и имена снимков не дают выйти за `work_dir`,
  guardrail держит список пакетов, ручные действия и цикл агента, отчёт строится по терминальному
  состоянию, UI-страница работает офлайн и склеивает query-параметры корректно;
- UTF-8 регрессия — `test_server_logs_stay_utf8_under_windows_codepage`: серверные логи остаются
  читаемой кириллицей даже при `PYTHONIOENCODING=cp866`;
- `test_device_integration.py` (`-m device`) — живой эмулятор: дамп → тап по `#N` → дерево изменилось,
  свайп, клавиши, скриншот, размеры экрана == активный viewport устройства (и == PNG-скриншот),
  запуск/метрики/logcat/force-stop, guardrails, QA-сценарий.

---

## Структура проекта

```
adb-mcp/
├── pyproject.toml            # uv + hatchling, extras: qa, web, dev; маркер pytest device
├── README.md
├── GUIDE.md                  # пошаговый путь: от установки до работающего агента
├── src/adb_mcp/
│   ├── __init__.py
│   ├── config.py             # Settings, guardrails, CLI/env, клампы лимитов
│   ├── adb_client.py         # транспорт adb (без shell=True), ошибки, парсеры, фолбэки
│   ├── ui_pruner.py          # сжатие UI-дерева + кэш {device_id: {index: (cx, cy, meta)}}
│   ├── server.py             # 12 MCP-тулзов, envelope ответов, класс AdbTools, main()
│   └── web/                  # веб-студия (extra web): REST + SSE поверх тех же AdbTools
│       ├── app.py            # FastAPI, эндпоинты, CLI adb-mcp-web, envelope ошибок
│       ├── runner.py         # цикл QA-агента: LLM ⇄ тулзы, шаги, снимки, SSE
│       ├── storage.py        # runs/<run_id>/, steps.jsonl, report.md, валидация имён
│       └── static/index.html # страница студии: HTML + встроенные CSS/JS, работает офлайн
├── examples/
│   ├── qa_agent.py             # LLM-агент (openai SDK) + Markdown-отчёт
│   └── sample_qa_report.md     # образец отчёта реального прогона на эмуляторе
├── video/                      # ассеты README: GIF живого прогона + 2 скриншота мини-студии
│                               # (mp4-запись экрана в .gitignore)
├── runs/                       # прогоны веб-студии при --work-dir . (в .gitignore)
└── tests/
    ├── conftest.py           # фикстуры дампов и фейковый subprocess
    ├── fixtures/*.xml        # реалистичные дампы (67/34/24 узла)
    └── test_*.py
```

---

## Известные ограничения

- `input text` в adb не принимает не-ASCII (кириллица, эмодзи, CJK) — это ограничение Android,
  поэтому тулз честно возвращает `unsupported_input`. Для такого текста нужен IME-хелпер или `adb keyboard`.
- Прошивки MIUI/HyperOS (Redmi/Xiaomi) запрещают adb-инжект событий:
  `tap`/`swipe`/`input_text`/`press_key` отдают `permission_denied`
  (`SecurityException: Injecting input events requires … INJECT_EVENTS`, в веб-студии — HTTP 403).
  Лечится отдельным переключателем «Отладка по USB (Настройки безопасности)» /
  `USB debugging (Security settings)`; Xiaomi требует аккаунт, SIM-карту и интернет, после
  включения телефон нужно отключить и подключить снова. На эмуляторе этого ограничения нет.
- `uiautomator dump` иногда не успевает дождаться idle-состояния экрана (анимации/скролл) →
  `ui_dump_failed`; повторный вызов обычно succeeds. В интеграционных тестах дамп повторяется до 3 раз.
- На погасшем/уснувшем экране дамп возвращает `null root node` (тоже `ui_dump_failed`): tests
  с маркером `device` будят экран фикстурой `keep_device_awake`, вручную — `adb shell input keyevent 224`
  и `adb shell wm dismiss-keyguard`.
- Secure/DRM-экраны (Banking, DRM-видео, экран разблокировки с паролем) дамбятся пустыми и не снимаются.
- Контент внутри `WebView`/Flutter/SurfaceView в UI-дерево не попадает — там нужен скриншот.
- `get_logcat`/`get_app_metrics` требуют, чтобы приложение было запущено (PID): иначе `not_running`
  с подсказкой вызвать `launch_app`.
- Кэш индексов живёт в памяти процесса сервера (TTL 120 с) и инвалидируется mutating-тулзами;
  при перезапуске сервера индексы теряются — нужен свежий `get_ui_tree`.
