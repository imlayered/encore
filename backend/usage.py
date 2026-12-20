"""Token usage as reported by the model, with the GPU time and energy each request took."""
import time
from . import db, power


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
