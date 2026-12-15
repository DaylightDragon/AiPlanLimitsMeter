"""Read OpenCode's local SQLite database to estimate usage per local day.

Only assistant messages from the ``opencode-go`` provider are counted.  Tokens
are converted to % of the monthly allowance using prices and per-model limits
from the public Go model catalog.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from .daytime import shifted_date_for_ts
from .pricing import compute_usage

GO_PROVIDER_ID = "opencode-go"


@dataclass
class DayUsage:
    day: date
    percent: float = 0.0
    requests: int = 0


@dataclass
class LocalDbResult:
    days: dict[date, DayUsage] = field(default_factory=dict)
    unknown_models: set[str] = field(default_factory=set)
    error: str | None = None


def candidate_db_paths() -> list[Path]:
    home = Path.home()
    paths: list[Path] = []
    if sys.platform == "win32":
        for env_name, suffix in (
            ("LOCALAPPDATA", Path("opencode") / "opencode.db"),
            ("LOCALAPPDATA", Path("opencode") / "Data" / "opencode.db"),
            ("APPDATA", Path("opencode") / "opencode.db"),
        ):
            base = os.environ.get(env_name)
            if base:
                paths.append(Path(base) / suffix)
        paths.append(home / ".local" / "share" / "opencode" / "opencode.db")
    else:
        xdg = os.environ.get("XDG_DATA_HOME")
        if xdg:
            paths.append(Path(xdg) / "opencode" / "opencode.db")
        paths.append(home / ".local" / "share" / "opencode" / "opencode.db")
        if sys.platform == "darwin":
            paths.append(home / "Library" / "Application Support" / "opencode" / "opencode.db")
    return paths


def resolve_db_path(configured: str = "") -> Path | None:
    if configured:
        p = Path(configured).expanduser()
        return p if p.is_file() else None
    for p in candidate_db_paths():
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def _open_readonly(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=3.0)
    con.execute("PRAGMA query_only = ON")
    return con


def read_usage_by_day(
    db_path: Path,
    models: dict[str, dict],
    plan: str = "go",
    since_ts_ms: int = 0,
    day_start_hour: int = 0,
) -> LocalDbResult:
    """Aggregate opencode-go usage into shifted local days since ``since_ts_ms``.

    A message belongs to the day that starts at ``day_start_hour`` local time
    (e.g. 05:00: messages from 00:00 to 04:59 count toward the previous day).
    """
    result = LocalDbResult()
    try:
        con = _open_readonly(db_path)
    except sqlite3.Error as exc:
        result.error = f"не удалось открыть базу OpenCode: {exc}"
        return result
    try:
        rows = con.execute(
            "SELECT time_created, data FROM session_message "
            "WHERE type = 'assistant' AND time_created >= ?",
            (int(since_ts_ms),),
        ).fetchall()
    except sqlite3.Error as exc:
        result.error = f"не удалось прочитать базу OpenCode: {exc}"
        return result
    finally:
        con.close()

    for raw_ts, raw_data in rows:
        try:
            data = json.loads(raw_data)
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        model_info = data.get("model") if isinstance(data.get("model"), dict) else {}
        if model_info.get("providerID") != GO_PROVIDER_ID:
            continue
        model_id = model_info.get("id")
        if not isinstance(model_id, str):
            continue
        tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
        if not tokens:
            continue
        model = models.get(model_id)
        if model is None:
            result.unknown_models.add(model_id)
            continue
        time_info = data.get("time") if isinstance(data.get("time"), dict) else {}
        ts_ms = time_info.get("created") or raw_ts
        try:
            ts = float(ts_ms) / 1000.0
        except (TypeError, ValueError):
            continue
        _, percent = compute_usage(model, tokens, ts, plan)
        day = shifted_date_for_ts(ts, day_start_hour)
        bucket = result.days.setdefault(day, DayUsage(day=day))
        bucket.percent += percent
        bucket.requests += 1
    return result
