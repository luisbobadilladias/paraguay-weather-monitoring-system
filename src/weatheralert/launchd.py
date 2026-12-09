"""launchd user agent: plist generation, bootstrap/bootout."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

from weatheralert.config import LOG_DIR

LABEL = "com.luis.weatheralert"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def build_plist(config_path: Path, interval_s: int = 300) -> dict:
    return {
        "Label": LABEL,
        # The venv's interpreter: no dependency on uv/PATH at runtime.
        "ProgramArguments": [
            sys.executable,
            "-m",
            "weatheralert",
            "run-once",
            "--config",
            str(config_path),
            "--log-file",
        ],
        "StartInterval": interval_s,
        "RunAtLoad": True,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
            "PYTHONUNBUFFERED": "1",
        },
        "StandardOutPath": str(LOG_DIR / "launchd.out.log"),
        "StandardErrorPath": str(LOG_DIR / "launchd.err.log"),
    }


def render(config_path: Path, interval_s: int = 300) -> bytes:
    return plistlib.dumps(build_plist(config_path, interval_s))


def _domain() -> str:
    return f"gui/{os.getuid()}"


def install(config_path: Path, interval_s: int = 300) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    if is_loaded():
        subprocess.run(["launchctl", "bootout", f"{_domain()}/{LABEL}"], check=False)
    PLIST_PATH.write_bytes(render(config_path, interval_s))
    subprocess.run(["launchctl", "bootstrap", _domain(), str(PLIST_PATH)], check=True)


def uninstall() -> bool:
    if is_loaded():
        subprocess.run(["launchctl", "bootout", f"{_domain()}/{LABEL}"], check=False)
    existed = PLIST_PATH.exists()
    PLIST_PATH.unlink(missing_ok=True)
    return existed


def is_loaded() -> bool:
    res = subprocess.run(
        ["launchctl", "print", f"{_domain()}/{LABEL}"], capture_output=True, text=True, check=False
    )
    return res.returncode == 0
