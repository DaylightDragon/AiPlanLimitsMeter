"""Add/remove the app from the per-user autostart (Linux XDG .desktop, Windows Startup folder)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

AUTOSTART_DESKTOP_NAME = "opencode-limits-meter.desktop"
WINDOWS_STARTUP_NAME = "OpenCode Limits Meter.bat"


def project_root() -> Path:
    """Project checkout root when running from source (``src/opencode_limits_meter``)."""
    return Path(__file__).resolve().parents[2]


def _desktop_exec_arg(value: str) -> str:
    """Quote one Exec argument according to the Desktop Entry spec."""
    if value and all(c.isalnum() or c in "/._-+:=," for c in value):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$")
    return f'"{escaped}"'


def linux_autostart_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(base) / "autostart" / AUTOSTART_DESKTOP_NAME


def windows_startup_path() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / WINDOWS_STARTUP_NAME


def _linux_exec_line() -> str:
    launcher = project_root() / "run.sh"
    if launcher.is_file():
        return _desktop_exec_arg(str(launcher))
    # Installed package (pip/pipx): run the module with the same interpreter.
    return f"{_desktop_exec_arg(sys.executable)} -m opencode_limits_meter"


def install_autostart() -> Path:
    if sys.platform == "win32":
        path = windows_startup_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        src = project_root() / "src"
        content = (
            "@echo off\r\n"
            f'set "PYTHONPATH={src};%PYTHONPATH%"\r\n'
            'start "" pythonw -m opencode_limits_meter %*\r\n'
        )
        path.write_text(content, encoding="utf-8")
        return path

    if sys.platform == "darwin":
        raise RuntimeError("Автозапуск на macOS пока не реализован — добавьте run.sh в Login Items вручную.")

    path = linux_autostart_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Version=1.0\n"
        "Name=OpenCode Limits Meter\n"
        "Comment=Лимиты OpenCode Go в системном трее\n"
        f"Exec={_linux_exec_line()}\n"
        "Icon=utilities-system-monitor\n"
        "Terminal=false\n"
        "StartupNotify=false\n"
        "X-KDE-autostart-after=panel\n"
        "X-GNOME-Autostart-enabled=true\n"
    )
    path.write_text(content, encoding="utf-8")
    return path


def uninstall_autostart() -> Path | None:
    path = windows_startup_path() if sys.platform == "win32" else linux_autostart_path()
    if path.exists():
        path.unlink()
        return path
    return None
