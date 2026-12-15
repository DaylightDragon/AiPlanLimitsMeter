"""Console output for ``--once`` mode."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from .config import Config, resolve_config_path
from .formatting import fmt_num, fmt_percent, fmt_reset_full
from .tracker import State, Tracker


def state_to_dict(state: State) -> dict:
    def iso(dt: datetime | None) -> str | None:
        return dt.isoformat() if isinstance(dt, datetime) else None

    return {
        "now": iso(state.now),
        "today_percent": state.today_percent,
        "own_today_percent": state.own_today_percent,
        "today_source": state.today_source,
        "day_start_hour": state.day_start_hour,
        "budget_percent": state.budget_percent,
        "budget_fraction": state.budget_fraction,
        "api_today_estimate": state.api_today_estimate,
        "api_vs_local_gap": state.api_vs_local_gap,
        "api_error": state.api_error,
        "api_updated": iso(state.api_updated),
        "has_api_key": state.has_api_key,
        "meters": [
            {
                "key": m.key,
                "label": m.label,
                "percent": m.percent,
                "status": m.status,
                "resets_at": iso(m.resets_at),
                "share_of_month": m.share_of_month,
            }
            for m in state.meters
        ],
        "history": [
            {"day": d.day.isoformat(), "percent": round(d.percent, 6), "requests": d.requests}
            for d in state.history
        ],
        "local_db_available": state.local_db_available,
        "local_db_path": state.local_db_path,
        "local_db_error": state.local_db_error,
        "models_error": state.models_error,
        "sync_enabled": state.sync_enabled,
        "sync_error": state.sync_error,
        "sync_updated": iso(state.sync_updated),
        "sync_devices": [
            {
                "device_id": d.device_id,
                "name": d.name,
                "today_percent": d.today_percent,
                "updated": iso(d.updated),
                "is_self": d.is_self,
            }
            for d in state.sync_devices
        ],
        "fatal_error": state.fatal_error,
    }


def _text_bar(fraction: float, width: int = 24) -> str:
    filled = max(0, min(width, int(round(fraction * width))))
    return "█" * filled + "░" * (width - filled)


def render_text(state: State) -> str:
    lines: list[str] = []
    lines.append(f"OpenCode Go — лимиты · {state.now.strftime('%d.%m.%Y %H:%M:%S')} · день с {state.day_start_hour:02d}:00")
    lines.append("")
    if state.fatal_error:
        lines.append(f"⚠ {state.fatal_error}")
        lines.append("")
    if state.today_percent is not None:
        frac = state.budget_fraction or 0.0
        lines.append(
            f"Сегодня: {fmt_percent(state.today_percent)} из {fmt_percent(state.budget_percent)} "
            f"месячного лимита ({fmt_percent(frac * 100, 0)} дневного бюджета)"
        )
        lines.append(f"  [{_text_bar(frac)}]")
        left = state.budget_percent - state.today_percent
        if left >= 0:
            lines.append(f"  Осталось на сегодня: {fmt_percent(left)} месячного лимита")
        else:
            lines.append(f"  Перерасход дневного бюджета: {fmt_percent(-left)} месячного лимита")
    else:
        lines.append("Сегодня: нет данных")
    if state.today_source == "local_db+sync":
        own = state.own_today_percent if state.own_today_percent is not None else 0.0
        others = sum(d.today_percent for d in state.sync_devices if not d.is_self)
        lines.append(
            f"  Это устройство: {fmt_percent(own)} · другие: {fmt_percent(others)} · "
            f"устройств в синке: {len(state.sync_devices)}"
        )
    if state.today_source == "local_db":
        lines.append("  Источник: локальная база OpenCode (точно по токенам и ценам)")
    elif state.today_source == "local_db+sync":
        lines.append("  Источник: локальная база OpenCode + синк устройств")
    elif state.today_source == "api":
        lines.append("  Источник: оценка по снимкам API (±0,2% месячного лимита)")
    if state.sync_error:
        lines.append(f"  ⚠ Синк: {state.sync_error}")
    if state.api_vs_local_gap is not None and state.api_vs_local_gap >= 1.0:
        lines.append(
            f"  ⚠ По API сегодня израсходовано примерно на {fmt_percent(state.api_vs_local_gap, 1)} больше — "
            "возможно, есть использование с другого устройства"
        )
    lines.append("")

    lines.append("Лимиты Go (API):")
    if state.meters:
        for meter in state.meters:
            status = "rate-limited" if meter.status != "ok" else "ok"
            lines.append(
                f"  {meter.label}: {fmt_percent(meter.percent, 0)} ({status}) · сброс {fmt_reset_full(meter.resets_at, state.now)}"
            )
    elif not state.has_api_key:
        lines.append("  API-ключ не задан — метры 5ч/неделя/месяц недоступны.")
        lines.append("  Создайте Personal API key в Console → Account и укажите его в настройках")
        lines.append("  или в переменной окружения OPENCODE_API_KEY.")
    else:
        lines.append("  Пока нет данных.")
    if state.api_error:
        lines.append(f"  ⚠ Ошибка API: {state.api_error}")
    lines.append("")

    if state.history:
        lines.append(
            f"Последние {state.history_days} дн. (% месячного лимита; дневной бюджет {fmt_percent(state.budget_percent)}):"
        )
        max_val = max([state.budget_percent * 1.25] + [d.percent for d in state.history])
        for day in state.history:
            frac = day.percent / state.budget_percent if state.budget_percent else 0
            bar = _text_bar(day.percent / max_val, 20) if max_val > 0 else ""
            marker = " ← сегодня" if day.day == state.now.date() else ""
            lines.append(f"  {day.day.strftime('%d.%m')} {bar} {fmt_percent(day.percent)} ({fmt_percent(frac * 100, 0)} бюджета){marker}")
        lines.append("")

    foot = []
    if state.api_updated:
        foot.append(f"API обновлён {state.api_updated.strftime('%H:%M:%S')}")
    else:
        foot.append("API не обновлялся")
    if state.local_db_available and state.local_db_path:
        foot.append(f"БД: {state.local_db_path}")
    elif state.local_db_error:
        foot.append(f"БД: {state.local_db_error}")
    if state.models_error:
        foot.append(f"модели: {state.models_error}")
    if state.sync_enabled:
        foot.append(f"синк {state.sync_updated.strftime('%H:%M:%S')}" if state.sync_updated else "синк: ещё не было обмена")
    lines.append(" · ".join(foot))
    return "\n".join(lines)


def run_once(config_path: str | Path | None = None, as_json: bool = False) -> int:
    cfg_path = resolve_config_path(config_path)
    cfg = Config.load(cfg_path)
    tracker = Tracker(cfg)
    state = tracker.refresh(fetch_models=True, force_api=True)
    if as_json:
        print(json.dumps(state_to_dict(state), ensure_ascii=False, indent=2))
    else:
        print(render_text(state))
    return 0
