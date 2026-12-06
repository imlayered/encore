"""Devices running the encore coding agent: pairing, token auth, and the command bus that reaches them.

Agents hold an HTTP long-poll open (POST /api/agent/poll); commands queued for a device are handed
to that poll, and the agent posts results (and streamed command output) back. No inbound ports are
needed on the device, and it works through proxies and NAT.
"""
import asyncio
import hashlib
import re
import secrets
import time
from contextlib import closing

from fastapi import HTTPException, Request

from . import db

POLL_WAIT = 25            # seconds a poll is held open
ONLINE_GRACE = 40         # a device counts as online this long after its last poll ended
REDELIVER_AFTER = 20      # resend a command the agent never acknowledged
PAIR_TTL = 15 * 60
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
TOKEN_PREFIX = "enc_"


class DeviceOffline(RuntimeError):
    pass


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def normalize_code(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(code or "").upper())


# ------------------------------------------------------------------ pairing
def create_pairing(user_id: int) -> dict:
    now = time.time()
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    db.run("DELETE FROM device_pairings WHERE expires<?", now)
    db.run("INSERT INTO device_pairings(code_hash,user_id,created,expires) VALUES(?,?,?,?)",
           _hash(code), user_id, now, now + PAIR_TTL)
    return {"code": f"{code[:4]}-{code[4:]}", "created": now, "expires": now + PAIR_TTL}


def pair(code: str, name: str, info: dict) -> dict:
    """Trade a one-time pairing code for a device token."""
    code_hash, now = _hash(normalize_code(code)), time.time()
    with closing(db.connect()) as c:
        row = c.execute("SELECT user_id FROM device_pairings WHERE code_hash=? AND expires>?", (code_hash, now)).fetchone()
        # Deleting first makes the code single-use even if two agents race with it.
        if not row or c.execute("DELETE FROM device_pairings WHERE code_hash=?", (code_hash,)).rowcount != 1:
            raise ValueError("This pairing code is invalid or has expired. Create a new one in the dashboard.")
        c.commit()
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    info = clean_info(info)
    name = (str(name or "").strip() or info.get("hostname") or "My device")[:60]
    did = db.run("INSERT INTO devices(user_id,name,token_hash,info,created,last_seen) VALUES(?,?,?,?,?,?)",
                 row["user_id"], name, _hash(token), info, now, None)
    return {"token": token, "device_id": did, "name": name}


def clean_info(info) -> dict:
    """Keep only the device facts the dashboard shows, bounded in size."""
    if not isinstance(info, dict):
        return {}
    out = {}
    for key in ("hostname", "os", "platform", "arch", "python", "version", "shell", "home"):
        if isinstance(info.get(key), str):
            out[key] = info[key][:200]
    for key in ("read_only", "allow_anywhere", "git", "ripgrep"):
        if isinstance(info.get(key), bool):
            out[key] = info[key]
    if isinstance(info.get("cpus"), int):
        out["cpus"] = info["cpus"]
    if isinstance(info.get("roots"), list):
        out["roots"] = [str(r)[:500] for r in info["roots"][:20]]
    return out


def from_request(request: Request) -> dict:
    """The device whose bearer token is on this agent request."""
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    if not token.startswith(TOKEN_PREFIX):
        raise HTTPException(401, "Missing agent token")
    device = db.one("SELECT * FROM devices WHERE token_hash=?", _hash(token))
    if not device:
        raise HTTPException(401, "This device was removed from encore. Pair it again.")
    return device


# ------------------------------------------------------------------ command bus
class Command:
    __slots__ = ("id", "payload", "future", "delivered", "on_progress")

    def __init__(self, payload, future=None, on_progress=None):
        self.id = payload["id"]
        self.payload = payload
        self.future = future
        self.delivered = None
        self.on_progress = on_progress


class Link:
    """Live connection state for one device."""

    def __init__(self):
        self.pending: dict[str, Command] = {}
        self.wake = asyncio.Event()
        self.polls = 0
        self.seen = 0.0

    def take(self, running: set) -> list:
        now, out = time.time(), []
        for cid, cmd in list(self.pending.items()):
            lost = cmd.future is not None and cmd.delivered and now - cmd.delivered > REDELIVER_AFTER and cid not in running
            if cmd.delivered is None or lost:
                cmd.delivered = now
                out.append(cmd.payload)
                if cmd.future is None:         # fire-and-forget (cancel requests)
                    del self.pending[cid]
        return out


links: dict[int, Link] = {}


def link(device_id: int) -> Link:
    if device_id not in links:
        links[device_id] = Link()
    return links[device_id]


def online(device_id: int) -> bool:
    lk = links.get(device_id)
    return bool(lk) and (lk.polls > 0 or time.time() - lk.seen < ONLINE_GRACE)


async def poll(device: dict, running: list, info: dict | None) -> list:
    lk = link(device["id"])
    lk.polls += 1
    lk.seen = time.time()
    fields = {"last_seen": lk.seen}
    if info:
        fields["info"] = clean_info(info)
    db.update("devices", device["id"], **fields)
    running = set(running or [])
    deadline = time.monotonic() + POLL_WAIT
    try:
        while True:
            lk.wake.clear()
            commands = lk.take(running)
            if commands:
                return commands
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return []
            try:
                await asyncio.wait_for(lk.wake.wait(), remaining)
            except asyncio.TimeoutError:
                return []
    finally:
        lk.polls -= 1
        lk.seen = time.time()


def deliver_result(device: dict, body: dict) -> bool:
    cmd = link(device["id"]).pending.get(str(body.get("id")))
    if not cmd or not cmd.future or cmd.future.done():
        return False
    cmd.future.set_result({"ok": bool(body.get("ok")), "output": str(body.get("output") or ""),
                           "display": body.get("display") if isinstance(body.get("display"), dict) else {}})
    return True


def deliver_progress(device: dict, body: dict):
    cmd = link(device["id"]).pending.get(str(body.get("id")))
    if cmd and cmd.on_progress and isinstance(body.get("chunk"), str):
        cmd.on_progress(body["chunk"][-20000:])


async def call(device_id: int, tool: str, args: dict, *, cwd: str | None = None, timeout: float = 60,
               on_progress=None, wait_online: float = 60) -> dict:
    """Run a tool on the device and return {"ok", "output", "display"}."""
    lk = link(device_id)
    waited = time.monotonic()
    while not online(device_id):
        if time.monotonic() - waited >= wait_online:
            raise DeviceOffline("The device is offline. Start the encore agent on it (encore_agent.py run) and try again.")
        await asyncio.sleep(1)
    payload = {"id": secrets.token_hex(8), "tool": tool, "args": args, "cwd": cwd}
    future = asyncio.get_running_loop().create_future()
    lk.pending[payload["id"]] = Command(payload, future, on_progress)
    lk.wake.set()
    deadline = time.monotonic() + timeout
    finished = False
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"The device didn't answer within {int(timeout)}s")
            try:
                result = await asyncio.wait_for(asyncio.shield(future), min(5, remaining))
                finished = True
                return result
            except asyncio.TimeoutError:
                if not online(device_id):
                    raise DeviceOffline("Lost the connection to the device while it was working")
    finally:
        lk.pending.pop(payload["id"], None)
        if not finished:
            future.cancel()
            # Stopped, timed out or disconnected: tell the agent to kill it.
            cancel = {"id": secrets.token_hex(8), "tool": "_cancel", "args": {"id": payload["id"]}}
            lk.pending[cancel["id"]] = Command(cancel)
            lk.wake.set()


# ------------------------------------------------------------------ dashboard view
def public(row: dict) -> dict:
    lk = links.get(row["id"])
    busy = sum(1 for c in lk.pending.values() if c.future is not None) if lk else 0
    return {"id": row["id"], "name": row["name"], "info": row["info"] or {}, "created": row["created"],
            "last_seen": row["last_seen"], "online": online(row["id"]), "busy": busy}


def list_for(user_id: int) -> list:
    return [public(r) for r in db.all("SELECT * FROM devices WHERE user_id=? ORDER BY name COLLATE NOCASE", user_id)]


def get_for(user_id: int, device_id: int) -> dict:
    row = db.one("SELECT * FROM devices WHERE id=? AND user_id=?", device_id, user_id)
    if not row:
        raise HTTPException(404, "Device not found")
    return row


def remove(device_id: int):
    lk = links.pop(device_id, None)
    if lk:
        for cmd in lk.pending.values():
            if cmd.future and not cmd.future.done():
                cmd.future.set_exception(DeviceOffline("This device was removed"))
        lk.wake.set()
    db.run("DELETE FROM devices WHERE id=?", device_id)
