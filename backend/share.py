"""GPU sharing between encore servers: buddies who lend each other their model servers.

Each encore that shares runs a small gateway on its own port (ENCORE_SHARE_PORT), apart from the app.
The gateway speaks the OpenAI chat API and nothing else: a buddy can list the models you share and
stream chat completions from them. It can't reach the app, your chats, devices or coding agents, and
it stores no prompts or replies, only who used it, when and how many tokens.

Pairing: you make an invite (your gateway's address plus a one-time code) and send it to a friend.
Their encore redeems it at your gateway for a key, kept hashed here and encrypted there, and adds your
GPU to their model connections. If they share too, their invite rides along and you get theirs.

Using it: a buddy needs an approved request, which they can ask for at any time. You get a
notification (ntfy, and in the app) to approve or deny. During your away hours an unanswered request
is approved by itself after a short wait (30 seconds unless you choose otherwise); outside them it
waits for you, unless you set a (longer) wait for those too. An approval doesn't run out: it lasts
until the owner ends that buddy's access (or removes the buddy), and then the buddy asks again.

Away from the computer: the owner can name one of their devices (a computer running the encore agent,
normally the one with the GPU). encore then asks it, only while a request waits, how long since the
last keyboard or mouse input and how busy its CPU, GPU and disks are. No input idle for a while (or
a locked screen) counts like away hours; a busy computer holds every automatic approval until it
calms down. The owner can still approve by hand at any time.

The network is up to you: the gateway URL can be anything your buddies can reach. docker-compose has
an optional Tailscale sidecar (profile "share") that puts only the gateway on a tailnet, apart from
your own Tailscale; encore then reaches buddies through that sidecar's proxy (ENCORE_SHARE_PROXY).
"""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from . import agent, audit, clock, db, devices, notifications, provider_keys, providers

INVITE_TTL = 7 * 86400
DEFAULT_HOURS = 2.0
MAX_HOURS = 12.0
MAX_BODY = 16 * 1024 * 1024          # images ride along as base64
STREAMS_PER_BUDDY = 2                 # a coding agent and one helper
WAIT_PING = 10                        # seconds between keep-alive lines while a request waits for approval
WAIT_WITHOUT_AUTO = 600               # how long a request waits when the owner never auto-approves
MODELS_TTL = 30
MAX_WINDOWS = 14
FAILED_AUTH_LIMIT = 20                # per address per 10 minutes
INVITE_PREFIX = "encore-buddy:"
PEER = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MESSAGE_KEYS = {"role", "content", "tool_calls", "tool_call_id", "name", "reasoning_content"}
ROLES = {"system", "user", "assistant", "tool"}

# auto_seconds: wait before an unanswered request is approved during away hours; outside_seconds: outside
# them. 0 = never (the owner answers).
# watch_device: the device asked whether you're at the computer (None = don't ask); idle_minutes: no input
# for this long counts as away (0 = don't use it); busy_percent: CPU, GPU or disk use at or above this holds
# automatic approvals (0 = don't check).
DEFAULTS = {"enabled": False, "name": "", "connections": [], "away": None, "auto_seconds": 30, "outside_seconds": 0, "url": "",
            "watch_device": None, "idle_minutes": 10, "busy_percent": 50, "quota_tokens": 0}
MAX_WAIT = 24 * 3600
MAX_IDLE_MINUTES = 240
PRESENCE_TTL = 20          # a reading is reused this long
PRESENCE_FRESH = 45        # an automatic approval needs a reading at most this old
PRESENCE_TIMEOUT = 12      # the device samples for ~2 s
BUSY_RETRY = 60            # a busy computer is asked again this much later
ANSWER_TOKEN_TTL = 24 * 3600   # the Approve/Deny link in a notification stops working after this

_models_cache: dict[int, tuple[float, dict]] = {}
_streams: dict[int, int] = {}
_failed: dict[str, list] = {}
_waiters: dict[int, asyncio.Event] = {}     # request id -> set when it's decided


class ShareError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


# ---------------------------------------------------------------------------------------- settings
def load(user_id: int) -> dict:
    row = db.one("SELECT data FROM share_settings WHERE user_id=?", user_id)
    stored = row["data"] if row else {}
    data = {**DEFAULTS, **stored}
    old = data.pop("auto_minutes", None)
    if "auto_seconds" not in stored and isinstance(old, int) and old != 10:   # 10 minutes was the old default
        data["auto_seconds"] = old * 60
    if not data.get("peer"):
        data["peer"] = secrets.token_urlsafe(18)
        _store(user_id, data)
    return data


def _store(user_id: int, data: dict):
    db.run("INSERT INTO share_settings(user_id,data) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET data=excluded.data", user_id, data)


def _time(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
        raise ShareError(400, "Times must look like 22:00")
    return value


def save(user_id: int, changes: dict) -> dict:
    data = load(user_id)
    if "enabled" in changes:
        data["enabled"] = bool(changes["enabled"])
    if "name" in changes:
        data["name"] = " ".join(str(changes["name"] or "").split())[:40]
    if "connections" in changes:
        allowed = {row["id"] for row in shareable(user_id)}
        data["connections"] = [c for c in changes["connections"] or [] if isinstance(c, int) and c in allowed]
    if "away" in changes:
        away = changes["away"]
        if away is None:
            data["away"] = None
        else:
            if isinstance(away, dict):
                away = [away]
            if not isinstance(away, list) or not away or len(away) > MAX_WINDOWS:
                raise ShareError(400, f"Add between 1 and {MAX_WINDOWS} sets of hours, or share at any time")
            data["away"] = [_window_setting(w) for w in away]
    if "watch_device" in changes:
        device = changes["watch_device"] or None
        if device is not None and not db.one("SELECT id FROM devices WHERE id=? AND user_id=?", device, user_id):
            raise ShareError(400, "Choose one of your devices")
        data["watch_device"] = device
        _presence.pop(user_id, None)
    for key, top in (("idle_minutes", MAX_IDLE_MINUTES), ("busy_percent", 100)):
        if key in changes:
            try:
                data[key] = max(0, min(top, int(changes[key])))
            except (TypeError, ValueError):
                raise ShareError(400, "Use a whole number") from None
    for key in ("auto_seconds", "outside_seconds"):
        if key in changes:
            try:
                data[key] = max(0, min(MAX_WAIT, int(changes[key])))
            except (TypeError, ValueError):
                raise ShareError(400, "Auto-approve must be a number of seconds") from None
    if "quota_tokens" in changes:
        try:
            data["quota_tokens"] = max(0, int(changes["quota_tokens"]))
        except (TypeError, ValueError):
            raise ShareError(400, "Token limit must be a whole number") from None
    if "url" in changes:
        url = str(changes["url"] or "").strip().rstrip("/")
        if url:
            try:
                url = providers.normalize_url(url).removesuffix("/v1")
            except ValueError as exc:
                raise ShareError(400, str(exc)) from exc
        data["url"] = url
    _store(user_id, data)
    _models_cache.pop(user_id, None)
    return data


def _window_setting(w) -> dict:
    if not isinstance(w, dict):
        raise ShareError(400, "Each set of hours needs a start, an end and days")
    days = sorted({d for d in w.get("days") or [] if isinstance(d, int) and 0 <= d <= 6})
    if not days:
        raise ShareError(400, "Pick at least one day for each set of hours")
    return {"start": _time(w.get("start")), "end": _time(w.get("end")), "days": days}


def windows(data: dict) -> list[dict]:
    """The away hours as a list of {start, end, days}; older settings kept a single one."""
    away = data.get("away")
    return [away] if isinstance(away, dict) else list(away or [])


def display_name(user_id: int, data: dict | None = None) -> str:
    data = data or load(user_id)
    if data.get("name"):
        return data["name"]
    row = db.one("SELECT data FROM user_settings WHERE user_id=?", user_id)
    name = ((row["data"] or {}).get("display_name") if row else "") or ""
    if not name:
        user = db.one("SELECT username FROM users WHERE id=?", user_id)
        name = user["username"] if user else "A buddy"
    return name[:40]


def shareable(user_id: int) -> list[dict]:
    """Connections this user may lend: their own (admins: also shared ones), never a buddy's or a Claude API."""
    return [row for row in providers.visible(user_id)
            if row["kind"] in ("openai", "llama") and not row.get("buddy_peer") and providers.can_edit(row, user_id)]


# ------------------------------------------------------------------------------------ away hours
def _spans(data: dict, now: datetime) -> list[tuple[datetime, datetime]]:
    """Every away-hours span from yesterday to a week ahead, overlapping and touching ones merged."""
    spans = []
    for w in windows(data):
        sh, sm = map(int, w["start"].split(":"))
        eh, em = map(int, w["end"].split(":"))
        length = timedelta(minutes=((eh * 60 + em) - (sh * 60 + sm)) % (24 * 60) or 24 * 60)
        for offset in range(-1, 8):
            start = (now + timedelta(days=offset)).replace(hour=sh, minute=sm, second=0, microsecond=0)
            if start.weekday() in w["days"]:
                spans.append((start, start + length))
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def window(data: dict, now: datetime | None = None, settings=None) -> dict:
    """Whether buddies may use the GPU now: {"open", "closes" (ts or None), "opens" (ts or None)}."""
    now = now or clock.now(settings)
    if not windows(data):
        return {"open": True, "closes": None, "opens": None}
    spans = _spans(data, now)
    for start, end in spans:
        if start <= now < end:
            return {"open": True, "closes": end.timestamp(), "opens": None}
    upcoming = [start for start, _ in spans if start > now]
    return {"open": False, "closes": None, "opens": min(upcoming).timestamp() if upcoming else None}


def _describe_days(days: list[int]) -> str:
    if days == list(range(7)):
        return "every day"
    if days == list(range(5)):
        return "Mon–Fri"
    if days == [5, 6]:
        return "weekends"
    return ", ".join(DAYS[d] for d in days)


def describe_hours(data: dict) -> str:
    found = windows(data)
    if not found:
        return "any time"
    return "; ".join(f"{w['start']}–{w['end']}, {_describe_days(w['days'])}" for w in found)


def _settings_tz(user_id):
    return clock.for_user(user_id)


def _hhmm(ts: float, user_id: int) -> str:
    return clock.from_ts(ts, _settings_tz(user_id)).strftime("%a %H:%M")


# ------------------------------------------------------------------------------------- presence
_presence: dict[int, dict] = {}            # user id -> latest reading from their watched device
_presence_tasks: dict[int, asyncio.Task] = {}
_held: dict[int, str] = {}                 # request id -> why its automatic approval is on hold
_loop: asyncio.AbstractEventLoop | None = None


def _watched(data: dict, user_id: int) -> int | None:
    device = data.get("watch_device")
    if device and db.one("SELECT id FROM devices WHERE id=? AND user_id=?", device, user_id):
        return device
    return None


async def _read_presence(user_id: int, device: int):
    try:
        result = await devices.call(device, "_presence", {}, timeout=PRESENCE_TIMEOUT, wait_online=0)
        reading = result.get("display") or {}
        if not result.get("ok"):
            error = str(reading.get("error") or "")
            reading = {"error": "Update the encore agent on that computer to use this" if "unknown tool" in error else error or "The check failed"}
    except Exception as exc:  # noqa: BLE001 - offline, timed out: the reading says so
        reading = {"error": str(exc) or type(exc).__name__}
    _presence[user_id] = {**reading, "device": device, "at": time.time()}


def _refresh(user_id: int, device: int):
    global _loop
    task = _presence_tasks.get(user_id)
    if task and not task.done():
        return task
    try:
        _loop = asyncio.get_running_loop()
    except RuntimeError:          # a sync endpoint in a worker thread: hand it to the server's loop
        if _loop and _loop.is_running():
            _loop.call_soon_threadsafe(lambda: _refresh(user_id, device))
        return None
    task = _presence_tasks[user_id] = _loop.create_task(_read_presence(user_id, device))
    return task


def presence(user_id: int, data: dict) -> dict | None:
    """The latest reading from the watched device (asking for a new one when it's old), or None."""
    device = _watched(data, user_id)
    if not device:
        return None
    entry = _presence.get(user_id)
    if entry and entry["device"] != device:
        entry = None
    if not entry or time.time() - entry["at"] > PRESENCE_TTL:
        _refresh(user_id, device)
    return entry


async def fresh_presence(user_id: int, data: dict | None = None) -> dict | None:
    """Like presence(), but waits (a few seconds) for a reading that isn't old."""
    data = data or load(user_id)
    entry = presence(user_id, data)
    if entry and time.time() - entry["at"] <= PRESENCE_TTL:
        return entry
    task = _presence_tasks.get(user_id)
    if task:
        try:
            await asyncio.wait_for(asyncio.shield(task), PRESENCE_TIMEOUT + 2)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            pass
    return presence(user_id, data)


def _usable(entry: dict | None, max_age: float = PRESENCE_FRESH) -> dict | None:
    return entry if entry and not entry.get("error") and time.time() - entry["at"] <= max_age else None


def _idle_away(data: dict, entry: dict | None) -> bool:
    entry = _usable(entry)
    if not entry or not data["idle_minutes"]:
        return False
    idle = entry.get("idle_seconds")
    return entry.get("locked") is True or (idle is not None and idle >= data["idle_minutes"] * 60)


def _busy(data: dict, entry: dict | None) -> str | None:
    """What's keeping the computer busy ("GPU 87%"), or None."""
    entry = _usable(entry)
    if not entry or not data["busy_percent"]:
        return None
    high = [f"{label} {entry[key]:.0f}%" for key, label in (("gpu", "GPU"), ("cpu", "CPU"), ("disk", "disk"))
            if isinstance(entry.get(key), (int, float)) and entry[key] >= data["busy_percent"]]
    return ", ".join(high) or None


def _away(data: dict, user_id: int) -> bool:
    """Whether requests may be approved by themselves after the short (away) wait."""
    hours = window(data, settings=_settings_tz(user_id))["open"]
    if not (_watched(data, user_id) and data["idle_minutes"]):
        return hours
    idle = _idle_away(data, presence(user_id, data))
    if not windows(data):
        return idle            # no away hours: away is when you've left the computer
    return hours or idle


def presence_summary(user_id: int, data: dict) -> dict | None:
    """For the settings page: what the watched computer said last."""
    device = _watched(data, user_id)
    if not device:
        return None
    entry = presence(user_id, data)
    row = db.one("SELECT name FROM devices WHERE id=?", device)
    out = {"device": device, "device_name": row["name"] if row else "", "online": devices.online(device),
           "idle_used": bool(data["idle_minutes"]), "busy_used": bool(data["busy_percent"])}
    if entry:
        out |= {k: entry.get(k) for k in ("idle_seconds", "idle_source", "locked", "cpu", "gpu", "disk", "error", "at")}
        out["away"] = _idle_away(data, entry)
        out["busy"] = _busy(data, entry)
    return out


# ------------------------------------------------------------------------------------- requests
def _auto_delay(data: dict, user_id: int) -> int | None:
    """Seconds before a request made now is approved by itself, or None when it waits for the owner."""
    return (data["auto_seconds"] if _away(data, user_id) else data["outside_seconds"]) or None


def _settle(req: dict, data: dict, user_id: int) -> dict:
    """Approve a pending request whose owner didn't answer in time.

    A request made outside away hours gets the quick away-hours wait once they begin (or once the owner
    has left the computer). While the watched computer is busy, or hasn't answered lately, the
    approval waits.
    """
    if req["status"] != "pending":
        _held.pop(req["id"], None)
        return req
    now = time.time()
    away = _away(data, user_id)
    decide_by = req.get("decide_by")
    if away and data["auto_seconds"] and req["id"] not in _held and (not decide_by or decide_by > now + data["auto_seconds"]):
        decide_by = now + data["auto_seconds"]
        db.run("UPDATE share_requests SET decide_by=? WHERE id=?", decide_by, req["id"])
    if decide_by and decide_by <= now:
        if away or data["outside_seconds"]:
            hold = None
            if _watched(data, user_id) and data["busy_percent"]:
                entry = presence(user_id, data)
                if entry and not entry.get("error") and now - entry["at"] > PRESENCE_FRESH:
                    hold, retry = "Checking the computer", 5          # an old reading: wait for a new one
                elif entry is None:
                    hold, retry = "Checking the computer", 5
                elif busy := _busy(data, entry):
                    hold, retry = f"Your computer is busy ({busy})", BUSY_RETRY
            if hold:
                _held[req["id"]] = hold
                decide_by = now + retry
                db.run("UPDATE share_requests SET decide_by=? WHERE id=?", decide_by, req["id"])
            else:
                _held.pop(req["id"], None)
                _decide(req, True, "auto")
        else:
            decide_by = None   # its away hours ended before the wait did: it waits for the owner now
            db.run("UPDATE share_requests SET decide_by=NULL WHERE id=?", req["id"])
    return db.one("SELECT * FROM share_requests WHERE id=?", req["id"])


def _decide(req: dict, approve: bool, by: str):
    owner = req["user_id"]
    if approve:     # no end time: it lasts until the owner ends it (end_lease)
        db.run("UPDATE share_requests SET status='approved', decided=?, decided_by=?, expires=NULL WHERE id=? AND status='pending'",
               time.time(), by, req["id"])
    else:
        db.run("UPDATE share_requests SET status='denied', decided=?, decided_by=? WHERE id=? AND status='pending'",
               time.time(), by, req["id"])
    event = _waiters.pop(req["id"], None)
    if event:
        event.set()


def _audit_decision(req: dict, approve: bool):
    buddy = db.one("SELECT name FROM share_buddies WHERE id=?", req["buddy_id"])
    audit.log(req["user_id"], "GPU approved" if approve else "GPU denied", buddy["name"] if buddy else "")


def decide(user_id: int, request_id: int, approve: bool) -> dict:
    req = db.one("SELECT * FROM share_requests WHERE id=? AND user_id=?", request_id, user_id)
    if not req:
        raise ShareError(404, "Request not found")
    if req["status"] != "pending":
        raise ShareError(409, f"This request was already {req['status']}")
    _decide(req, approve, "owner")
    _audit_decision(req, approve)
    return db.one("SELECT * FROM share_requests WHERE id=?", request_id)


def decide_with_token(request_id: int, token: str, approve: bool) -> dict:
    """For the Approve/Deny buttons on a push notification, which can't log in."""
    req = db.one("SELECT * FROM share_requests WHERE id=?", request_id)
    if not req or not req.get("token_hash") or not hmac.compare_digest(req["token_hash"], _hash(token or "")):
        raise ShareError(404, "Request not found")
    if req["status"] != "pending":
        raise ShareError(409, f"This request was already {req['status']}")
    if time.time() - req["created"] > ANSWER_TOKEN_TTL:
        raise ShareError(410, "This approval link has expired. Open encore to answer the request.")
    _decide(req, approve, "owner")
    _audit_decision(req, approve)
    return db.one("SELECT * FROM share_requests WHERE id=?", request_id)


def end_lease(user_id: int, request_id: int):
    db.run("UPDATE share_requests SET expires=? WHERE id=? AND user_id=? AND status='approved'", time.time(), request_id, user_id)


def _current(buddy: dict) -> tuple[dict | None, dict | None]:
    """(active lease, pending request) for a buddy."""
    data = load(buddy["user_id"])
    pending = db.one("SELECT * FROM share_requests WHERE buddy_id=? AND status='pending' ORDER BY id DESC LIMIT 1", buddy["id"])
    if pending:
        pending = _settle(pending, data, buddy["user_id"])
        if pending["status"] != "pending":
            pending = None
    # expires is NULL for an approval that lasts until the owner ends it; older approvals had an end time.
    lease = db.one("SELECT * FROM share_requests WHERE buddy_id=? AND status='approved' AND (expires IS NULL OR expires>?) "
                   "ORDER BY expires IS NULL DESC, expires DESC LIMIT 1", buddy["id"], time.time())
    return lease, pending


def _check_enabled(buddy: dict, data: dict):
    if not data["enabled"]:
        raise ShareError(503, f"{display_name(buddy['user_id'], data)} has paused sharing their GPU.")


def _check_quota(buddy: dict, data: dict):
    """Stop lending once a buddy has used up their lifetime token limit (0 = no limit)."""
    quota = data.get("quota_tokens") or 0
    if quota and buddy["prompt_tokens"] + buddy["completion_tokens"] >= quota:
        raise ShareError(429, f"{display_name(buddy['user_id'], data)} has reached their token limit for {buddy['name']}.")


def _zone_label(user_id):
    return clock.now(_settings_tz(user_id)).strftime("%Z")


async def request_access_checked(buddy: dict, hours: float = DEFAULT_HOURS) -> dict:
    """request_access, after a fresh look at the owner's computer so the first answer is right."""
    await fresh_presence(buddy["user_id"])
    return request_access(buddy, hours)


def request_access(buddy: dict, hours: float = DEFAULT_HOURS) -> dict:
    data = load(buddy["user_id"])
    _check_enabled(buddy, data)
    lease, pending = _current(buddy)
    if lease or pending:
        return lease or pending
    hours = max(0.25, min(MAX_HOURS, float(hours or DEFAULT_HOURS)))
    token = secrets.token_urlsafe(24)
    delay = _auto_delay(data, buddy["user_id"])
    decide_by = time.time() + delay if delay else None
    rid = db.run("INSERT INTO share_requests(buddy_id,user_id,status,hours,created,decide_by,token_hash) VALUES(?,?,?,?,?,?,?)",
                 buddy["id"], buddy["user_id"], "pending", hours, time.time(), decide_by, _hash(token))
    req = db.one("SELECT * FROM share_requests WHERE id=?", rid)
    try:
        asyncio.get_running_loop().create_task(_notify_owner(req, buddy, token))
    except RuntimeError:
        pass
    return req


async def _notify_owner(req: dict, buddy: dict, token: str):
    owner = req["user_id"]
    try:
        row = db.one("SELECT data FROM notification_channels WHERE user_id=?", owner)
        config = row["data"] if row else {}
        if not config.get("enabled"):
            return
        body = f"{buddy['name']} wants to use your GPU. Once approved, they keep access until you end it."
        data = load(owner)
        if req.get("decide_by"):
            body += f" It's approved by itself at {_hhmm(req['decide_by'], owner)} unless you deny it."
        elif _watched(data, owner) and data["idle_minutes"]:
            body += f" It waits for your answer, or until you've been away from your computer for {data['idle_minutes']} min."
        else:
            body += " It's outside your away hours, so it waits for your answer."
        actions = []
        base = (config.get("base_url") or "").rstrip("/")
        if base:
            url = f"{base}/api/share/requests/{req['id']}/answer?token={token}"
            actions = [{"action": "http", "label": "Approve", "url": url + "&approve=true", "method": "POST", "clear": True},
                       {"action": "http", "label": "Deny", "url": url + "&approve=false", "method": "POST", "clear": True}]
        await notifications.send_devices(config, "GPU request", body, click_path="/#share", actions=actions)
    except Exception:
        logging.exception("Could not send GPU request notification")


def _public_request(req: dict | None) -> dict | None:
    if not req:
        return None
    return {k: req.get(k) for k in ("id", "status", "hours", "created", "decide_by", "expires", "decided_by")}


def status_for(buddy: dict) -> dict:
    """What a buddy sees about the GPU they're borrowing."""
    owner = buddy["user_id"]
    data = load(owner)
    lease, pending = _current(buddy)
    win = window(data, settings=_settings_tz(owner))
    return {"name": display_name(owner, data), "enabled": data["enabled"], "open": data["enabled"] and _away(data, owner),
            "hours": describe_hours(data), "timezone": _zone_label(owner), "closes": win["closes"], "opens": win["opens"],
            "auto_seconds": _auto_delay(data, owner), "lease": _public_request(lease), "pending": _public_request(pending)}


# ---------------------------------------------------------------------------------------- invites
def make_invite(user_id: int, address: str | None) -> dict:
    data = load(user_id)
    if not address:
        raise ShareError(409, "Set up the sharing network first, or enter the address buddies reach you at.")
    code = secrets.token_urlsafe(24)
    expires = time.time() + INVITE_TTL
    db.run("INSERT INTO share_invites(code_hash,user_id,created,expires) VALUES(?,?,?,?)", _hash(code), user_id, time.time(), expires)
    payload = {"url": address, "code": code, "name": display_name(user_id, data)}
    token = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    return {"invite": INVITE_PREFIX + token, "expires": expires}


def read_invite(invite: str) -> dict:
    raw = (invite or "").strip().removeprefix(INVITE_PREFIX)
    try:
        data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        url = providers.normalize_url(str(data["url"])).removesuffix("/v1")
        code = str(data["code"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ShareError(400, "That isn't an encore buddy invite.") from exc
    return {"url": url, "code": code, "name": str(data.get("name") or "")[:40]}


def redeem(code: str, name: str, peer: str) -> tuple[dict, str]:
    """At the inviter's gateway: trade a one-time code for a key. Returns (buddy row, key)."""
    if not PEER.fullmatch(peer or ""):
        raise ShareError(400, "Bad buddy id")
    row = db.one("SELECT * FROM share_invites WHERE code_hash=?", _hash(code or ""))
    if not row or row["expires"] < time.time():
        raise ShareError(403, "This invite is used up or expired. Ask for a new one.")
    db.run("DELETE FROM share_invites WHERE code_hash=?", row["code_hash"])
    owner = row["user_id"]
    if peer == load(owner)["peer"]:
        raise ShareError(400, "You can't be your own buddy")
    name = " ".join(str(name or "").split())[:40] or "A buddy"
    key = "ebk_" + secrets.token_urlsafe(32)
    existing = db.one("SELECT * FROM share_buddies WHERE user_id=? AND peer=?", owner, peer)
    if existing:
        db.run("UPDATE share_buddies SET key_hash=?, name=? WHERE id=?", _hash(key), name, existing["id"])
        bid = existing["id"]
    else:
        bid = db.run("INSERT INTO share_buddies(user_id,peer,name,key_hash,created) VALUES(?,?,?,?,?)", owner, peer, name, _hash(key), time.time())
    return db.one("SELECT * FROM share_buddies WHERE id=?", bid), key


def _client(timeout=20):
    """For talking to buddies' gateways: through the sharing network's proxy when there is one."""
    return providers.client_for({"buddy_peer": "-"}, timeout=timeout)


async def pair(user_id: int, invite: str, address: str | None, *, send_back: bool = True) -> dict:
    """Redeem a buddy's invite: adds their GPU as a model connection. Sends ours back when we share."""
    info = read_invite(invite)
    data = load(user_id)
    body = {"code": info["code"], "name": display_name(user_id, data), "peer": data["peer"]}
    if send_back and data["enabled"] and address:
        body["invite"] = make_invite(user_id, address)["invite"]
    try:
        async with _client() as client:
            response = await client.post(info["url"] + "/share/v1/pair", json=body)
    except httpx.HTTPError as exc:
        raise ShareError(502, f"Couldn't reach {info['name'] or 'your buddy'} at {info['url']}: {type(exc).__name__}. "
                              "Check that both of you are on the sharing network.") from exc
    try:
        answer = response.json()
    except ValueError:
        answer = {}
    if response.status_code != 200:
        raise ShareError(response.status_code if response.status_code < 500 else 502,
                         str(answer.get("detail") or f"Pairing failed (HTTP {response.status_code})")[:300])
    peer, key = str(answer.get("peer") or ""), str(answer.get("key") or "")
    if not PEER.fullmatch(peer) or not key:
        raise ShareError(502, "Your buddy's encore sent a reply it doesn't understand.")
    name = " ".join(str(answer.get("name") or info["name"] or "Buddy").split())[:40]
    return _save_connection(user_id, peer, name, info["url"], key)


def _save_connection(user_id: int, peer: str, name: str, url: str, key: str) -> dict:
    fields = dict(name=f"{name}'s GPU"[:80], kind="llama", base_url=url + "/v1", key_cipher=provider_keys.encrypt(key),
                  reasoning_mode="auto", buddy_peer=peer)
    existing = db.one("SELECT * FROM model_connections WHERE user_id=? AND buddy_peer=?", user_id, peer)
    if existing:
        db.update("model_connections", existing["id"], **fields)
        cid = existing["id"]
    else:
        cid = db.run("INSERT INTO model_connections(user_id,name,kind,base_url,model,key_cipher,reasoning_mode,max_tokens,buddy_peer) "
                     "VALUES(?,?,?,?,'',?,?,?,?)", user_id, fields["name"], "llama", fields["base_url"], fields["key_cipher"],
                     "auto", 8192, peer)
    return db.one("SELECT * FROM model_connections WHERE id=?", cid)


async def _pair_back(user_id: int, invite: str, address: str | None):
    try:
        await pair(user_id, invite, address, send_back=False)
    except Exception as exc:  # noqa: BLE001
        logging.info("Pairing back with a new buddy failed: %s", exc)


def _buddy_connection(user_id: int, peer: str) -> dict | None:
    row = db.one("SELECT * FROM model_connections WHERE user_id=? AND buddy_peer=?", user_id, peer)
    return row | {"api_key": provider_keys.decrypt(row["key_cipher"])} if row else None


async def remote(user_id: int, peer: str, method: str, path: str, body: dict | None = None) -> dict:
    """Ask a buddy's gateway something on our user's behalf (their status, a request for access)."""
    connection = _buddy_connection(user_id, peer)
    if not connection:
        raise ShareError(404, "You don't have access to this buddy's GPU")
    root = connection["base_url"].removesuffix("/v1")
    try:
        async with _client() as client:
            response = await client.request(method, root + path, json=body, headers=providers.headers(connection))
    except httpx.HTTPError as exc:
        raise ShareError(502, f"Couldn't reach {connection['name']}: {type(exc).__name__}") from exc
    try:
        answer = response.json()
    except ValueError:
        answer = {}
    if response.status_code != 200:
        raise ShareError(response.status_code if response.status_code < 500 else 502,
                         str(answer.get("detail") or f"HTTP {response.status_code}")[:300])
    return answer


async def remove(user_id: int, peer: str):
    """Unpair both ways: their key for our GPU stops working, and our connection to theirs goes (they're told)."""
    if _buddy_connection(user_id, peer):
        try:
            await remote(user_id, peer, "DELETE", "/share/v1/pair")
        except ShareError:
            pass
    db.run("DELETE FROM share_buddies WHERE user_id=? AND peer=?", user_id, peer)
    db.run("DELETE FROM model_connections WHERE user_id=? AND buddy_peer=?", user_id, peer)


# --------------------------------------------------------------------------------------- network
SOCKET = os.environ.get("ENCORE_TAILSCALE_SOCKET", "/var/run/tailscale/tailscaled.sock")


async def network() -> dict:
    """The Tailscale sidecar's state, from its local API (a socket shared with this container)."""
    if not os.path.exists(SOCKET):
        return {"state": "none"}
    try:
        transport = httpx.AsyncHTTPTransport(uds=SOCKET)
        async with httpx.AsyncClient(transport=transport, timeout=3) as client:
            response = await client.get("http://local-tailscaled.sock/localapi/v0/status", headers={"Sec-Tailscale": "localapi"})
        data = response.json()
    except (httpx.HTTPError, ValueError, OSError):
        return {"state": "unreachable"}
    me = data.get("Self") or {}
    return {"state": data.get("BackendState") or "unknown", "dns": (me.get("DNSName") or "").rstrip("."),
            "ip": (me.get("TailscaleIPs") or [None])[0], "auth_url": data.get("AuthURL") or None}


async def address(user_id: int, net: dict | None = None) -> str | None:
    data = load(user_id)
    if data.get("url"):
        return data["url"]
    net = net or await network()
    if net.get("state") == "Running" and (net.get("dns") or net.get("ip")):
        return "http://" + (net.get("dns") or net["ip"])
    return None


def gateway_running() -> bool:
    return bool(os.environ.get("ENCORE_SHARE_PORT"))


async def overview(user_id: int) -> dict:
    data = load(user_id)
    net = await network()
    buddies: dict[str, dict] = {}
    for row in db.all("SELECT * FROM share_buddies WHERE user_id=? ORDER BY name COLLATE NOCASE", user_id):
        lease, pending = _current(row)
        buddies.setdefault(row["peer"], {"peer": row["peer"], "name": row["name"]})["theirs_on_mine"] = {
            "id": row["id"], "created": row["created"], "last_used": row["last_used"],
            "tokens": row["prompt_tokens"] + row["completion_tokens"],
            "lease": _public_request(lease), "pending": _public_request(pending)}
    for row in db.all("SELECT * FROM model_connections WHERE user_id=? AND buddy_peer<>''", user_id):
        entry = buddies.setdefault(row["buddy_peer"], {"peer": row["buddy_peer"], "name": row["name"].removesuffix("'s GPU")})
        entry["mine_on_theirs"] = {"connection_id": row["id"], "name": row["name"]}
    return {"settings": {k: data[k] for k in DEFAULTS} | {"away": windows(data) or None, "name_shown": display_name(user_id, data)},
            "presence": presence_summary(user_id, data),
            "devices": [{"id": d["id"], "name": d["name"], "online": d["online"], "version": (d["info"] or {}).get("version")}
                        for d in devices.list_for(user_id)],
            "hours": describe_hours(data), "window": window(data, settings=_settings_tz(user_id)),
            "network": net, "address": await address(user_id, net), "gateway": gateway_running(),
            "proxy": bool(providers.share_proxy()),
            "connections": [{"id": r["id"], "name": r["name"], "base_url": r["base_url"]} for r in shareable(user_id)],
            "buddies": sorted(buddies.values(), key=lambda b: b["name"].lower()),
            "pending": pending_requests(user_id)}


def pending_requests(user_id: int) -> list[dict]:
    out = []
    data = load(user_id)
    for req in db.all("SELECT r.*, b.name AS buddy FROM share_requests r JOIN share_buddies b ON b.id=r.buddy_id "
                      "WHERE r.user_id=? AND r.status='pending' ORDER BY r.created", user_id):
        req = _settle(req, data, user_id) | {"buddy": req["buddy"]}
        if req["status"] == "pending":
            out.append(_public_request(req) | {"buddy": req["buddy"], "held": _held.get(req["id"])})
    return out


def pending_count(user_id: int) -> int:
    row = db.one("SELECT COUNT(*) AS n FROM share_requests WHERE user_id=? AND status='pending'", user_id)
    return row["n"] if row else 0


# --------------------------------------------------------------------------------------- gateway
gateway = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@gateway.exception_handler(ShareError)
async def _share_error(request, exc: ShareError):
    return JSONResponse({"detail": exc.message, "error": {"message": exc.message, "type": "share_error"}}, status_code=exc.status)


def _client_address(request: Request) -> str:
    return request.client.host if request.client else "?"


def _authenticate(request: Request) -> dict:
    who = _client_address(request)
    now = time.time()
    recent = [t for t in _failed.get(who, []) if now - t < 600]
    if len(recent) >= FAILED_AUTH_LIMIT:
        raise ShareError(429, "Too many failed attempts. Try again later.")
    header = request.headers.get("authorization") or ""
    key = header[7:].strip() if header.lower().startswith("bearer ") else ""
    buddy = db.one("SELECT * FROM share_buddies WHERE key_hash=?", _hash(key)) if key else None
    if not buddy:
        _failed[who] = recent + [now]
        raise ShareError(401, "Unknown buddy key")
    return buddy


async def _body(request: Request) -> dict:
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            raise ShareError(413, "Request too large")
    try:
        data = json.loads(raw or b"{}")
    except ValueError as exc:
        raise ShareError(400, "Send JSON") from exc
    if not isinstance(data, dict):
        raise ShareError(400, "Send a JSON object")
    return data


async def shared_models(user_id: int) -> dict[str, int]:
    """Model id -> connection id, for every model on the connections this user shares."""
    cached = _models_cache.get(user_id)
    if cached and time.monotonic() - cached[0] < MODELS_TTL:
        return cached[1]
    data = load(user_id)
    rows = [r for r in shareable(user_id) if r["id"] in data["connections"]]
    found: dict[str, int] = {}
    async with httpx.AsyncClient(timeout=8) as client:
        for row in rows:
            connection = row | {"api_key": provider_keys.decrypt(row["key_cipher"])}
            try:
                response = await client.get(row["base_url"] + "/models", headers=providers.headers(connection))
                items = response.json().get("data") if response.status_code == 200 else None
            except (httpx.HTTPError, ValueError, AttributeError):
                items = None
            for item in items or []:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    found.setdefault(item["id"], row["id"])
    _models_cache[user_id] = (time.monotonic(), found)
    return found


def _clean(body: dict) -> dict:
    """Only what a chat request needs; the owner's connection settings decide the rest (e.g. max tokens)."""
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages or len(messages) > 5000:
        raise ShareError(400, "messages must be a non-empty list")
    clean = []
    for m in messages:
        if not isinstance(m, dict) or m.get("role") not in ROLES:
            raise ShareError(400, "Each message needs a role: system, user, assistant or tool")
        clean.append({k: v for k, v in m.items() if k in MESSAGE_KEYS})
    out = {"messages": clean}
    tools = body.get("tools")
    if tools:
        if not isinstance(tools, list) or len(tools) > 512 or not all(isinstance(t, dict) for t in tools):
            raise ShareError(400, "tools must be a list of tool definitions")
        out["tools"] = tools
    try:
        out["temperature"] = max(0.0, min(2.0, float(body.get("temperature", 0.7))))
    except (TypeError, ValueError):
        out["temperature"] = 0.7
    kwargs = body.get("chat_template_kwargs") if isinstance(body.get("chat_template_kwargs"), dict) else {}
    level = kwargs.get("reasoning_effort")
    if level not in ("off", "low", "high", "xhigh"):
        effort = body.get("reasoning_effort")
        level = {"none": "off", "low": "low", "medium": "high", "high": "high"}.get(effort) if isinstance(effort, str) else None
        level = level or ("high" if kwargs.get("enable_thinking") else "off")
    out["chat_template_kwargs"] = agent.thinking_options(False, level)
    return out


def _event(data: dict) -> bytes:
    return b"data: " + json.dumps(data, separators=(",", ":")).encode() + b"\n\n"


@gateway.post("/share/v1/pair")
async def gw_pair(request: Request):
    body = await _body(request)
    who = _client_address(request)
    try:
        buddy, key = redeem(str(body.get("code") or ""), str(body.get("name") or ""), str(body.get("peer") or ""))
    except ShareError:
        _failed[who] = [t for t in _failed.get(who, []) if time.time() - t < 600] + [time.time()]
        if len(_failed[who]) > FAILED_AUTH_LIMIT:
            raise ShareError(429, "Too many failed attempts. Try again later.") from None
        raise
    owner = buddy["user_id"]
    if isinstance(body.get("invite"), str):
        asyncio.get_running_loop().create_task(_pair_back(owner, body["invite"], await address(owner)))
    return {"key": key, "name": display_name(owner), "peer": load(owner)["peer"]}


@gateway.delete("/share/v1/pair")
async def gw_unpair(request: Request):
    buddy = _authenticate(request)
    db.run("DELETE FROM share_buddies WHERE id=?", buddy["id"])
    db.run("DELETE FROM model_connections WHERE user_id=? AND buddy_peer=?", buddy["user_id"], buddy["peer"])
    return {"ok": True}


@gateway.get("/share/v1/status")
async def gw_status(request: Request):
    return status_for(_authenticate(request))


@gateway.post("/share/v1/requests")
async def gw_request(request: Request):
    buddy = _authenticate(request)
    _check_quota(buddy, load(buddy["user_id"]))
    body = await _body(request)
    try:
        hours = float(body.get("hours") or DEFAULT_HOURS)
    except (TypeError, ValueError):
        hours = DEFAULT_HOURS
    await request_access_checked(buddy, hours)
    return status_for(buddy)


@gateway.get("/v1/models")
async def gw_models(request: Request):
    buddy = _authenticate(request)
    if not load(buddy["user_id"])["enabled"]:
        return {"object": "list", "data": []}
    models = await shared_models(buddy["user_id"])
    owner = display_name(buddy["user_id"])
    return {"object": "list", "data": [{"id": m, "object": "model", "owned_by": owner} for m in sorted(models)]}


@gateway.get("/props")
async def gw_props(request: Request, model: str | None = None):
    """The context size, which the borrower's encore trims its conversations to."""
    buddy = _authenticate(request)
    models = await shared_models(buddy["user_id"])
    name = model or next(iter(sorted(models)), None)
    if name not in models:
        raise ShareError(404, "No such model")
    connection = providers.get(models[name], buddy["user_id"], name)
    async with httpx.AsyncClient(timeout=8) as client:
        n_ctx = await providers.loaded_context(client, connection)
    return {"default_generation_settings": {"n_ctx": n_ctx}, "role": "share"}


@gateway.post("/v1/chat/completions")
async def gw_chat(request: Request):
    buddy = _authenticate(request)
    body = await _body(request)
    owner = buddy["user_id"]
    data = load(owner)
    _check_enabled(buddy, data)
    _check_quota(buddy, data)
    if body.get("stream") is not True:
        raise ShareError(400, "Only streaming requests are supported")
    model = body.get("model")
    models = await shared_models(owner)
    if not isinstance(model, str) or model not in models:
        raise ShareError(404, f"{display_name(owner, data)} doesn't share a model called {str(model)[:80]!r}")
    internal = _clean(body)
    if _streams.get(buddy["id"], 0) >= STREAMS_PER_BUDDY:
        raise ShareError(429, f"At most {STREAMS_PER_BUDDY} requests at once on a buddy's GPU")
    _streams[buddy["id"]] = _streams.get(buddy["id"], 0) + 1   # reserve the slot before any await, so two requests can't both slip in
    try:
        connection = providers.get(models[model], owner, model)
        lease, pending = _current(buddy)
        if not lease and not pending:
            pending = await request_access_checked(buddy)
    except BaseException:
        _streams[buddy["id"]] = max(0, _streams.get(buddy["id"], 1) - 1)
        raise

    async def stream():
        usage_seen = {}
        try:
            if not lease:
                # Wait for the owner's answer (or the auto-approval), keeping the connection alive meanwhile.
                # Wait for an auto-approval that's due soon; otherwise up to WAIT_WITHOUT_AUTO for the owner.
                deadline = min((pending.get("decide_by") or float("inf")) + 2, time.time() + WAIT_WITHOUT_AUTO)
                while True:
                    now_lease, now_pending = _current(buddy)
                    if now_lease:
                        break
                    if not now_pending or time.time() > deadline:
                        final = db.one("SELECT status FROM share_requests WHERE id=?", pending["id"])
                        state = final["status"] if final else "expired"
                        due = now_pending and now_pending.get("decide_by")
                        message = (f"{display_name(owner, data)} denied the request to use their GPU." if state == "denied" else
                                   f"{display_name(owner, data)} hasn't approved the request to use their GPU yet."
                                   + (f" It's approved by itself at {_hhmm(due, owner)} ({_zone_label(owner)})." if due else " Try again later."))
                        yield _event({"error": {"message": message, "type": "share_error"}})
                        return
                    event = _waiters.setdefault(now_pending["id"], asyncio.Event())
                    yield b": waiting for approval\n\n"
                    due = now_pending.get("decide_by")
                    try:
                        # Wake right when an auto-approval is due, so a 30-second wait takes 30 seconds.
                        await asyncio.wait_for(event.wait(), min(WAIT_PING, max(0.2, due - time.time() + 0.05)) if due else WAIT_PING)
                    except asyncio.TimeoutError:
                        pass
            async with httpx.AsyncClient(timeout=httpx.Timeout(900, connect=10)) as client:
                async for event in providers.completions(client, connection, internal, affinity=f"buddy:{buddy['id']}"):
                    if event.get("usage"):
                        usage_seen = event["usage"]
                        event["usage"] = {k: v for k, v in event["usage"].items() if not k.startswith("_")}   # our own timing
                    yield _event({k: v for k, v in event.items() if not k.startswith("_")})
            yield b"data: [DONE]\n\n"
        except (RuntimeError, httpx.HTTPError) as exc:
            yield _event({"error": {"message": str(exc)[:300] or type(exc).__name__, "type": "upstream_error"}})
        finally:
            _streams[buddy["id"]] = max(0, _streams.get(buddy["id"], 1) - 1)
            db.run("UPDATE share_buddies SET last_used=?, prompt_tokens=prompt_tokens+?, completion_tokens=completion_tokens+? WHERE id=?",
                   time.time(), int(usage_seen.get("prompt_tokens") or 0), int(usage_seen.get("completion_tokens") or 0), buddy["id"])

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})
