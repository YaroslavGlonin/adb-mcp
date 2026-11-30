"""adb-mcp: MCP-сервер для управления Android-устройствами через ADB."""

from .config import PackageNotAllowedError, Settings, build_settings

__all__ = ["PackageNotAllowedError", "Settings", "build_settings"]
__version__ = "0.1.0"
