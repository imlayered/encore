"""A log of security-relevant events: logins, device pairing, GPU-sharing decisions.

Kept per user and shown under Settings → Account. Logging never raises, so it can't break the
action it records.
"""
import time

from . import db

db.SCHEMA += """
CREATE TABLE IF NOT EXISTS audit_events (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  action TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_user ON audit_events(user_id, id);
"""

MAX_DETAIL = 300


def log(user_id, action: str, detail: str = ""):
    if user_id is None:
        return
    try:
        db.run("INSERT INTO audit_events(user_id,action,detail,created) VALUES(?,?,?,?)",
               user_id, str(action)[:60], str(detail or "")[:MAX_DETAIL], time.time())
    except Exception:  # noqa: BLE001 - never let logging break the action it records
        pass


def list_for(user_id: int, limit: int = 50) -> list[dict]:
    return db.all("SELECT id, action, detail, created FROM audit_events WHERE user_id=? ORDER BY id DESC LIMIT ?",
                  user_id, max(1, min(200, int(limit))))


def clear(user_id: int):
    db.run("DELETE FROM audit_events WHERE user_id=?", user_id)