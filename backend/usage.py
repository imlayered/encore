"""Token usage as reported by the model, with the GPU time and energy each request took."""
import time
from decimal import Decimal

from . import clock, db, power


BUILT_IN = "Qwen4-35B-A3B (built-in)"


def record(user_id, kind, usage, model=None):
    if user_id is None or not usage:
        return
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    if prompt is None or completion is None:
        return
    details = usage.get("prompt_tokens_details") or {}
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if cached is None:
        cached = usage.get("cache_read_input_tokens")
    info = usage.get("_encore") or {}
    try:
        energy = power.energy_for(user_id, info)
    except Exception:  # noqa: BLE001 - never lose the token count over the meter
        energy = None
    db.run("INSERT INTO usage_events(user_id,created,kind,prompt_tokens,completion_tokens,model,cached_tokens,seconds,"
           "energy_wh,local) VALUES(?,?,?,?,?,?,?,?,?,?)",
           user_id, time.time(), kind, max(0, int(prompt)), max(0, int(completion)), (model or BUILT_IN)[:200],
           max(0, int(cached)) if isinstance(cached, (int, float)) else None, info.get("seconds"), energy,
           None if not info else int(bool(info.get("local"))))


ACCESS_LIMIT = "You reached your monthly spend limit. Review your limit in Usage to resume this action."
SYSTEM_LIMIT = "Your monthly spend limit for system tasks has been reached."
SYSTEM_KINDS = {"title", "suggestions", "memory"}
LIMIT_FIELDS = ("notice", "system", "access", "remote_input", "remote_output")


def spend_status(user_id, *, display=False):
    row = db.one("SELECT data FROM spend_limits WHERE user_id=?", user_id)
    settings = dict.fromkeys(LIMIT_FIELDS) | (row["data"] if row else {})
    status = {"settings": settings, "notice": False, "system": False, "access": False}
    if not display and all(settings[key] is None for key in ("notice", "system", "access")):
        return status

    now = clock.now(clock.for_user(user_id))
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if now.month == 12:
        end = start.replace(year=now.year + 1, month=1)
    else:
        end = start.replace(month=now.month + 1)
    monthly = db.one(
        "SELECT SUM(CASE WHEN local=1 THEN energy_wh END) wh, "
        "COALESCE(SUM(CASE WHEN local=0 THEN prompt_tokens END),0) input, "
        "COALESCE(SUM(CASE WHEN local=0 THEN completion_tokens END),0) output "
        "FROM usage_events WHERE user_id=? AND created>=? AND created<?",
        user_id, start.timestamp(), end.timestamp(),
    )
    meter = power.settings_for(user_id)
    dollars = meter["currency"].upper() in ("$", "USD", "US$")
    usd_power = meter["price_kwh"] if dollars else None
    rates = {}
    for direction in ("input", "output"):
        override = settings[f"remote_{direction}"]
        rates[direction] = override if override is not None else (meter[f"cloud_{direction}"] if dollars else None)
    electricity = None
    if monthly["wh"] is not None and usd_power is not None:
        electricity = Decimal(str(monthly["wh"])) * Decimal(str(usd_power)) / 1000
    remote = None
    for direction, rate in rates.items():
        if rate is not None and monthly[direction]:
            remote = (remote or Decimal(0)) + monthly[direction] * Decimal(str(rate)) / 1_000_000
    cost = (electricity or Decimal(0)) + (remote or Decimal(0))
    for key in ("notice", "system", "access"):
        limit = settings[key]
        status[key] = limit is not None and cost >= Decimal(str(limit))
    return status | {
        "spend": float(cost),
        "remote_spend": float(remote) if remote is not None else None,
        "electricity_spend": float(electricity) if electricity is not None else None,
        "remote_rates": rates,
        "reset_date": end.date().isoformat(),
    }


def check_model_access(user_id, kind):
    if user_id is None:
        return
    status = spend_status(user_id)
    if status["access"]:
        raise RuntimeError(ACCESS_LIMIT)
    if kind in SYSTEM_KINDS and status["system"]:
        raise RuntimeError(SYSTEM_LIMIT)
