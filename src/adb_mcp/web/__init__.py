"""Веб-студия adb-mcp: опциональный слой поверх MCP-сервера (extra ``web``).

Модули:
  * :mod:`adb_mcp.web.storage` — прогоны на диске (``<work_dir>/runs/``) и экспорт Markdown;
  * :mod:`adb_mcp.web.runner`  — цикл QA-агента (LLM + тулзы) и поток событий;
  * :mod:`adb_mcp.web.app`     — FastAPI-приложение и CLI ``adb-mcp-web``.

Веб-слой вызывает те же методы ``AdbTools``, что и MCP-сервер, поэтому guardrail
``--allowed-packages``, лимиты вывода и формат ошибок здесь идентичны MCP-каналу.
"""
