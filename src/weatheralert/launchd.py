"""launchd user agents: the 5-min poller and (optionally) the menu-bar viewer."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

from weatheralert.config import LOG_DIR

LABEL = "com.luis.weatheralert"
MENUBAR_LABEL = "com.luis.weatheralert.menubar"
AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
PLIST_PATH = AGENTS_DIR / f"{LABEL}.plist"
MENUBAR_PLIST_PATH = AGENTS_DIR / f"{MENUBAR_LABEL}.plist"

_ENV = {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", "PYTHONUNBUFFERED": "1"}


def build_plist(config_path: Path, interval_s: int = 300) -> dict:
    return {
        "Label": LABEL,
        # The venv's interpreter: no dependency on uv/PATH at runtime.
        "ProgramArguments": [
            sys.executable, "-m", "weatheralert", "run-once", "--config", str(config_path), "--log-file",
        ],
        "StartInterval": interval_s,
        "RunAtLoad": True,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "EnvironmentVariables": _ENV,
        "StandardOutPath": str(LOG_DIR / "launchd.out.log"),
        "StandardErrorPath": str(LOG_DIR / "launchd.err.log"),
    }


def build_menubar_plist(config_path: Path) -> dict:
    return {
        "Label": MENUBAR_LABEL,
        "ProgramArguments": [sys.executable, "-m", "weatheralert", "menubar", "--config", str(config_path)],
        "RunAtLoad": True,
        # Restart after a crash, but not when the user picks "Salir".
        "KeepAlive": {"SuccessfulExit": False},
        "LimitLoadToSessionType": "Aqua",  # only in a logged-in GUI session
        "ProcessType": "Interactive",
        "EnvironmentVariables": _ENV,
        "StandardOutPath": str(LOG_DIR / "menubar.out.log"),
        "StandardErrorPath": str(LOG_DIR / "menubar.err.log"),
    }


def render(config_path: Path, interval_s: int = 300) -> bytes:
    return plistlib.dumps(build_plist(config_path, interval_s))


def render_menubar(config_path: Path) -> bytes:
    return plistlib.dumps(build_menubar_plist(config_path))


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _load(label: str, path: Path, content: bytes) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    if is_loaded(label):
        subprocess.run(["launchctl", "bootout", f"{_domain()}/{label}"], check=False)
    path.write_bytes(content)
    subprocess.run(["launchctl", "bootstrap", _domain(), str(path)], check=True)


def _unload(label: str, path: Path) -> bool:
    if is_loaded(label):
        subprocess.run(["launchctl", "bootout", f"{_domain()}/{label}"], check=False)
    existed = path.exists()
    path.unlink(missing_ok=True)
    return existed


def install(config_path: Path, interval_s: int = 300) -> None:
    _load(LABEL, PLIST_PATH, render(config_path, interval_s))


def install_menubar(config_path: Path) -> None:
    _load(MENUBAR_LABEL, MENUBAR_PLIST_PATH, render_menubar(config_path))


def uninstall() -> list[Path]:
    """Remove both agents; returns the plists that existed."""
    return [
        p for label, p in ((LABEL, PLIST_PATH), (MENUBAR_LABEL, MENUBAR_PLIST_PATH)) if _unload(label, p)
    ]


def is_loaded(label: str = LABEL) -> bool:
    res = subprocess.run(
        ["launchctl", "print", f"{_domain()}/{label}"], capture_output=True, text=True, check=False
    )
    return res.returncode == 0
