"""Server-wide tool-call limits, set by admins in Settings. Each is the most tool calls one reply may make."""
from . import db

DEFAULTS = {"chat": 6, "task": 20, "coding": 80}
MAX_LIMIT = 10000


def get() -> dict:
    row = db.one("SELECT data FROM server_settings WHERE key='tool_limits'")
    data = row["data"] if row and isinstance(row["data"], dict) else {}
    out = {}
    for key, default in DEFAULTS.items():
        try:
            out[key] = max(1, min(MAX_LIMIT, int(data.get(key, default))))
        except (TypeError, ValueError):
            out[key] = default
    return out


def save(values: dict) -> dict:
    data = get() | {k: max(1, min(MAX_LIMIT, int(v))) for k, v in values.items() if k in DEFAULTS and v is not None}
    db.run("INSERT INTO server_settings(key,data) VALUES('tool_limits',?) ON CONFLICT(key) DO UPDATE SET data=excluded.data", data)
    return get()
