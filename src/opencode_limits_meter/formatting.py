"""Russian-language formatting helpers for CLI, tooltip and UI."""

from __future__ import annotations

import math
from datetime import datetime

RU_MONTHS_SHORT = ("янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")
RU_WEEKDAYS_SHORT = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def fmt_num(value: float | None, digits: int = 2) -> str:
    if value is None or not isinstance(value, (int, float)) or not math.isfinite(value):
        return "—"
    return f"{value:.{digits}f}".replace(".", ",")


def fmt_percent(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "—"
    return f"{fmt_num(value, digits)}%"


def fmt_int_percent(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{int(round(value))}%"


def fmt_reset(dt: datetime | None, now: datetime | None = None) -> str:
    if dt is None:
        return "—"
    local = dt.astimezone()
    now_local = (now or datetime.now()).astimezone()
    time_str = local.strftime("%H:%M")
    delta_days = (local.date() - now_local.date()).days
    if delta_days == 0:
        return f"сегодня, {time_str}"
    if delta_days == 1:
        return f"завтра, {time_str}"
    if 1 < delta_days < 7:
        return f"{RU_WEEKDAYS_SHORT[local.weekday()]}, {time_str}"
    year = "" if local.year == now_local.year else f" {local.year}"
    return f"{local.day} {RU_MONTHS_SHORT[local.month - 1]}{year}, {time_str}"


def fmt_countdown(dt: datetime | None, now: datetime | None = None) -> str:
    if dt is None:
        return "—"
    now_local = (now or datetime.now()).astimezone()
    target = dt.astimezone()
    total_sec = int((target - now_local).total_seconds())
    if total_sec <= 0:
        return "вот-вот"
    days, rem = divmod(total_sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        return f"{days} дн {hours} ч" if hours else f"{days} дн"
    if hours > 0:
        return f"{hours} ч {minutes} мин"
    return f"{max(1, minutes)} мин"


def fmt_reset_full(dt: datetime | None, now: datetime | None = None) -> str:
    if dt is None:
        return "—"
    return f"{fmt_reset(dt, now)} (через {fmt_countdown(dt, now)})"


def build_tooltip(state) -> str:
    lines = ["OpenCode Go — лимиты"]
    if state.today_percent is not None:
        frac = state.budget_fraction or 0.0
        lines.append(
            f"Сегодня: {fmt_num(state.today_percent)}% из {fmt_num(state.budget_percent)}% "
            f"({int(round(frac * 100))}% дня)"
        )
    else:
        lines.append("Сегодня: нет данных")
    if state.sync_devices:
        parts = [
            f"{'это устройство' if d.is_self else d.name[:18]} {fmt_num(d.today_percent)}%"
            for d in state.sync_devices
        ]
        lines.append("Устройства: " + " · ".join(parts))
    for meter in state.meters:
        short = {"rolling": "5ч", "weekly": "Неделя", "monthly": "Месяц"}.get(meter.key, meter.label)
        lines.append(f"{short}: {int(round(meter.percent))}% · сброс {fmt_reset(meter.resets_at, state.now)}")
    if state.api_error:
        lines.append(f"⚠ API: {state.api_error}")
    if state.sync_error:
        lines.append(f"⚠ Синк: {state.sync_error}")
    return "\n".join(lines)
