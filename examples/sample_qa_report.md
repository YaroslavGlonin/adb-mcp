# Отчёт QA-агента (adb-mcp)

- Сценарий: **Открой приложение Настройки (com.android.settings). Тапни строку Display по индексу и посмотри сжатое UI-дерево этой страницы. Вернись на уровень назад (press_key BACK) и тапни строку Battery. Сделай скриншот для визуальной проверки, посмотри logcat уровня E и метрики приложения (пока оно на переднем плане). Затем вернись на домашний экран. В конце опиши, что находится на экране Battery, какие ошибки нашлись в logcat и сколько памяти занимает приложение.**
- Модель: `qwen3.8-flash-next-iq3_xxs`
- Устройство: `emulator-5554`
- Шагов выполнено: 14 (успешных: 14)
- Время: 34.8 с
- Токенов промпта (суммарно по запросам): 71005
- Создан: 2026-11-28T23:53:20

## Шаги

| # | Тулз | Аргументы | Итог |
|---|------|-----------|------|
| 1 | `list_devices` | `{}` | ok: emulator-5554 (device) |
| 2 | `launch_app` | `{"device_id": "emulator-5554", "package_name": "com.android.settings"}` | ok: {"package_name": "com.android.settings", "method": "monkey", "component": null, "current_activity": "com.android.settings/.Settings"} |
| 3 | `get_ui_tree` | `{"device_id": "emulator-5554", "only_interactive": true}` | ok: # только интерактивные элементы; tap_element(device_id, index) по #N \| # device emulator-5554 \| # screen 1080x2400 \| #1 [Box] "Search settings" id=com.and… |
| 4 | `tap_element` | `{"device_id": "emulator-5554", "index": 7}` | ok: {"index": 7, "class": "android.widget.LinearLayout", "text": "Display", "center": [540, 1049]} |
| 5 | `get_ui_tree` | `{"device_id": "emulator-5554"}` | ok: # tap_element(device_id, index) — по номеру #N \| # device emulator-5554 \| # screen 1080x2400 \| #1 [Scroll] id=com.android.settings:id/content_parent cente… |
| 6 | `press_key` | `{"device_id": "emulator-5554", "key": "BACK"}` | ok: {"key": "BACK"} |
| 7 | `get_ui_tree` | `{"device_id": "emulator-5554", "only_interactive": true}` | ok: # только интерактивные элементы; tap_element(device_id, index) по #N \| # device emulator-5554 \| # screen 1080x2400 \| #1 [Box] "Search settings" id=com.and… |
| 8 | `tap_element` | `{"device_id": "emulator-5554", "index": 4}` | ok: {"index": 4, "class": "android.widget.LinearLayout", "text": "Battery", "center": [540, 378]} |
| 9 | `get_screenshot` | `{"device_id": "emulator-5554", "max_height": 720, "quality": 70}` | ok: [324, 720] JPEG 16712 B (base64 22284 символов) |
| 9 | `get_logcat` | `{"device_id": "emulator-5554", "level": "E", "package_name": "com.android.settings", "l…` | ok: {"device_id": "emulator-5554", "package_name": "com.android.settings", "pid": 8849, "level": "E", "fatal_found": false, "entries": ["E/ndroid.settings( 8849)… |
| 9 | `get_app_metrics` | `{"device_id": "emulator-5554", "package_name": "com.android.settings"}` | ok: {"device_id": "emulator-5554", "package_name": "com.android.settings", "total_pss_mb": 65.1, "activity": "com.android.settings/.SubSettings", "foreground": t… |
| 10 | `get_ui_tree` | `{"device_id": "emulator-5554"}` | ok: # tap_element(device_id, index) — по номеру #N \| # device emulator-5554 \| # screen 1080x2400 \| #1 [Scroll] id=com.android.settings:id/content_parent cente… |
| 11 | `press_key` | `{"device_id": "emulator-5554", "key": "HOME"}` | ok: {"key": "HOME"} |
| 12 | `get_ui_tree` | `{"device_id": "emulator-5554", "only_interactive": true}` | ok: # только интерактивные элементы; tap_element(device_id, index) по #N \| # device emulator-5554 \| # screen 1080x2400 \| #1 [Scroll] id=com.google.android.app… |

## Ошибки и подсказки

- ошибок не было

## Последнее сжатое UI-дерево

```text
# только интерактивные элементы; tap_element(device_id, index) по #N
# device emulator-5554
# screen 1080x2400
#1 [Scroll] id=com.google.android.apps.nexuslauncher:id/workspace center=(540,1200) bounds=[0,0][1080,2400] scrollable
#2 [Txt] "Sat, Nov 28" desc="Sat, Nov 28" id=com.google.android.apps.nexuslauncher:id/smartspace_card_pager center=(561,294) bounds=[99,159][1023,430] clickable long-clickable
#3 [Txt] "Play Store" desc="Play Store" center=(162,1550) bounds=[57,1414][267,1686] clickable long-clickable
#4 [Txt] "Gmail" desc="Gmail" center=(414,1550) bounds=[309,1414][519,1686] clickable long-clickable
#5 [Txt] "Photos" desc="Photos" center=(666,1550) bounds=[561,1414][771,1686] clickable long-clickable
#6 [Txt] "YouTube" desc="YouTube" center=(918,1550) bounds=[813,1414][1023,1686] clickable long-clickable
#7 [Txt] "Phone" desc="Phone" center=(162,1970) bounds=[76,1873][249,2068] clickable long-clickable
#8 [Txt] "Messages" desc="Messages" center=(414,1970) bounds=[328,1873][501,2068] clickable long-clickable
#9 [Txt] "Chrome" desc="Chrome" center=(666,1970) bounds=[580,1873][753,2068] clickable long-clickable
#10 [Txt] "ICLWorkShift" desc="Predicted app: ICLWorkShift" center=(918,1970) bounds=[832,1873][1004,2068] clickable long-clickable
#11 [Box] desc="Search" id=com.google.android.apps.nexuslauncher:id/search_container_hotse… center=(539,2207) bounds=[75,2125][1004,2290] clickable long-clickable
#12 [Img] desc="Google app" id=com.google.android.apps.nexuslauncher:id/g_icon center=(149,2207) bounds=[86,2144][212,2270] clickable
#13 [Img] desc="Voice search" id=com.google.android.apps.nexuslauncher:id/mic_icon center=(804,2207) bounds=[741,2125][867,2290] clickable
#14 [Btn] desc="Google Lens" id=com.google.android.apps.nexuslauncher:id/lens_icon center=(930,2207) bounds=[867,2125][993,2290] clickable
# kept 14 / raw nodes 34 | удалено: 4 контейнеров, 0 декоративных, 0 невидимых
# размер: raw 13040 B → 2039 B (-84.4%)
```

## Скриншоты

- `reports\qa_screenshots\step_09_get_screenshot.jpg`

## Вывод агента

Все шаги выполнены. Итоговый отчёт:

## 1. Главный экран Настроек (com.android.settings)
Открыт через launcher-активность `com.android.settings/.Settings`. Список пунктов (по интерактивному дереву): Battery #4, Storage #5, Sound & vibration #6, **Display #7**, Wallpaper & style #8, Accessibility #9, Security & privacy #10, Location #11, Safety & emergency #12, плюс поиск `search_action_bar`.

## 2. Страница Display (тап по #7)
Сжатое дерево: 27 узлов из 58 (raw 20 313 B → 2 670 B, −86.9%). Секции и пункты:
- **Brightness**: Brightness level — 83%
- **Lock display**: Lock screen — «Show all notification content»; Screen timeout — «Not set»
- **Appearance**: Dark theme — «Will never turn on automatically» + переключатель `switchWidget` (выключен); Screen saver — «On / Clock»
- **Display size and text** (кликабельный заголовок)
- **Navigation mode** — Gesture navigation
- Toolbar `collapsing_toolbar` с desc «Display» и кнопка «Navigate up»

## 3. Страница Battery (BACK → тап по #4)
Что на экране (скриншот подтверждает: крупный заряд-индикатор зелёного цвета и заголовок Battery):
- **100 %** (`usage_summary`) и подпись **«Charged»**
- **Battery usage** — «View usage since last full charge»
- **Battery Saver** — «Off»
- **Battery percentage** — «Show battery percentage in status bar» + переключатель `switch_widget`
- **Battery widget** — «Add to home screen to see battery levels for your devices»
- Сноски: «Remaining battery life is approximate…», «Items you've used since the last full charge», «Last full charge: 8:17 AM», статус-бар «Battery 100%»
- Дерево: 19 узлов из 44 (15 673 B → 2 075 B, −86.8%)

## 4. Logcat (уровень E, PID 8849)
`fatal_found = false`, крэш-блоков и ANR нет. Всего 2 ошибки-нотификации:
1. `E/ndroid.settings(8849): Not starting debugger since process cannot load the jdwp agent.` — безобидно (эмулятор без JDWP-агента).
2. `E/ScreenResolutionController(8849): No support.` — неподдерживаемый на эмуляторе контроллер разрешения экрана.

Функциональных сбоев не зафиксировано.

## 5. Метрики приложения (пока на переднем плане)
- Activity: `com.android.settings/.SubSettings`, `foreground: true`, PID 8849
- **Total PSS: 65.1 МБ**
- Native heap: 24.7 МБ, Dalvik heap: 4.4 МБ

## 6. Завершение
Нажат HOME — текущий экран: лаунчер `com.google.android.apps.nexuslauncher` (workspace, smartspace «Sat, Nov 28», док Play Store / Gmail / Photos / YouTube, Phone / Messages / Chrome / ICLWorkShift, строка поиска Google). Настройки убраны с переднего плана.
