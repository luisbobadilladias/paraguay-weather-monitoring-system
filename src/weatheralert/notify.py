"""Notification backends: macOS (terminal-notifier / osascript), ntfy, Pushover."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from collections.abc import Callable

import httpx

from weatheralert.config import NotifyConfig
from weatheralert.models import Alert, Severity

log = logging.getLogger(__name__)

# launchd gives a minimal PATH; Homebrew lives here on Apple Silicon / Intel.
_EXTRA_PATH = "/opt/homebrew/bin:/usr/local/bin"

NTFY_PRIORITY = {Severity.INFO: 3, Severity.WARNING: 4, Severity.SEVERE: 5}
NTFY_TAGS = {Severity.INFO: "information_source", Severity.WARNING: "warning", Severity.SEVERE: "rotating_light"}
PUSHOVER_PRIORITY = {Severity.INFO: 0, Severity.WARNING: 0, Severity.SEVERE: 1}


def _which(cmd: str) -> str | None:
    return shutil.which(cmd, path=f"{os.environ.get('PATH', '')}:{_EXTRA_PATH}")


def format_text(alert: Alert) -> str:
    return f"[{alert.severity.label.upper()}] {alert.title} — {alert.message}"


class Notifier:
    def __init__(self, cfg: NotifyConfig, client: httpx.Client, dry_run: bool = False) -> None:
        self.cfg = cfg
        self.client = client
        self.dry_run = dry_run

    def backends(self) -> list[tuple[str, Callable[[Alert], None]]]:
        out: list[tuple[str, Callable[[Alert], None]]] = []
        if self.cfg.macos.enabled:
            out.append(("macos", self._macos))
        if self.cfg.ntfy.topic:
            out.append(("ntfy", self._ntfy))
        if self.cfg.pushover.enabled and self.cfg.pushover.app_token and self.cfg.pushover.user_key:
            out.append(("pushover", self._pushover))
        return out

    def send(self, alert: Alert) -> list[str]:
        """Deliver to every enabled backend. Returns names of backends that succeeded."""
        backends = self.backends()
        if self.dry_run:
            names = ",".join(n for n, _ in backends) or "none"
            print(f"DRY-RUN would notify via [{names}]: {format_text(alert)}")
            return [n for n, _ in backends] or ["dry-run"]
        ok: list[str] = []
        for name, fn in backends:
            try:
                fn(alert)
                ok.append(name)
            except Exception as exc:  # noqa: BLE001 - one backend must not block others
                log.error("notify via %s failed: %s", name, exc)
        return ok

    # ------------------------------------------------------------------ backends

    def _macos(self, alert: Alert) -> None:
        sound = self.cfg.macos.sound
        tn = _which("terminal-notifier") if self.cfg.macos.method != "osascript" else None
        if tn:
            cmd = [
                tn,
                "-title", alert.title,
                "-subtitle", f"weatheralert · {alert.severity.label}",
                "-message", alert.message,
                "-group", f"weatheralert.{alert.key}",
            ]
            if sound:
                cmd += ["-sound", sound]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if res.returncode == 0:
                return
            # e.g. exit 3 "Notifications are not allowed for this application" until the user
            # enables terminal-notifier in System Settings > Notifications. Don't go silent.
            log.warning(
                "terminal-notifier failed (exit %d: %s); falling back to osascript",
                res.returncode,
                (res.stderr or res.stdout).strip()[:200],
            )
        # Fallback: pass text as argv so quotes in the message can't break the script.
        script = [
            "on run argv",
            'display notification (item 1 of argv) with title (item 2 of argv) '
            'subtitle (item 3 of argv)' + (f' sound name "{sound}"' if sound else ""),
            "end run",
        ]
        cmd = ["osascript"]
        for line in script:
            cmd += ["-e", line]
        cmd += [alert.message, alert.title, f"weatheralert · {alert.severity.label}"]
        subprocess.run(cmd, check=True, capture_output=True, timeout=15)

    def _ntfy(self, alert: Alert) -> None:
        c = self.cfg.ntfy
        # JSON publishing keeps UTF-8 titles/emoji intact (HTTP headers are latin-1).
        body = {
            "topic": c.topic,
            "title": alert.title,
            "message": alert.message,
            "priority": 2 if alert.low_priority else NTFY_PRIORITY[alert.severity],
            "tags": ["white_check_mark"] if alert.clears else [NTFY_TAGS[alert.severity]],
        }
        headers = {"Authorization": f"Bearer {c.token}"} if c.token else {}
        resp = self.client.post(c.server.rstrip("/") + "/", json=body, headers=headers)
        resp.raise_for_status()

    def _pushover(self, alert: Alert) -> None:
        c = self.cfg.pushover
        resp = self.client.post(
            "https://api.pushover.net/1/messages.json",
            data={
                "token": c.app_token,
                "user": c.user_key,
                "title": alert.title,
                "message": alert.message,
                "priority": -1 if alert.low_priority else PUSHOVER_PRIORITY[alert.severity],
            },
        )
        resp.raise_for_status()
