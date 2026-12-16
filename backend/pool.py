"""Live state of model endpoints, shared by every user, and routing across pools of them.

A connection is one model server (one GPU, or one machine). Connections with the same `pool` name
(and the same owner, or all shared) serve the same models, so a request for one of them can go to
whichever member is least busy. That is how coding agents, their helpers and several users at once
spread over many GPUs.

The state here is per server process, not per user: when one person's request keeps an endpoint
busy, everyone sees it as busy. It is kept per server address, not per connection, so two people's
own connections to the same machine count against each other too. Nothing in it says who is using
an endpoint, only how much.
"""
import asyncio
import re
import time
from contextlib import asynccontextmanager

import httpx

from . import db, provider_keys

PROBE_EVERY = 10          # seconds an endpoint's probed status stays fresh
PROBE_TIMEOUT = 2.5
DOWN_FOR = 30             # seconds a member that refused a connection is skipped
AFFINITY_TTL = 1800       # an idle conversation lets go of its endpoint after this


class Endpoint:
    def __init__(self):
        self.active = 0           # requests encore is streaming from it right now
        self.slots_busy = None    # busy slots reported by llama.cpp (includes other clients)
        self.slots_total = None   # parallel slots reported by llama.cpp
        self.up = None            # None until probed
        self.error = None
        self.checked = 0.0
        self.down_until = 0.0
        self.models = None        # set of model ids the server lists, when known
        self.probe: asyncio.Task | None = None


_state: dict[str, Endpoint] = {}
_affinity: dict[str, tuple[int, float]] = {}


def _key(row: dict) -> str | None:
    """Connections to the same server share one state, whoever saved them."""
    url = row.get("base_url")
    return url.rstrip("/").lower() if url else None


def state(row: dict) -> Endpoint:
    key = _key(row)
    return _state.setdefault(key, Endpoint()) if key else Endpoint()


def forget(row: dict):
    """A connection changed: probe its server again. Requests in flight keep counting."""
    ep = _state.get(_key(row))
    if ep:
        ep.checked = 0.0
        ep.models = None
        ep.down_until = 0.0


def capacity(row: dict) -> int:
    ep = _state.get(_key(row))
    return max(1, (ep and ep.slots_total) or int(row.get("slots") or 1))


def in_use(row: dict) -> int:
    ep = _state.get(_key(row))
    if not ep:
        return 0
    # Probed slot use can be up to PROBE_EVERY old, so never show less than what encore itself is running.
    return max(ep.active, ep.slots_busy or 0)


def members(connection: dict) -> list[dict]:
    """Every connection that can serve requests for this one: its pool, or just itself."""
    if not connection.get("pool") or connection.get("id") is None:
        return [connection]
    if connection.get("shared"):
        rows = db.all("SELECT * FROM model_connections WHERE pool=? AND shared=1 ORDER BY id", connection["pool"])
    else:
        rows = db.all("SELECT * FROM model_connections WHERE pool=? AND shared=0 AND user_id=? ORDER BY id",
                      connection["pool"], connection["user_id"])
    return rows or [connection]


def model_key(name: str) -> str:
    """What two servers' names for the same model have in common.

    LM Studio says "qwen/qwen3.5-9b" where Ollama says "qwen3.5:9b": drop the publisher, Ollama's
    ":latest" tag and the difference between ":", "_" and "-". Quantization stays part of the name,
    so "gemma-4-12b" and "gemma-4-12b-qat" remain different models.
    """
    name = name.strip().lower().rsplit("/", 1)[-1].removesuffix(":latest")
    return re.sub(r"[\s:_]+", "-", name)


def match_model(models: set | None, model: str | None) -> str | None:
    """This server's name for the model, or None when it doesn't have it. Unknown lists pass the name as is."""
    if models is None or not model or model in models:
        return model
    key = model_key(model)
    return next((m for m in sorted(models) if model_key(m) == key), None)


def _usable(row: dict, model: str | None, now: float) -> bool:
    ep = _state.get(_key(row))
    if not ep:
        return True
    if ep.down_until > now or ep.up is False:
        return False
    return match_model(ep.models, model) is not None


def _load(row: dict) -> float:
    return in_use(row) / capacity(row)


def pick(connection: dict, affinity: str | None = None, exclude: set = frozenset()) -> dict:
    """The member to send a request to: the conversation's last one while it has room, else the least busy."""
    group = [r for r in members(connection) if r.get("id") not in exclude]
    if not group:
        return connection
    if len(group) == 1:
        return group[0]
    now = time.time()
    usable = [r for r in group if _usable(r, connection.get("model"), now)] or group
    if affinity and affinity in _affinity:
        cid, _ = _affinity[affinity]
        sticky = next((r for r in usable if r["id"] == cid), None)
        # Staying keeps the server's prompt cache warm; moving is only worth it when it's full and another isn't.
        if sticky and (in_use(sticky) < capacity(sticky) or all(in_use(r) >= capacity(r) for r in usable)):
            return sticky
    # Ties go to the connection that was picked, then by id, so routing is predictable.
    return min(usable, key=lambda r: (_load(r), r["id"] != connection.get("id"), r["id"]))


def _remember(affinity: str | None, cid: int):
    if not affinity:
        return
    now = time.time()
    _affinity[affinity] = (cid, now)
    if len(_affinity) > 2000:
        for key, (_, seen) in list(_affinity.items()):
            if now - seen > AFFINITY_TTL:
                del _affinity[key]


def resolve(member: dict, connection: dict) -> dict:
    """A pool member ready to call: its own URL, key and limits, and its own name for the model asked for."""
    ep = _state.get(_key(member))
    model = (match_model(ep.models, connection.get("model")) if ep else None) or connection.get("model")
    if member.get("id") == connection.get("id"):
        return connection if model == connection.get("model") else connection | {"model": model}
    return member | {"api_key": provider_keys.decrypt(member["key_cipher"]), "model": model}


@asynccontextmanager
async def use(member: dict):
    ep = state(member)
    ep.active += 1
    try:
        yield
    finally:
        ep.active -= 1


def mark_down(member: dict, exc: Exception):
    ep = state(member)
    ep.down_until = time.time() + DOWN_FOR
    ep.up = False
    ep.error = type(exc).__name__
    ep.checked = time.time()


def mark_up(member: dict):
    ep = state(member)
    ep.down_until = 0.0
    ep.up = True
    ep.error = None


# ------------------------------------------------------------------ probing
async def _probe(row: dict):
    from . import providers   # providers imports this module
    ep = state(row)
    connection = row | {"api_key": provider_keys.decrypt(row["key_cipher"])}
    root = row["base_url"].removesuffix("/v1")
    try:
        async with providers.client_for(row, timeout=PROBE_TIMEOUT) as client:
            response = await client.get(row["base_url"] + "/models", headers=providers.headers(connection))
            if response.status_code in (401, 403):
                ep.up, ep.error = False, "The server refused the API key"
            elif response.status_code >= 500:
                ep.up, ep.error = False, f"HTTP {response.status_code}"
            else:
                ep.up, ep.error = True, None
                try:
                    data = response.json().get("data")
                    ep.models = {m["id"] for m in data if isinstance(m.get("id"), str)} if isinstance(data, list) else None
                except (ValueError, AttributeError, TypeError):
                    ep.models = None
            if ep.up and row["kind"] != "anthropic":
                # llama.cpp reports its parallel slots and which are busy, including requests from other clients.
                try:
                    slots = await client.get(root + "/slots", headers=providers.headers(connection))
                    data = slots.json() if slots.status_code == 200 else None
                except (httpx.HTTPError, ValueError):
                    data = None
                if isinstance(data, list) and data:
                    ep.slots_total = len(data)
                    ep.slots_busy = sum(bool(s.get("is_processing")) for s in data if isinstance(s, dict))
                else:
                    ep.slots_total = ep.slots_busy = None
    except httpx.HTTPError as exc:
        ep.up, ep.error = False, "Unreachable" if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)) else type(exc).__name__
        ep.slots_busy = None
    if ep.up:
        ep.down_until = 0.0
    ep.checked = time.time()


async def refresh(rows: list[dict], wait: float = PROBE_TIMEOUT + 0.5):
    """Re-probe the endpoints whose status is stale. One probe per endpoint at a time, however many people ask."""
    now = time.time()
    tasks = []
    for row in rows:
        ep = state(row)
        if ep.probe and not ep.probe.done():
            tasks.append(ep.probe)
        elif now - ep.checked >= PROBE_EVERY:
            ep.probe = asyncio.create_task(_probe(row))
            tasks.append(ep.probe)
    if tasks:
        await asyncio.wait(tasks, timeout=wait)


def describe(rows: list[dict]) -> dict:
    """Status of one connection, combined over its pool."""
    now = time.time()
    states = [_state.get(_key(r)) for r in rows]
    up = [r for r, ep in zip(rows, states) if ep and ep.up and ep.down_until <= now]
    known = [ep for ep in states if ep and ep.up is not None]
    used = sum(in_use(r) for r in rows)
    cap = sum(capacity(r) for r in up) if up else sum(capacity(r) for r in rows)
    if not known:
        status = "unknown"
    elif not up:
        status = "offline"
    elif all(in_use(r) >= capacity(r) for r in up):
        status = "busy"
    else:
        status = "ready"
    out = {"status": status, "in_use": used, "capacity": cap, "members": len(rows), "members_up": len(up)}
    if status == "offline":
        out["error"] = next((ep.error for ep in states if ep and ep.error), None)
    return out
