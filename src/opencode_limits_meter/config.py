"""Configuration storage and helpers."""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import tempfile
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

APP_DIR_NAME = "opencode-limits-meter"
DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

PLANS = ("go", "go-plus", "go-teams")
PLAN_LABELS = {
    "go": "Go",
    "go-plus": "Go Plus",
    "go-teams": "Go Teams",
}


def config_dir() -> Path:
    """Return the per-user directory for config, cache and state files."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(base) / APP_DIR_NAME


def resolve_config_path(path: str | os.PathLike[str] | None = None) -> Path:
    if path:
        return Path(path).expanduser()
    return config_dir() / "config.json"


@dataclass
class Config:
    # Personal API key (oc_sk_...) or service account key for the Go usage endpoint.
    api_key: str = ""
    # One of: go, go-plus, go-teams. Used only for local price -> % conversion.
    plan: str = "go"
    # Daily pacing budget as % of the monthly allowance. 100 / 30 days.
    daily_budget_percent: float = 100.0 / 30.0
    # How often to refresh usage (seconds).
    refresh_interval_sec: int = 60
    # Explicit path to OpenCode's SQLite database; empty means auto-detect.
    local_db_path: str = ""
    # History length shown in the dashboard (days).
    history_days: int = 14
    # Local hour when a new day starts (0-23). With 5, 00:00-04:59 belong to the previous day.
    day_start_hour: int = 5
    # Cloud sync backend (Vercel function URL + shared token). Empty URL/token disables sync.
    sync_url: str = ""
    sync_token: str = ""
    # Sync exchange at most this often (seconds). Floored at 600 s (10 minutes).
    sync_interval_sec: int = 600
    # Stable per-device id and human-readable name shown on other devices.
    device_id: str = ""
    device_name: str = ""
    # API base URL (usually no need to change).
    api_base: str = "https://opencode.ai"

    def effective_api_key(self) -> str:
        """Environment variables take precedence over the config file."""
        for name in ("OPENCODE_GO_API_KEY", "OPENCODE_API_KEY"):
            value = os.environ.get(name, "").strip()
            if value:
                return value
        return self.api_key.strip()

    def api_key_source(self) -> str:
        for name in ("OPENCODE_GO_API_KEY", "OPENCODE_API_KEY"):
            if os.environ.get(name, "").strip():
                return f"переменная окружения {name}"
        if self.api_key.strip():
            return "файл настроек"
        return "не задан"

    @classmethod
    def load(cls, path: str | os.PathLike[str] | None = None) -> "Config":
        cfg_path = resolve_config_path(path)
        data: dict = {}
        if cfg_path.exists():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}
        cfg = cls()
        if isinstance(data, dict):
            for field_name in cls.__dataclass_fields__:
                if field_name in data:
                    setattr(cfg, field_name, data[field_name])
        cfg.normalize()
        changed = False
        if not DEVICE_ID_RE.match(cfg.device_id):
            cfg.device_id = uuid.uuid4().hex[:12]
            changed = True
        if not cfg.device_name:
            cfg.device_name = default_device_name()
            changed = True
        if changed:
            try:
                cfg.save(cfg_path)
            except OSError:
                pass
        return cfg

    def normalize(self) -> None:
        if self.plan not in PLANS:
            self.plan = "go"
        try:
            self.daily_budget_percent = float(self.daily_budget_percent)
        except (TypeError, ValueError):
            self.daily_budget_percent = 100.0 / 30.0
        if self.daily_budget_percent <= 0:
            self.daily_budget_percent = 100.0 / 30.0
        try:
            self.refresh_interval_sec = max(15, int(self.refresh_interval_sec))
        except (TypeError, ValueError):
            self.refresh_interval_sec = 60
        try:
            self.history_days = min(60, max(3, int(self.history_days)))
        except (TypeError, ValueError):
            self.history_days = 14
        try:
            self.day_start_hour = min(23, max(0, int(self.day_start_hour)))
        except (TypeError, ValueError):
            self.day_start_hour = 5
        self.api_key = str(self.api_key or "").strip()
        self.local_db_path = str(self.local_db_path or "").strip()
        self.sync_url = str(self.sync_url or "").strip()
        self.sync_token = str(self.sync_token or "").strip()
        try:
            self.sync_interval_sec = max(600, int(self.sync_interval_sec))
        except (TypeError, ValueError):
            self.sync_interval_sec = 600
        self.device_id = str(self.device_id or "").strip()
        self.device_name = str(self.device_name or "").strip()[:80]
        self.api_base = (str(self.api_base or "https://opencode.ai").strip() or "https://opencode.ai").rstrip("/")

    def save(self, path: str | os.PathLike[str] | None = None) -> Path:
        self.normalize()
        cfg_path = resolve_config_path(path)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(cfg_path, asdict(self), private=True)
        return cfg_path


def default_device_name() -> str:
    try:
        name = socket.gethostname() or "device"
    except OSError:
        name = "device"
    return name[:80]


def write_json_atomic(path: Path, payload: object, private: bool = False) -> None:
    """Write JSON via a temp file in the same directory, then replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        if private:
            try:
                os.chmod(tmp_name, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_name, path)
        if private:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
