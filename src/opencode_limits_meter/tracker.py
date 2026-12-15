"""Collect data from the API, local OpenCode DB, cloud sync and snapshots into one State."""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import api
from .api import ApiError, GoUsage
from .config import Config, config_dir, write_json_atomic
from .daytime import current_day, current_day_start_ts, day_start_timestamp
from .localdb import DayUsage, LocalDbResult, read_usage_by_day, resolve_db_path
from .sync import (
    MIN_SYNC_INTERVAL_SEC,
    SYNC_KEEP_DAYS,
    SYNC_TIMEOUT_SEC,
    SyncError,
    sync_push,
)

MODELS_TTL_SEC = 24 * 3600
SNAPSHOT_KEEP_DAYS = 21

# Limits as shares of the monthly allowance (see docs: Go usage limits).
METER_SPECS = (
    ("rolling", "5 часов", 0.2),
    ("weekly", "Неделя", 0.5),
    ("monthly", "Месяц", 1.0),
)


@dataclass
class MeterInfo:
    key: str
    label: str
    percent: float
    status: str
    resets_at: datetime | None
    share_of_month: float


@dataclass
class SyncDeviceInfo:
    device_id: str
    name: str
    today_percent: float
    updated: datetime | None
    is_self: bool = False


@dataclass
class State:
    now: datetime
    has_api_key: bool
    meters: list[MeterInfo] = field(default_factory=list)
    api_error: str | None = None
    api_updated: datetime | None = None
    api_today_estimate: float | None = None
    today_percent: float | None = None
    own_today_percent: float | None = None
    today_source: str = "none"  # local_db | local_db+sync | api | none
    budget_percent: float = 100.0 / 30.0
    budget_fraction: float | None = None
    history: list[DayUsage] = field(default_factory=list)
    history_days: int = 14
    day_start_hour: int = 5
    local_db_available: bool = False
    local_db_path: str | None = None
    local_db_error: str | None = None
    models_error: str | None = None
    api_vs_local_gap: float | None = None
    sync_enabled: bool = False
    sync_error: str | None = None
    sync_updated: datetime | None = None
    sync_devices: list[SyncDeviceInfo] = field(default_factory=list)
    fatal_error: str | None = None


def _as_ts(value: object) -> float | None:
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _parse_iso(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _num(value: object) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _clean_text(value: object, fallback: str, max_len: int = 80) -> str:
    """Printable single-line label from untrusted server data (no control chars / newlines)."""
    text = str(value if value is not None else "")
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = " ".join(text.split())
    text = text[:max_len].strip()
    return text or fallback


def _window_started_today(snapshot: dict, day_start_ts: float) -> bool:
    end = _parse_iso(snapshot.get("rr"))
    if end is None:
        return False
    return end - 5 * 3600 >= day_start_ts - 60


def estimate_today_from_snapshots(snapshots: list[dict], day_start_ts: float) -> float | None:
    """Rough estimate of today's usage (%) from stored /usage snapshots.

    Rolling (5h) deltas have 0.2% monthly resolution; monthly deltas are used
    as a coarse fallback when polling gaps missed whole rolling windows.
    Returns None when snapshots cannot say anything about today.
    """
    snaps = sorted(
        (s for s in snapshots if isinstance(s, dict) and _as_ts(s.get("t")) is not None),
        key=lambda s: _as_ts(s.get("t")) or 0.0,
    )
    if not snaps:
        return None
    before = [s for s in snaps if (_as_ts(s.get("t")) or 0.0) < day_start_ts]
    today = [s for s in snaps if (_as_ts(s.get("t")) or 0.0) >= day_start_ts]
    if not today:
        return None

    rolling_used = 0.0
    prev = before[-1] if before else None
    for cur in today:
        rp_cur = _num(cur.get("rp"))
        if prev is None:
            if _window_started_today(cur, day_start_ts):
                rolling_used += rp_cur
        else:
            same_window = bool(cur.get("rr")) and cur.get("rr") == prev.get("rr")
            if same_window:
                rolling_used += max(0.0, rp_cur - _num(prev.get("rp")))
            else:
                # Window changed (or unknown): count cumulative usage of the new window.
                rolling_used += rp_cur
        prev = cur
    rolling_estimate = rolling_used * 0.2

    monthly_delta: float | None = None
    if before:
        base = before[-1]
        last = today[-1]
        if base.get("mr") and base.get("mr") == last.get("mr"):
            monthly_delta = max(0.0, _num(last.get("mp")) - _num(base.get("mp")))

    candidates = [rolling_estimate]
    if monthly_delta is not None:
        candidates.append(monthly_delta)
    return max(candidates)


def _parse_device_days(payload: dict) -> dict[str, float]:
    raw = payload.get("days") if isinstance(payload.get("days"), dict) else {}
    days: dict[str, float] = {}
    for key, value in raw.items():
        if len(days) >= 64:
            break
        if isinstance(key, str) and len(key) == 10 and key[4] == "-" and key[7] == "-":
            # A day's share of the monthly allowance cannot be negative or above 100%.
            days[key] = min(100.0, max(0.0, _num(value)))
    return days


def _safe_timestamp(ms: object) -> datetime | None:
    value = _num(ms)
    # 2000-01-01 .. 2100-01-01 in milliseconds; rejects bogus timestamps instead of raising.
    if value <= 946684800000 or value >= 4102444800000:
        return None
    try:
        return datetime.fromtimestamp(value / 1000.0).astimezone()
    except (OverflowError, OSError, ValueError):
        return None


def _build_sync_view(
    payloads: dict[str, dict],
    own_id: str,
    today_key: str,
    own_map: dict[str, float],
    own_name: str,
    full_history: list[DayUsage],
    sync_updated: datetime | None,
) -> tuple[list[DayUsage], float, list[SyncDeviceInfo]]:
    """Combine this device's fresh local numbers with the other devices' payloads."""
    others: list[tuple[str, dict, dict[str, float]]] = []
    for dev_id, payload in list(payloads.items())[:64]:
        if dev_id == own_id or not isinstance(payload, dict):
            continue
        clean_id = _clean_text(dev_id, "device", 64)
        others.append((clean_id, payload, _parse_device_days(payload)))

    combined_history: list[DayUsage] = []
    for day_row in full_history:
        key = day_row.day.isoformat()
        total = max(0.0, min(100.0, own_map.get(key, 0.0)))
        for _, _, other_days in others:
            total += other_days.get(key, 0.0)
        combined_history.append(
            DayUsage(day=day_row.day, percent=min(100.0, total), requests=day_row.requests)
        )

    own_payload = payloads.get(own_id) if isinstance(payloads.get(own_id), dict) else {}
    devices: list[SyncDeviceInfo] = [
        SyncDeviceInfo(
            device_id=own_id,
            name=_clean_text(own_payload.get("name") or own_name, own_id, 80),
            today_percent=max(0.0, min(100.0, own_map.get(today_key, 0.0))),
            updated=sync_updated.astimezone() if sync_updated else None,
            is_self=True,
        )
    ]
    for dev_id, payload, other_days in others:
        updated = _safe_timestamp(payload.get("updated"))
        devices.append(
            SyncDeviceInfo(
                device_id=dev_id,
                name=_clean_text(payload.get("name"), dev_id, 80),
                today_percent=other_days.get(today_key, 0.0),
                updated=updated,
                is_self=False,
            )
        )
    devices.sort(key=lambda d: (not d.is_self, d.name.lower(), d.device_id))

    combined_today = sum(d.today_percent for d in devices)
    combined_today = min(100.0, max(0.0, combined_today))
    return combined_history, combined_today, devices


class Tracker:
    def __init__(self, config: Config, directory: Path | None = None):
        self.config = config
        self.dir = directory or config_dir()
        self.dir.mkdir(parents=True, exist_ok=True)
        self._snapshots: list[dict] | None = None
        self._last_meters: list[MeterInfo] = []
        self._api_updated: datetime | None = None
        self._last_usage: GoUsage | None = None
        self._api_block_until = 0.0
        self._api_block_reason = ""
        self._last_sync_attempt = 0.0
        self._sync_payloads: dict[str, dict] | None = None
        self._sync_updated: datetime | None = None
        self._sync_last_error: str | None = None

    # ---------- persistence helpers ----------
    def _snapshots_path(self) -> Path:
        return self.dir / "state.json"

    def _models_cache_path(self) -> Path:
        return self.dir / "models_cache.json"

    def _load_snapshots(self) -> list[dict]:
        if self._snapshots is not None:
            return self._snapshots
        path = self._snapshots_path()
        snaps: list[dict] = []
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("snapshots"), list):
                    snaps = [s for s in data["snapshots"] if isinstance(s, dict)]
            except (OSError, json.JSONDecodeError):
                snaps = []
        self._snapshots = snaps
        return snaps

    def _record_snapshot(self, ts: float, usage: GoUsage) -> None:
        snaps = self._load_snapshots()

        def iso(dt: datetime | None) -> str | None:
            return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if dt else None

        snaps.append(
            {
                "t": ts,
                "rp": usage.rolling.percent,
                "rr": iso(usage.rolling.resets_at),
                "wp": usage.weekly.percent,
                "wr": iso(usage.weekly.resets_at),
                "mp": usage.monthly.percent,
                "mr": iso(usage.monthly.resets_at),
            }
        )
        cutoff = ts - SNAPSHOT_KEEP_DAYS * 86400
        snaps[:] = [s for s in snaps if _as_ts(s.get("t")) is not None and (_as_ts(s.get("t")) or 0) >= cutoff]
        try:
            write_json_atomic(self._snapshots_path(), {"snapshots": snaps})
        except OSError:
            pass

    def _load_models(self, force_refresh: bool = False) -> tuple[dict[str, dict], str | None]:
        cache_path = self._models_cache_path()
        now_ts = time.time()
        cached_models: list[dict] = []
        fetched_at = 0.0
        if cache_path.exists():
            try:
                data = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    cached_models = [m for m in data.get("models", []) if isinstance(m, dict) and "id" in m]
                    fetched_at = _num(data.get("fetched_at"))
            except (OSError, json.JSONDecodeError):
                cached_models = []
        need_refresh = force_refresh or not cached_models or (now_ts - fetched_at > MODELS_TTL_SEC)
        error: str | None = None
        if need_refresh:
            try:
                fresh = api.fetch_models(self.config.api_base)
                cached_models = fresh
                try:
                    write_json_atomic(cache_path, {"fetched_at": now_ts, "models": fresh})
                except OSError:
                    pass
            except ApiError as exc:
                error = f"каталог моделей недоступен: {exc.message}"
                if not cached_models:
                    return {}, error
        return {str(m["id"]): m for m in cached_models}, error

    def _models_cache_age(self) -> float:
        cache_path = self._models_cache_path()
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            return time.time() - _num(data.get("fetched_at"))
        except (OSError, json.JSONDecodeError, AttributeError):
            return float("inf")

    # ---------- main refresh ----------
    def refresh(self, fetch_models: bool = False, force_api: bool = False) -> State:
        try:
            return self._refresh(fetch_models=fetch_models, force_api=force_api)
        except Exception as exc:  # keep the tray alive on unexpected errors
            return self.error_state(f"внутренняя ошибка: {exc}")

    def _refresh(self, fetch_models: bool = False, force_api: bool = False) -> State:
        cfg = self.config
        now = datetime.now().astimezone()
        day_hour = cfg.day_start_hour
        today = current_day(now, day_hour)
        today_key = today.isoformat()
        state = State(
            now=now,
            has_api_key=bool(cfg.effective_api_key()),
            budget_percent=cfg.daily_budget_percent,
            history_days=cfg.history_days,
            day_start_hour=day_hour,
        )

        # 1. Model catalog (needed for local DB -> % conversion).
        models, models_error = self._load_models(force_refresh=fetch_models)
        models_refreshed = fetch_models
        if not models:
            state.models_error = models_error

        # 2. API usage meters.
        key = cfg.effective_api_key()
        api_ok = False
        if key:
            now_ts = time.time()
            if not force_api and now_ts < self._api_block_until:
                state.api_error = (
                    f"{self._api_block_reason}; следующий запрос в "
                    f"{datetime.fromtimestamp(self._api_block_until).strftime('%H:%M:%S')}"
                )
            else:
                try:
                    usage = api.fetch_usage(key, cfg.api_base)
                except ApiError as exc:
                    state.api_error = exc.message
                    if exc.retry_after:
                        wait = min(max(float(exc.retry_after), 15.0), 3600.0)
                        self._api_block_until = now_ts + wait
                        self._api_block_reason = "пауза после HTTP 429"
                else:
                    api_ok = True
                    self._api_block_until = 0.0
                    self._api_block_reason = ""
                    self._last_usage = usage
                    self._api_updated = datetime.now(timezone.utc)
                    state.meters = [
                        MeterInfo(
                            key=mkey,
                            label=mlabel,
                            percent=getattr(usage, mkey).percent,
                            status=getattr(usage, mkey).status,
                            resets_at=getattr(usage, mkey).resets_at,
                            share_of_month=share,
                        )
                        for mkey, mlabel, share in METER_SPECS
                    ]
                    self._last_meters = state.meters
                    self._record_snapshot(time.time(), usage)
            if not api_ok and self._last_meters:
                state.meters = self._last_meters
        state.api_updated = self._last_usage.fetched_at.astimezone() if self._last_usage else None

        # 3. Today's estimate from stored API snapshots (works without a key only if snapshots exist).
        day_start_ts = current_day_start_ts(now, day_hour)
        snaps = self._load_snapshots()
        if snaps:
            state.api_today_estimate = estimate_today_from_snapshots(snaps, day_start_ts)

        # 4. Local OpenCode DB (preferred: precise, per local day, works without API key).
        own_map: dict[str, float] = {}
        full_history: list[DayUsage] = []
        state.local_db_path = None
        db_path = resolve_db_path(cfg.local_db_path)
        read_days = max(cfg.history_days, SYNC_KEEP_DAYS)
        if db_path is None:
            if cfg.local_db_path:
                state.local_db_error = f"база OpenCode не найдена: {cfg.local_db_path}"
            else:
                state.local_db_error = "база OpenCode не найдена (укажите путь в настройках)"
        else:
            state.local_db_path = str(db_path)
            since_day = today - timedelta(days=read_days - 1)
            since_ts = int(day_start_timestamp(since_day, day_hour) * 1000)
            result = LocalDbResult()
            if models:
                result = read_usage_by_day(
                    db_path, models, plan=cfg.plan, since_ts_ms=since_ts, day_start_hour=day_hour
                )
                if result.unknown_models and not models_refreshed and self._models_cache_age() > 300:
                    more_models, extra_error = self._load_models(force_refresh=True)
                    if more_models:
                        models = more_models
                        result = read_usage_by_day(
                            db_path, models, plan=cfg.plan, since_ts_ms=since_ts, day_start_hour=day_hour
                        )
                    if extra_error and not models:
                        state.models_error = extra_error
            else:
                result.error = state.models_error or "каталог моделей недоступен"

            if result.error:
                state.local_db_error = result.error
            else:
                state.local_db_available = True
                full_history = [
                    result.days.get(day, DayUsage(day=day))
                    for day in (since_day + timedelta(days=i) for i in range(read_days))
                ]
                own_map = {row.day.isoformat(): row.percent for row in full_history}
                own_today = own_map.get(today_key, 0.0)
                state.own_today_percent = own_today
                state.history = full_history[-cfg.history_days :]
                state.today_percent = own_today
                state.today_source = "local_db"

        # 5. Cloud sync with the other device(s): at most once per sync_interval_sec (>= 10 min).
        sync_configured = bool(cfg.sync_url and cfg.sync_token)
        state.sync_enabled = sync_configured
        if sync_configured:
            if state.local_db_available:
                interval = max(float(cfg.sync_interval_sec), MIN_SYNC_INTERVAL_SEC)
                now_mono = time.monotonic()
                due = self._last_sync_attempt == 0.0 or (now_mono - self._last_sync_attempt) >= interval
                if due:
                    self._last_sync_attempt = now_mono
                    sync_days = {
                        row.day.isoformat(): round(own_map.get(row.day.isoformat(), 0.0), 6)
                        for row in full_history[-SYNC_KEEP_DAYS:]
                    }
                    payload = {
                        "device": cfg.device_id,
                        "name": cfg.device_name or cfg.device_id,
                        "day_start_hour": day_hour,
                        "days": sync_days,
                    }
                    try:
                        self._sync_payloads = sync_push(
                            cfg.sync_url, cfg.sync_token, payload, timeout=SYNC_TIMEOUT_SEC
                        )
                    except SyncError as exc:
                        self._sync_last_error = exc.message
                    else:
                        self._sync_updated = datetime.now(timezone.utc)
                        self._sync_last_error = None
                state.sync_error = self._sync_last_error
                state.sync_updated = self._sync_updated.astimezone() if self._sync_updated else None
                if self._sync_payloads is not None:
                    combined_history, combined_today, devices = _build_sync_view(
                        self._sync_payloads,
                        own_id=cfg.device_id,
                        today_key=today_key,
                        own_map=own_map,
                        own_name=cfg.device_name or cfg.device_id,
                        full_history=full_history,
                        sync_updated=self._sync_updated,
                    )
                    state.history = combined_history[-cfg.history_days :]
                    state.today_percent = combined_today
                    state.today_source = "local_db+sync"
                    state.sync_devices = devices
                elif self._sync_payloads is None and self._sync_last_error is None:
                    # First round not due yet (e.g. manual refresh inside the 10-min window).
                    pass
            else:
                state.sync_error = "синк пропущен: локальная БД недоступна"

        # 6. Fall back to the API snapshot estimate when local DB is unavailable.
        if state.today_source == "none" and state.api_today_estimate is not None:
            state.today_percent = state.api_today_estimate
            state.today_source = "api"

        if state.today_percent is not None and state.budget_percent > 0:
            state.budget_fraction = state.today_percent / state.budget_percent

        if (
            state.today_source in ("local_db", "local_db+sync")
            and state.api_today_estimate is not None
            and state.today_percent is not None
        ):
            state.api_vs_local_gap = state.api_today_estimate - state.today_percent

        return state

    def error_state(self, message: str) -> State:
        now = datetime.now().astimezone()
        return State(
            now=now,
            has_api_key=bool(self.config.effective_api_key()),
            meters=self._last_meters,
            api_updated=self._last_usage.fetched_at.astimezone() if self._last_usage else None,
            budget_percent=self.config.daily_budget_percent,
            history_days=self.config.history_days,
            day_start_hour=self.config.day_start_hour,
            fatal_error=message,
        )
