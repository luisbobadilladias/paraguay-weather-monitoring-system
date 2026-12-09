"""Small JSON state file (atomic writes)."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
HISTORY_LIMIT = 50


@dataclass
class AlertState:
    last_sent_at: float | None = None  # epoch seconds
    last_severity: int | None = None
    last_active_at: float | None = None
    notified_active: bool = False  # an alert went out and no all-clear yet
    last_dedupe_id: str | None = None


@dataclass
class SourceHealth:
    consecutive_failures: int = 0
    last_error: str = ""
    last_ok_at: float | None = None


@dataclass
class State:
    glm: dict[str, Any] = field(default_factory=dict)  # {"last_key": str, "flashes": [[t, d, b]]}
    alerts: dict[str, AlertState] = field(default_factory=dict)
    sources: dict[str, SourceHealth] = field(default_factory=dict)
    last_run: dict[str, Any] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)

    def alert(self, key: str) -> AlertState:
        return self.alerts.setdefault(key, AlertState())

    def source(self, name: str) -> SourceHealth:
        return self.sources.setdefault(name, SourceHealth())

    def record(self, entry: dict[str, Any]) -> None:
        self.history.append(entry)
        del self.history[:-HISTORY_LIMIT]

    # ------------------------------------------------------------------ persistence

    @classmethod
    def load(cls, path: Path) -> State:
        if not path.exists():
            return cls()
        raw = json.loads(path.read_text())
        return cls(
            glm=raw.get("glm", {}),
            alerts={k: AlertState(**v) for k, v in raw.get("alerts", {}).items()},
            sources={k: SourceHealth(**v) for k, v in raw.get("sources", {}).items()},
            last_run=raw.get("last_run", {}),
            history=raw.get("history", []),
        )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": SCHEMA_VERSION,
            "glm": self.glm,
            "alerts": {k: asdict(v) for k, v in self.alerts.items()},
            "sources": {k: asdict(v) for k, v in self.sources.items()},
            "last_run": self.last_run,
            "history": self.history,
        }
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state-", suffix=".json")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
