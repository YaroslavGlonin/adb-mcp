"""Общие фикстуры и подставной subprocess для тестов adb-слоя."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    return FIXTURES_DIR


@pytest.fixture
def sample_dump(fixtures_dir: Path) -> str:
    """Реалистичный дамп экрана Настроек (67 узлов) со служебным хвостом adb."""
    return (fixtures_dir / "sample_window_dump.xml").read_text(encoding="utf-8")


@pytest.fixture
def home_dump(fixtures_dir: Path) -> str:
    """Реалистичный дамп домашнего экрана.launcher (34 узла)."""
    return (fixtures_dir / "home_window_dump.xml").read_text(encoding="utf-8")


@pytest.fixture
def tiny_dump(fixtures_dir: Path) -> str:
    """Компактный детерминированный дамп с известными координатами."""
    return (fixtures_dir / "tiny_window_dump.xml").read_text(encoding="utf-8")


PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    + b"\x00\x00\x00\rIHDR"
    + b"\x00" * 40
    + b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


class FakeStream:
    """Замена asyncio StreamReader: отдаёт данные чанками (можно с задержкой)."""

    def __init__(self, data: bytes, *, chunk: int = 8192, delay: float = 0.0) -> None:
        self._data = data
        self._chunk = chunk
        self._delay = delay
        self.closed = False

    async def read(self, n: int = -1) -> bytes:
        if self._delay:
            # имитирует «зависшую» команду: первый read не возвращает данные долго
            await asyncio.sleep(self._delay)
        if not self._data:
            return b""
        size = self._chunk if n < 0 else min(n, self._chunk)
        chunk, self._data = self._data[:size], self._data[size:]
        return chunk


class FakeProcess:
    """Замена процесса, возвращаемого asyncio.create_subprocess_exec."""

    def __init__(
        self,
        *,
        stdout: bytes = b"",
        stderr: bytes = b"",
        exit_code: int = 0,
        delay: float = 0.0,
    ) -> None:
        self.stdout = FakeStream(stdout, delay=delay)
        self.stderr = FakeStream(stderr, delay=delay)
        self.returncode: int | None = None
        self.killed = False
        self._exit_code = exit_code

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        self.returncode = self._exit_code
        return self._exit_code


class FakeSpawn:
    """Диспетчер подставных процессов: сопоставляет команду adb с откликом.

    ``handler(cmd) -> FakeProcess | None``; вызовы записываются в ``calls``.
    """

    def __init__(self, handler, *, error: Exception | None = None) -> None:
        self.handler = handler
        self.error = error
        self.calls: list[list[str]] = []
        self.processes: list[FakeProcess] = []

    async def __call__(self, *cmd, **kwargs):
        self.calls.append([str(part) for part in cmd])
        assert "shell=True" not in kwargs, "shell=True запрещён"
        assert kwargs.get("stdout") is not None and kwargs.get("stderr") is not None
        if self.error is not None:
            raise self.error
        result = self.handler(self.calls[-1])
        if result is None:
            result = FakeProcess()
        self.processes.append(result)
        return result


@pytest.fixture
def fake_spawn(monkeypatch: pytest.MonkeyPatch):
    """Подменяет create_subprocess_exec в adb_client на управляемый фейк."""
    from adb_mcp import adb_client

    holder: dict[str, FakeSpawn | None] = {"spawn": None}

    def install(handler, *, error: Exception | None = None) -> FakeSpawn:
        spawn = FakeSpawn(handler, error=error)
        holder["spawn"] = spawn
        monkeypatch.setattr(adb_client, "create_subprocess_exec", spawn)
        return spawn

    def current() -> FakeSpawn:
        assert holder["spawn"] is not None, "fake_spawn не установлен"
        return holder["spawn"]

    install.current = current  # type: ignore[attr-defined]
    return install
