"""Minimal client for the OpenCode Go usage and model-catalog endpoints."""

from __future__ import annotations

import json
import math
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone

USER_AGENT = "OpenCodeLimitsMeter/0.1"
MAX_API_RESPONSE_BYTES = 4 * 1024 * 1024


def _reject_json_constant(value: str):
    raise ValueError(f"non-finite JSON number: {value}")


def _clean_error_text(text: str) -> str:
    return "".join(ch for ch in str(text) if ch.isprintable())[:200]


class ApiError(Exception):
    """Human-readable API / network error."""

    def __init__(self, message: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.retry_after = retry_after


@dataclass
class Meter:
    status: str
    percent: float
    resets_at: datetime | None


@dataclass
class GoUsage:
    rolling: Meter
    weekly: Meter
    monthly: Meter
    fetched_at: datetime


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _request_json(url: str, api_key: str | None = None, timeout: float = 15.0) -> dict:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(MAX_API_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        message = ""
        try:
            parsed = json.loads(body)
            err = parsed.get("error") if isinstance(parsed, dict) else None
            if isinstance(err, dict):
                message = str(err.get("message") or err.get("type") or "")
            elif isinstance(err, str):
                message = err
        except Exception:
            message = body.strip()[:200]
        message = _clean_error_text(message)
        if exc.code == 401:
            text = "API-ключ недействителен или отсутствует (HTTP 401)"
        elif exc.code == 403:
            text = "Ключ не подходит для Go или нет активной подписки (HTTP 403)"
            if message:
                text += f": {message}"
        elif exc.code == 429:
            text = "Слишком много запросов (HTTP 429)"
        elif exc.code == 503:
            text = "Сервис временно недоступен (HTTP 503)"
        else:
            text = f"HTTP {exc.code}" + (f": {message}" if message else "")
        retry_after = None
        try:
            ra = exc.headers.get("Retry-After") if exc.headers else None
            if ra:
                retry_after = float(ra)
        except (TypeError, ValueError):
            pass
        raise ApiError(text, status=exc.code, retry_after=retry_after) from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise ApiError(f"Нет соединения с opencode.ai: {reason}") from exc
    except TimeoutError as exc:
        raise ApiError("Таймаут запроса к opencode.ai") from exc
    if len(data) > MAX_API_RESPONSE_BYTES:
        raise ApiError("Слишком большой ответ API")
    raw = data.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise ApiError("Некорректный ответ API (не JSON)") from exc
    if not isinstance(parsed, dict):
        raise ApiError("Некорректный ответ API")
    return parsed


def _parse_meter(raw: object, name: str) -> Meter:
    if not isinstance(raw, dict):
        raise ApiError(f"В ответе API нет метра «{name}»")
    try:
        percent = float(raw.get("percent", 0))
    except (TypeError, ValueError):
        percent = 0.0
    if not math.isfinite(percent):
        percent = 0.0
    percent = min(100.0, max(0.0, percent))
    status = str(raw.get("status") or "ok")
    status = "".join(ch for ch in status if ch.isprintable())[:32] or "ok"
    return Meter(
        status=status,
        percent=percent,
        resets_at=_parse_iso(raw.get("resetsAt")),
    )


def fetch_usage(api_key: str, base_url: str = "https://opencode.ai", timeout: float = 15.0) -> GoUsage:
    """GET /inference/go/v1/usage — rolling (5h), weekly and monthly meters."""
    if not api_key:
        raise ApiError("API-ключ не задан")
    url = f"{base_url.rstrip('/')}/inference/go/v1/usage"
    data = _request_json(url, api_key=api_key, timeout=timeout)
    usage = data.get("usage")
    if not isinstance(usage, dict):
        raise ApiError("В ответе API нет поля usage")
    return GoUsage(
        rolling=_parse_meter(usage.get("rolling"), "rolling"),
        weekly=_parse_meter(usage.get("weekly"), "weekly"),
        monthly=_parse_meter(usage.get("monthly"), "monthly"),
        fetched_at=datetime.now(timezone.utc),
    )


def fetch_models(base_url: str = "https://opencode.ai", timeout: float = 15.0) -> list[dict]:
    """GET /inference/go/v1/models — public Go catalog with pricing and monthly limits."""
    url = f"{base_url.rstrip('/')}/inference/go/v1/models"
    data = _request_json(url, timeout=timeout)
    models = data.get("data")
    if not isinstance(models, list):
        raise ApiError("В ответе каталога моделей нет поля data")
    return [m for m in models if isinstance(m, dict) and isinstance(m.get("id"), str)]
