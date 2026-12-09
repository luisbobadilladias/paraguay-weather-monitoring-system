"""macOS menu-bar viewer (rumps). Read-only: launchd's `run-once` job does the polling.

Install the extra first: `uv sync --extra menubar`.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

from weatheralert.config import LOG_DIR, Config, load_config
from weatheralert.views import MenuView, load_view

log = logging.getLogger(__name__)

REFRESH_SECONDS = 30
MAX_LINE = 110


def _short(text: str) -> str:
    return text if len(text) <= MAX_LINE else text[: MAX_LINE - 1] + "…"


def run(config_path: Path | None) -> None:
    import rumps  # optional dependency
    from AppKit import NSApplication

    cfg: Config = load_config(config_path)
    cli_base = [sys.executable, "-m", "weatheralert"]
    cfg_args = ["--config", str(cfg.source_path)] if cfg.source_path else []

    from weatheralert import dashboard

    dashboard.start_in_background(cfg)  # served for as long as the menu bar runs

    class WeatherAlertApp(rumps.App):  # type: ignore[misc]
        def __init__(self) -> None:
            super().__init__("weatheralert", title="🌤", quit_button=None)
            self.timer = rumps.Timer(self.refresh, REFRESH_SECONDS)
            self.timer.start()
            self.refresh(None)

        # -------------------------------------------------------------- rendering

        def refresh(self, _sender: object) -> None:
            try:
                view = load_view(cfg)
            except Exception as exc:  # noqa: BLE001 - never let the UI die on bad state
                log.exception("menubar: could not build view")
                view = MenuView("⚠️", "⚠️", f"Error leyendo estado: {exc}")
            self.title = view.title
            self.menu.clear()
            self.menu.update(self._items(view))

        def _items(self, v: MenuView) -> list:
            items: list = [rumps.MenuItem(v.header)]
            items += [rumps.MenuItem(_short(a)) for a in v.alerts]
            if v.problems:
                items.append(rumps.separator)
                items += [rumps.MenuItem(_short(f"⚠️ {p}")) for p in v.problems]
            items.append(rumps.separator)
            items.append(self._submenu("Fuentes", v.sources))
            items.append(self._submenu("Estaciones DMH cercanas", v.stations or ["(sin datos)"]))
            items.append(self._submenu("Alertas recientes", v.recent or ["(ninguna)"]))
            items.append(rumps.separator)
            items.append(rumps.MenuItem("Abrir panel (radar y gráficos)", callback=self.open_dashboard))
            items.append(rumps.MenuItem("Verificar ahora", callback=self.run_now))
            items.append(rumps.MenuItem("Enviar notificación de prueba", callback=self.test_notify))
            items.append(rumps.MenuItem("Abrir log", callback=self.open_log))
            if cfg.source_path:
                items.append(rumps.MenuItem("Abrir configuración", callback=self.open_config))
            items.append(rumps.separator)
            items.append(rumps.MenuItem("Salir", callback=rumps.quit_application))
            return items

        @staticmethod
        def _submenu(title: str, lines: list[str]) -> rumps.MenuItem:
            menu = rumps.MenuItem(title)
            for line in lines:
                menu.add(rumps.MenuItem(_short(line)))
            return menu

        # -------------------------------------------------------------- actions

        def run_now(self, _sender: object) -> None:
            self.title = "⏳"
            proc = subprocess.Popen([*cli_base, "run-once", "--log-file", *cfg_args])  # noqa: S603

            def check(timer: rumps.Timer) -> None:
                if proc.poll() is not None:
                    timer.stop()
                    self.refresh(None)

            rumps.Timer(check, 2).start()

        def test_notify(self, _sender: object) -> None:
            subprocess.Popen([*cli_base, "test-notify", *cfg_args])  # noqa: S603

        def open_dashboard(self, _sender: object) -> None:
            subprocess.Popen(["open", dashboard.url_for()])  # noqa: S603, S607

        def open_log(self, _sender: object) -> None:
            subprocess.Popen(["open", str(LOG_DIR / "weatheralert.log")])  # noqa: S603, S607

        def open_config(self, _sender: object) -> None:
            subprocess.Popen(["open", "-t", str(cfg.source_path)])  # noqa: S603, S607

    # Menu-bar only: no Dock icon, no app switcher entry.
    NSApplication.sharedApplication().setActivationPolicy_(1)  # NSApplicationActivationPolicyAccessory
    WeatherAlertApp().run()
