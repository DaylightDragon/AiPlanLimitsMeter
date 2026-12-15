"""Client for the small Vercel + Upstash sync backend (one JSON request per round)."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

from .api import USER_AGENT, _reject_json_constant

# The server keeps at most this many day entries per device.
SYNC_KEEP_DAYS = 10
# Never hit the sync server more often than this (seconds), even on manual refreshes.
MIN_SYNC_INTERVAL_SEC = 600.0
# Short timeout: on a bad connection the round is skipped and the next timer tick retries.
SYNC_TIMEOUT_SEC = 4.0
# Response from the server is tiny; refuse anything much larger.
MAX_SYNC_RESPONSE_BYTES = 512 * 1024
MAX_SYNC_DEVICES = 32
DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: do not forward the bearer token to another URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


def _validate_sync_url(url: str) -> None:
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
    except ValueError as exc:
        raise SyncError("некорректный URL синка") from exc
    if parts.scheme not in ("http", "https") or not host:
        raise SyncError("URL синка должен начинаться с https://")
    if parts.scheme == "http" and host not in ("localhost", "127.0.0.1", "::1"):
        raise SyncError("URL синка должен использовать https:// (http допустим только для localhost)")


def _parse_sync_response(raw: bytes | str) -> dict[str, dict]:
    """Validate and normalize the JSON returned by the sync server."""
    if isinstance(raw, bytes):
        if len(raw) > MAX_SYNC_RESPONSE_BYTES:
            raise SyncError("слишком большой ответ сервера синка")
        raw = raw.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise SyncError("некорректный ответ сервера синка") from exc
    devices = parsed.get("devices") if isinstance(parsed, dict) else None
    if not isinstance(devices, dict):
        raise SyncError("в ответе сервера синка нет devices")
    if len(devices) > MAX_SYNC_DEVICES:
        raise SyncError("слишком много устройств в ответе сервера синка")
    result: dict[str, dict] = {}
    for dev_id, payload in devices.items():
        if isinstance(dev_id, str) and DEVICE_ID_RE.match(dev_id) and isinstance(payload, dict):
            result[dev_id] = payload
    return result


class SyncError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def sync_push(url: str, token: str, payload: dict, timeout: float = SYNC_TIMEOUT_SEC) -> dict[str, dict]:
    """POST this device's days; return the full ``devices`` map from the server."""
    if not url or not token:
        raise SyncError("URL или токен синка не заданы")
    _validate_sync_url(url)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_SYNC_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            message = f"сервер синка вернул редирект (HTTP {exc.code})"
        elif exc.code == 401:
            message = "неверный токен синка (HTTP 401)"
        elif exc.code == 404:
            message = "URL синка не найден (HTTP 404)"
        elif exc.code == 429:
            message = "сервер синка перегружен (HTTP 429)"
        elif exc.code == 503:
            message = "хранилище синка недоступно (HTTP 503)"
        else:
            message = f"сервер синка ответил HTTP {exc.code}"
        raise SyncError(message) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SyncError("сервер синка недоступен — раунд пропущен") from exc
    if len(raw) > MAX_SYNC_RESPONSE_BYTES:
        raise SyncError("слишком большой ответ сервера синка")
    return _parse_sync_response(raw)
