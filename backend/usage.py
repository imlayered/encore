"""Token usage as reported by the model."""
import time
from . import db


BUILT_IN = "Qwen4-35B-A3B (built-in)"


def record(user_id, kind, usage, model=None):
    if user_id is None or not usage:
        return
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    if prompt is None or completion is None:
        return
    db.run("INSERT INTO usage_events(user_id,created,kind,prompt_tokens,completion_tokens,model) VALUES(?,?,?,?,?,?)",
           user_id, time.time(), kind, max(0, int(prompt)), max(0, int(completion)), (model or BUILT_IN)[:200])
