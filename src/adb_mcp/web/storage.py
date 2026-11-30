"""Хранилище прогонов веб-студии: ``<work_dir>/runs/<run_id>/``.

Структура прогона::

    runs/20261129-141530-4f2a/
        run.json                 — метаданные и итог
        steps.jsonl              — шаги агента, по одному JSON на строку
        screenshots/step-03.jpg  — снимки экрана
        report.md                — Markdown-отчёт (тот же формат, что у examples/qa_agent.py)

``run_id`` и имена файлов проверяются строго: их присылает браузер, и без валидации
запрос вида ``/api/runs/..%2Fsecrets/screenshot/..%2F..%2Fid`` читал бы произвольный
файл на диске.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from datetime import datetime
from pathlib import Path
from typing import Any

RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{5,63}$")
SCREENSHOT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\.jpg$")

#: Состояния прогона. ``queued``/``running`` — активные, остальные терминальные.
STATES = ("queued", "running", "completed", "failed", "cancelled")
TERMINAL_STATES = ("completed", "failed", "cancelled")

_MAX_SUMMARY_CHARS = 4000


class StorageError(ValueError):
    """Некорректный ``run_id``/имя файла или отсутствующий прогон."""


def validate_run_id(run_id: str) -> str:
    """Возвращает ``run_id``, если он безопасен для использования как имя каталога."""
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise StorageError(
            "run_id должен состоять из букв, цифр, '-' и '_' (6-64 символа, без '/' и '..')"
        )
    return run_id


def validate_screenshot_name(name: str) -> str:
    """Возвращает имя снимка, если это ровно ``<safe-name>.jpg`` без пути."""
    if not isinstance(name, str) or not SCREENSHOT_RE.fullmatch(name):
        raise StorageError("имя снимка экрана должно быть вида step-01.jpg без пути и '..'")
    return name


def new_run_id() -> str:
    """Идентификатор прогона: время + случайный суффикс (устойчив к параллельным запускам)."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return validate_run_id(f"{stamp}-{secrets.token_hex(2)}")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _truncate(value: Any, limit: int = _MAX_SUMMARY_CHARS) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[: limit - 20] + "…[урезано]"


class RunStorage:
    """Файловое хранилище прогонов. Потоки событий и HTTP-обработчики читают те же файлы."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ paths

    def run_dir(self, run_id: str) -> Path:
        return self.root / validate_run_id(run_id)

    def _meta_path(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "run.json"

    def _steps_path(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "steps.jsonl"

    def screenshots_dir(self, run_id: str) -> Path:
        path = self.run_dir(run_id) / "screenshots"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def report_path(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "report.md"

    # ------------------------------------------------------------------- meta

    def create_run(
        self,
        *,
        scenario: str,
        device: str | None,
        model: str,
        base_url: str,
        max_steps: int,
        vision: bool,
    ) -> dict[str, Any]:
        """Создаёт каталог прогона и метаданные. Никогда не сохраняет API-ключ."""
        run_id = new_run_id()
        record = {
            "run_id": run_id,
            "scenario": scenario,
            "device": device,
            "model": model,
            "base_url": base_url,
            "max_steps": max_steps,
            "vision": vision,
            "state": "queued",
            "steps_used": 0,
            "started_at": _now(),
            "finished_at": None,
            "duration_s": None,
            "error": None,
            "screenshot_count": 0,
        }
        self.run_dir(run_id).mkdir(parents=True, exist_ok=False)
        self.screenshots_dir(run_id)
        self._write_meta(record)
        return record

    def _write_meta(self, record: dict[str, Any]) -> None:
        self._meta_path(record["run_id"]).write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def load_run(self, run_id: str) -> dict[str, Any]:
        """Метаданные + шаги прогона. ``StorageError`` — если прогона нет."""
        run_id = validate_run_id(run_id)
        path = self._meta_path(run_id)
        if not path.is_file():
            raise StorageError(f"прогон {run_id} не найден")
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:  # повреждённый run.json не должен ронять UI
            raise StorageError(f"run.json прогона {run_id} повреждён: {exc}") from exc
        record["steps"] = self.load_steps(run_id)
        return record

    def list_runs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Последние прогоны (новые первыми) без шагов: список для веб-UI."""
        runs: list[dict[str, Any]] = []
        if not self.root.is_dir():
            return runs
        for entry in self.root.iterdir():
            if not entry.is_dir() or not RUN_ID_RE.fullmatch(entry.name):
                continue
            meta = entry / "run.json"
            if not meta.is_file():
                continue
            try:
                record = json.loads(meta.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(record, dict) or record.get("run_id") != entry.name:
                continue
            record.pop("steps", None)
            runs.append(record)
        runs.sort(key=lambda item: str(item.get("started_at") or ""), reverse=True)
        return runs[: max(1, limit)]

    def update_run(self, run_id: str, **fields: Any) -> dict[str, Any]:
        record = self.load_run(run_id)
        steps = record.pop("steps")
        record.update(fields)
        self._write_meta(record)
        record["steps"] = steps
        return record

    def finish_run(
        self,
        run_id: str,
        *,
        state: str,
        steps_used: int,
        error: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if state not in TERMINAL_STATES:
            raise StorageError(f"не терминальное состояние: {state}")
        record = self.load_run(run_id)
        started = time.time()
        try:
            started = datetime.fromisoformat(str(record["started_at"])).timestamp()
        except (TypeError, ValueError):
            pass
        return self.update_run(
            run_id,
            state=state,
            steps_used=steps_used,
            finished_at=_now(),
            duration_s=round(max(0.0, time.time() - started), 1),
            error=error,
        )

    # ------------------------------------------------------------------ steps

    def load_steps(self, run_id: str) -> list[dict[str, Any]]:
        path = self._steps_path(run_id)
        if not path.is_file():
            return []
        steps: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                step = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(step, dict):
                steps.append(step)
        return steps

    def append_step(self, run_id: str, step: dict[str, Any]) -> dict[str, Any]:
        """Дописывает шаг в ``steps.jsonl`` и обновляет счётчик в метаданных."""
        normalized = {
            "index": int(step.get("index", 0)),
            "ts": step.get("ts") or _now(),
            "kind": step.get("kind", "tool"),
            "tool": step.get("tool"),
            "args": step.get("args") or {},
            "ok": bool(step.get("ok")),
            "duration_ms": int(step.get("duration_ms") or 0),
            "summary": _truncate(step.get("summary", "")),
            "error": step.get("error"),
            "assistant_text": step.get("assistant_text"),
            "screenshot": step.get("screenshot"),
        }
        with self._steps_path(validate_run_id(run_id)).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(normalized, ensure_ascii=False) + "\n")
        record = self.load_run(run_id)
        self.update_run(run_id, steps_used=max(record["steps_used"], normalized["index"]))
        return normalized

    # ------------------------------------------------------------ screenshots

    def save_screenshot(self, run_id: str, name: str, data: bytes) -> str:
        name = validate_screenshot_name(name)
        if not data:
            raise StorageError("пустой снимок экрана")
        path = self.screenshots_dir(run_id) / name
        path.write_bytes(data)
        record = self.load_run(run_id)
        self.update_run(run_id, screenshot_count=int(record.get("screenshot_count") or 0) + 1)
        return name

    def screenshot_path(self, run_id: str, name: str) -> Path:
        """Путь к снимку; существование файла проверено валидатором имени."""
        path = self.run_dir(run_id) / "screenshots" / validate_screenshot_name(name)
        if not path.is_file():
            raise StorageError(f"снимок {name} не найден в прогоне {run_id}")
        return path

    def latest_screenshot(self, run_id: str) -> str | None:
        files = sorted((self.run_dir(run_id) / "screenshots").glob("step-*.jpg"))
        return files[-1].name if files else None

    # ----------------------------------------------------------------- report

    def build_report(self, run_id: str) -> str:
        """Пишет ``report.md`` из шагов прогона и возвращает путь к нему."""
        record = self.load_run(run_id)
        steps = record["steps"]
        lines = [
            "# Отчёт QA-прогона (adb-mcp web)",
            "",
            f"- **run_id**: `{record['run_id']}`",
            f"- **Сценарий**: {record['scenario']}",
            f"- **Устройство**: {record.get('device') or 'автоматический выбор'}",
            f"- **Модель**: `{record.get('model')}` (`{record.get('base_url')}`)",
            f"- **Состояние**: {record['state']}",
            f"- **Шаги**: {record['steps_used']} (лимит {record.get('max_steps')})",
            f"- **Старт**: {record.get('started_at')}, **итог**: {record.get('finished_at')}"
            f", длительность: {record.get('duration_s')} с",
        ]
        if record.get("error"):
            lines.append(
                f"- **Ошибка**: {record['error'].get('message')} "
                f"(код `{record['error'].get('code')}`)"
            )
        lines += ["", "## Шаги", ""]
        if not steps:
            lines.append("_Шагов нет._")
        for step in steps:
            index = step.get("index")
            kind = step.get("kind")
            if kind == "message":
                lines.append(f"**[{index}] сообщение модели**")
                lines.append("")
                lines.append(_truncate(step.get("assistant_text") or "", 1200))
                lines.append("")
                continue
            status = "ok" if step.get("ok") else "error"
            lines.append(
                f"**[{index}] `{step.get('tool')}`** — {status} ({step.get('duration_ms')} мс)"
            )
            args = step.get("args") or {}
            if args:
                lines.append(f"- args: `{_truncate(args, 300)}`")
            if step.get("error"):
                error = step["error"]
                lines.append(f"- error: `{error.get('code')}` {error.get('message', '')}")
            elif step.get("summary"):
                lines.append(f"- result: `{_truncate(step['summary'], 500)}`")
            if step.get("screenshot"):
                lines.append(f"- ![screen {index}](screenshots/{step['screenshot']})")
            lines.append("")

        shots = sorted((self.run_dir(run_id) / "screenshots").glob("*.jpg"))
        if shots:
            lines += ["", "## Снимки экрана", ""]
            for shot in shots:
                lines.append(f"![{shot.name}](screenshots/{shot.name})")
            lines.append("")

        self.report_path(run_id).write_text("\n".join(lines), encoding="utf-8")
        return str(self.report_path(run_id))
