"""Convert OpenCode usage tokens into dollars and % of the Go monthly allowance.

The Go plan allowance is shared across models, but each model has its own
dollar-equivalent monthly limit (``go.monthly_usage[plan]``).  A request that
costs $1.50 on a model with a $15 limit uses 10% of the monthly allowance —
exactly like $6 on a model with a $60 limit.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _finite(value: object, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _minutes(hhmm: object) -> int | None:
    if not isinstance(hhmm, str) or ":" not in hhmm:
        return None
    try:
        h, m = hhmm.split(":", 1)
        return int(h) * 60 + int(m)
    except (TypeError, ValueError):
        return None


def _match_condition(cond: object, dt_utc: datetime) -> bool:
    """Evaluate a pricing multiplier condition tree (utc_days / utc_hours / any / all)."""
    if not isinstance(cond, dict):
        return False
    for key, value in cond.items():
        if key == "any":
            if not isinstance(value, list) or not any(_match_condition(c, dt_utc) for c in value):
                return False
        elif key == "all":
            if not isinstance(value, list) or not all(_match_condition(c, dt_utc) for c in value):
                return False
        elif key == "utc_days":
            if not isinstance(value, dict):
                return False
            day = DAY_NAMES[dt_utc.weekday()]
            if "in" in value and day not in value["in"]:
                return False
            if "not_in" in value and day in value["not_in"]:
                return False
        elif key == "utc_hours":
            if not isinstance(value, dict):
                return False
            now_min = dt_utc.hour * 60 + dt_utc.minute + dt_utc.second / 60.0
            for op, bound in value.items():
                bound_min = _minutes(bound)
                if bound_min is None:
                    return False
                if op == "gte" and not (now_min >= bound_min):
                    return False
                if op == "gt" and not (now_min > bound_min):
                    return False
                if op == "lte" and not (now_min <= bound_min):
                    return False
                if op == "lt" and not (now_min < bound_min):
                    return False
                if op not in ("gte", "gt", "lte", "lt"):
                    return False
        else:
            # Unknown condition type: never apply a multiplier we don't understand.
            return False
    return True


def multiplier_factor(model: dict, ts: float) -> float:
    """Return the price multiplier active at a POSIX timestamp (e.g. 2.0 at peak hours)."""
    cost = model.get("cost")
    if not isinstance(cost, dict):
        return 1.0
    multipliers = cost.get("multipliers")
    if not isinstance(multipliers, list) or not multipliers:
        return 1.0
    dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc)
    factor = 1.0
    for entry in multipliers:
        if not isinstance(entry, dict):
            continue
        if _match_condition(entry.get("when"), dt_utc):
            raw_factor = _finite(entry.get("factor", 1.0), 1.0)
            if raw_factor > 0:
                factor *= min(100.0, max(0.01, raw_factor))
    return min(100.0, max(0.01, factor)) if math.isfinite(factor) else 1.0


def _cache_write_price(cache_cfg: object, fallback_input: float) -> float:
    """Cache-write price; OpenCode's DB stores only total write tokens, so for TTL tables take the cheapest."""
    if isinstance(cache_cfg, (int, float)):
        value = _finite(cache_cfg, fallback_input)
        return max(0.0, value)
    if isinstance(cache_cfg, dict) and cache_cfg:
        vals = [_finite(v, -1.0) for v in cache_cfg.values() if isinstance(v, (int, float))]
        vals = [v for v in vals if v >= 0]
        if vals:
            return min(vals)
    return max(0.0, fallback_input)


def _context_threshold(when: object) -> float:
    if not isinstance(when, dict):
        return -1.0
    ctx = when.get("context")
    if not isinstance(ctx, dict):
        return -1.0
    best = -1.0
    for bound in ctx.values():
        try:
            best = max(best, float(bound))
        except (TypeError, ValueError):
            pass
    return best


def _context_matches(when: object, context_tokens: float) -> bool:
    if not isinstance(when, dict):
        return False
    ctx = when.get("context")
    if not isinstance(ctx, dict) or not ctx:
        return False
    # Only context-based overrides are known in the Go catalog; ignore unknown conditions.
    if any(key != "context" for key in when):
        return False
    for op, bound in ctx.items():
        try:
            value = float(bound)
        except (TypeError, ValueError):
            return False
        if op == "gt" and not (context_tokens > value):
            return False
        if op == "gte" and not (context_tokens >= value):
            return False
        if op == "lt" and not (context_tokens < value):
            return False
        if op == "lte" and not (context_tokens <= value):
            return False
        if op not in ("gt", "gte", "lt", "lte"):
            return False
    return True


def _find_override(obj: dict, context_tokens: float) -> dict | None:
    overrides = obj.get("overrides")
    if not isinstance(overrides, list):
        return None
    best: dict | None = None
    best_threshold = -1.0
    for override in overrides:
        if not isinstance(override, dict):
            continue
        if _context_matches(override.get("when"), context_tokens):
            threshold = _context_threshold(override.get("when"))
            if threshold >= best_threshold:
                best = override
                best_threshold = threshold
    return best


def monthly_limit_usd(model: dict, plan: str) -> float | None:
    go = model.get("go")
    if not isinstance(go, dict):
        return None
    limits = go.get("monthly_usage")
    if not isinstance(limits, dict):
        return None
    value = limits.get(plan)
    if isinstance(value, (int, float)):
        number = _finite(value, 0.0)
        if number > 0:
            return min(number, 1e9)
    return None


def compute_usage(
    model: dict,
    tokens: dict,
    ts: float,
    plan: str = "go",
) -> tuple[float, float]:
    """Return ``(cost_usd, percent_of_monthly_allowance)`` for one assistant message.

    ``tokens`` follows OpenCode's DB shape: ``input`` (uncached), ``output``
    (visible output), ``reasoning`` (stored separately and billed at the output
    price, like OpenCode's own cost estimator), ``cache.read`` and
    ``cache.write``.
    """
    limit = monthly_limit_usd(model, plan)
    cost_cfg = model.get("cost")
    if limit is None or not isinstance(cost_cfg, dict):
        return 0.0, 0.0
    text_price = cost_cfg.get("text")
    if not isinstance(text_price, dict):
        return 0.0, 0.0

    n_input = max(0.0, _finite(tokens.get("input"), 0.0))
    n_output = max(0.0, _finite(tokens.get("output"), 0.0)) + max(0.0, _finite(tokens.get("reasoning"), 0.0))
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    n_cache_read = max(0.0, _finite(cache.get("read"), 0.0))
    n_cache_write = max(0.0, _finite(cache.get("write"), 0.0))
    # Same context size OpenCode uses for long-context pricing overrides.
    context_tokens = n_input + n_cache_read + n_cache_write

    try:
        input_obj = text_price.get("input") or {}
        output_obj = text_price.get("output") or {}
        if not isinstance(input_obj, dict) or not isinstance(output_obj, dict):
            return 0.0, 0.0

        input_override = _find_override(input_obj, context_tokens)
        output_override = _find_override(output_obj, context_tokens)

        input_price = max(0.0, _finite(
            (input_override.get("price") if input_override and "price" in input_override else input_obj.get("price")) or 0.0
        ))
        output_price = max(0.0, _finite(
            (output_override.get("price") if output_override and "price" in output_override else output_obj.get("price")) or 0.0
        ))

        cache_cfg = input_obj.get("cache") or {}
        if input_override and isinstance(input_override.get("cache"), dict):
            cache_cfg = input_override["cache"]
        if isinstance(cache_cfg, dict):
            cache_read_price = max(0.0, _finite(cache_cfg.get("read"), 0.0))
            cache_write_price = _cache_write_price(cache_cfg.get("write"), input_price)
        else:
            cache_read_price = 0.0
            cache_write_price = input_price
    except (TypeError, ValueError, AttributeError):
        return 0.0, 0.0

    usd = (
        n_input * input_price
        + n_output * output_price
        + n_cache_read * cache_read_price
        + n_cache_write * cache_write_price
    ) / 1_000_000.0
    usd *= multiplier_factor(model, ts)
    if not math.isfinite(usd) or usd < 0:
        return 0.0, 0.0
    percent = usd / limit * 100.0
    if not math.isfinite(percent):
        return 0.0, 0.0
    return usd, max(0.0, min(100.0, percent))
