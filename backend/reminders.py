"""Persistent notification-only reminders."""
import asyncio
import math
import time
from contextlib import closing
from datetime import datetime
from . import clock, db, notifications


def create(user_id, message, *, delay_seconds=None, at=None):
    message = str(message or "").strip()
    if not message or len(message) > 1000:
        raise ValueError("Reminder text must contain 1 to 1000 characters")
    if (delay_seconds is None) == (at is None):
        raise ValueError("Provide either delay_seconds or an ISO date/time with timezone")
    now = time.time()
    if delay_seconds is not None:
        delay = float(delay_seconds)
        if not math.isfinite(delay) or not 1 <= delay <= 5 * 366 * 86400:
            raise ValueError("Choose a delay between one second and five years")
        due = now + delay
    else:
        when = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
        if when.tzinfo is None:
            tz = clock.zone(clock.for_user(user_id))
            if tz is None:
                raise ValueError("Include a timezone offset in the reminder time")
            when = when.replace(tzinfo=tz)   # a bare wall-clock time is in the user's chosen zone
        due = when.timestamp()
        if not now < due <= now + 5 * 366 * 86400:
            raise ValueError("Choose a future time within five years")
    if not notifications.device_config(user_id).get("enabled"):
        raise ValueError("Enable Phone & laptop notifications in Settings and subscribe to your ntfy topic first")
    rid = db.run("INSERT INTO reminders(user_id,message,due,created,next_attempt) VALUES(?,?,?,?,?)",
                 user_id, message, due, now, due)
    return db.one("SELECT * FROM reminders WHERE id=?", rid)


def list_for(user_id):
    return db.all("SELECT * FROM reminders WHERE user_id=? ORDER BY CASE WHEN status IN ('pending','sending') THEN 0 ELSE 1 END, CASE WHEN status IN ('pending','sending') THEN due END ASC, due DESC LIMIT 200", user_id)


def cancel(user_id, rid):
    with closing(db.connect()) as connection:
        cur = connection.execute("UPDATE reminders SET status='cancelled' WHERE id=? AND user_id=? AND status='pending'", (rid, user_id))
        connection.commit()
        return cur.rowcount == 1


async def tick(now=None):
    now = time.time() if now is None else now
    for reminder in db.all("SELECT * FROM reminders WHERE status='pending' AND next_attempt<=? ORDER BY due LIMIT 20", now):
        with closing(db.connect()) as connection:
            cur = connection.execute("UPDATE reminders SET status='sending' WHERE id=? AND status='pending'", (reminder["id"],))
            connection.commit()
            if cur.rowcount != 1:
                continue
        try:
            config = notifications.device_config(reminder["user_id"])
            await notifications.send_devices(config, "Reminder", reminder["message"], click_path="/#scheduled")
        except asyncio.CancelledError:
            db.update("reminders", reminder["id"], status="pending", next_attempt=time.time() + 10)
            raise
        except Exception:
            attempts = reminder["attempts"] + 1
            db.update("reminders", reminder["id"], status="pending", attempts=attempts,
                      next_attempt=now + min(3600, 30 * 2 ** min(attempts - 1, 7)),
                      last_error="Delivery failed. Check ntfy settings and the server connection; retrying automatically.")
        else:
            db.update("reminders", reminder["id"], status="sent", sent=time.time(), last_error=None)


async def worker():
    db.run("UPDATE reminders SET status='pending' WHERE status='sending'")
    while True:
        await tick()
        await asyncio.sleep(1)
