"""The user's time zone (Settings → Time zone), used for scheduling, reminders and the model's sense of "now".

An empty setting means the server's own time zone."""
import os
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def zone(settings: dict | str | None) -> ZoneInfo | None:
    """The chosen zone, or None for the server's local time. Accepts a settings dict or a zone name."""
    name = settings.get("timezone") if isinstance(settings, dict) else settings
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def for_user(user_id: int | None) -> str:
    """The user's saved zone name ("" = server's zone)."""
    from . import db
    row = db.one("SELECT data FROM user_settings WHERE user_id=?", user_id) if user_id is not None else None
    return (row["data"] or {}).get("timezone", "") if row else ""


def valid(name: str) -> bool:
    return not name or zone(name) is not None


def now(settings: dict | str | None = None) -> datetime:
    """The current time, timezone-aware, in the user's zone."""
    tz = zone(settings)
    return datetime.now(tz) if tz else datetime.now().astimezone()


def from_ts(ts: float, settings: dict | str | None = None) -> datetime:
    tz = zone(settings)
    return datetime.fromtimestamp(ts, tz) if tz else datetime.fromtimestamp(ts).astimezone()


def server_zone_name() -> str:
    """A readable name for the server's zone, for the "server default" option in Settings."""
    env = os.environ.get("TZ", "").lstrip(":")
    if env and zone(env):
        return env
    try:
        target = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in target:
            return target.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return datetime.now().astimezone().tzname() or "UTC"
