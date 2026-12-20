"""How long the GPU works on each model request, and the power it draws meanwhile.

While a request to a model on this machine or the local network is running, the GPU's power draw is read once a
second, from this server's own GPU and from any paired computer someone measures (the encore agent's `_power`).
Each reading is shared out among the requests running at that moment. When a request ends, its usage carries
`_encore`: {"seconds", "local", "energy": {source: Wh}}, and usage.record keeps the energy of the user's source.
"""
import asyncio
import re
import shutil
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path

from . import db

SAMPLE_SECONDS = 1.0
DEVICE_TIMEOUT = 3.0
SOURCES = ("auto", "host", "device", "fixed", "off")

_active: dict[int, dict] = {}          # request number -> {"last": monotonic, "energy": {source: Wh}}
_count = 0
_sampler: asyncio.Task | None = None
_watts: dict[str, float] = {}          # source -> latest reading
_read_at: dict[str, float] = {}        # source -> when it was read
_failed: dict[str, float] = {}         # source -> don't ask again before this (old agent, offline, no GPU)
_devices_cache = {"at": 0.0, "ids": frozenset()}


# ------------------------------------------------------------------ settings
def defaults() -> dict:
    # Prices are the user's to set: electricity varies by an order of magnitude by country, and the cloud model
    # to compare with is whichever one they'd otherwise pay for. These are only a starting point.
    return {"source": "auto", "device": None, "watts": None, "price_kwh": None, "currency": "$",
            "cloud_input": 1.0, "cloud_output": 4.0}


def _number(value, low, high):
    if value in (None, ""):
        return None
    value = float(value)
    if not low <= value <= high:
        raise ValueError
    return round(value, 4)


def clean_settings(data, user_id) -> dict:
    """Validated power settings, from what the dashboard sent (raises ValueError with a message)."""
    out = defaults()
    if not isinstance(data, dict):
        return out
    source = data.get("source", "auto")
    if source not in SOURCES:
        raise ValueError("Unknown power source")
    out["source"] = source
    device = data.get("device")
    if device is not None:
        if not isinstance(device, int) or not db.one("SELECT id FROM devices WHERE id=? AND user_id=?", device, user_id):
            raise ValueError("Pick one of your paired computers")
        out["device"] = device
    try:
        out["watts"] = _number(data.get("watts"), 1, 10000)
        out["price_kwh"] = _number(data.get("price_kwh"), 0, 100)
        out["cloud_input"] = _number(data.get("cloud_input"), 0, 1000)
        out["cloud_output"] = _number(data.get("cloud_output"), 0, 1000)
    except (TypeError, ValueError):
        raise ValueError("Power and prices must be numbers in a sensible range") from None
    out["currency"] = str(data.get("currency") or "$").strip()[:4] or "$"
    if source == "device" and not out["device"]:
        raise ValueError("Pick the computer whose GPU runs your models")
    if source == "fixed" and not out["watts"]:
        raise ValueError("Enter how many watts your GPU draws while it answers")
    _devices_cache["at"] = 0
    return out


def settings_for(user_id: int) -> dict:
    row = db.one("SELECT data FROM user_settings WHERE user_id=?", user_id)
    data = (row["data"] if row else {}) or {}
    return {**defaults(), **(data.get("power") or {})}


def _watch_device(user_id: int):
    from . import share
    return share.load(user_id).get("watch_device")


def source_of(user_id: int, settings: dict | None = None) -> str | None:
    """Where this user's energy is read: "host", "device:<id>", "fixed" or None (not measured)."""
    settings = settings or settings_for(user_id)
    kind = settings["source"]
    if kind == "off":
        return None
    if kind == "fixed":
        return "fixed" if settings.get("watts") else None
    if kind == "host":
        return "host"
    if kind == "device":
        return f"device:{settings['device']}" if settings.get("device") else None
    # auto: the computer GPU sharing watches (the one that runs your models), else this server's GPU.
    try:
        device = _watch_device(user_id)
    except Exception:  # noqa: BLE001
        device = None
    if device and not _failed_now(f"device:{device}"):
        return f"device:{device}"
    return "host" if _host_readable() else None


def _measured_devices() -> frozenset:
    """Paired computers some user reads power from (asked for only while a request runs)."""
    if time.monotonic() - _devices_cache["at"] < 30:
        return _devices_cache["ids"]
    ids = set()
    for row in db.all("SELECT user_id FROM user_settings"):
        source = source_of(row["user_id"])
        if source and source.startswith("device:"):
            ids.add(int(source.split(":")[1]))
    _devices_cache.update(at=time.monotonic(), ids=frozenset(ids))
    return _devices_cache["ids"]


# ------------------------------------------------------------------ readings
_NVSMI = shutil.which("nvidia-smi")


def _hwmon_files():
    return [p for card in Path("/sys/class/drm").glob("card[0-9]*/device/hwmon/hwmon*")
            for p in (card / "power1_average", card / "power1_input") if p.exists()][:8]


def read_local_watts() -> float | None:
    """All of this machine's GPUs together, in watts (NVIDIA through nvidia-smi, AMD and Intel through hwmon)."""
    total, seen = 0.0, False
    if _NVSMI:
        try:
            out = subprocess.run([_NVSMI, "--query-gpu=power.draw", "--format=csv,noheader,nounits"],
                                 capture_output=True, text=True, timeout=3,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
            for value in re.findall(r"\d+(?:\.\d+)?", out):
                total += float(value); seen = True
        except (OSError, subprocess.SubprocessError):
            pass
    seen_cards = set()
    for path in _hwmon_files():
        card = path.parent
        if card in seen_cards:
            continue
        try:
            total += int(path.read_text().strip()) / 1e6; seen = True     # microwatts
            seen_cards.add(card)
        except (OSError, ValueError):
            pass
    return round(total, 1) if seen else None


_host = {"checked": False, "ok": False}


def _host_readable() -> bool:
    if not _host["checked"]:
        _host.update(checked=True, ok=read_local_watts() is not None)
    return _host["ok"]


def _failed_now(source: str) -> bool:
    return _failed.get(source, 0) > time.monotonic()


async def _read(source: str) -> float | None:
    if _failed_now(source):
        return None
    try:
        if source == "host":
            watts = await asyncio.to_thread(read_local_watts) if _host_readable() else None
        else:
            from . import devices
            result = await devices.call(int(source.split(":")[1]), "_power", {}, timeout=DEVICE_TIMEOUT, wait_online=0)
            watts = (result.get("display") or {}).get("watts") if result.get("ok") else None
    except Exception:  # noqa: BLE001 - offline, an agent without _power, a slow reply
        watts = None
    if watts is None:
        _failed[source] = time.monotonic() + 60
        return None
    _watts[source], _read_at[source] = float(watts), time.time()
    return float(watts)


def latest(source: str | None) -> dict | None:
    """The newest reading of a source, for the dashboard."""
    if not source or source not in _watts:
        return None
    return {"watts": _watts[source], "at": _read_at[source]}


async def read_now(source: str | None) -> float | None:
    if source in (None, "fixed"):
        return None
    _failed.pop(source, None)
    return await _read(source)


# ------------------------------------------------------------------ metering
def _add(now: float):
    """Share the newest readings out among the running requests, for the time since each was last counted."""
    if not _active:
        return
    share = 1 / len(_active)
    for request in _active.values():
        hours = max(0.0, now - request["last"]) / 3600
        request["last"] = now
        for source, watts in _watts.items():
            if not _failed_now(source):
                request["energy"][source] = request["energy"].get(source, 0.0) + watts * hours * share


async def _sample():
    try:
        while _active:
            sources = (["host"] if _host_readable() else []) + [f"device:{d}" for d in _measured_devices()]
            await asyncio.gather(*(_read(source) for source in sources))
            _add(time.monotonic())
            await asyncio.sleep(SAMPLE_SECONDS)
    finally:
        global _sampler
        _sampler = None


@asynccontextmanager
async def measure(local: bool):
    """Time one model request; for a model on this machine or the local network, meter its energy too.
    Yields a function that returns the `_encore` record to put on the request's usage."""
    global _count, _sampler
    started = time.monotonic()
    number = None
    if local:
        _count += 1
        number = _count
        _add(started)        # requests already running had the GPU to themselves until now
        _active[number] = {"last": started, "energy": {}}
        if _sampler is None:
            _sampler = asyncio.get_running_loop().create_task(_sample())

    def record():
        now = time.monotonic()
        out = {"seconds": round(now - started, 3), "local": local}
        if number in _active:
            _add(now)
            out["energy"] = {k: round(v, 6) for k, v in _active[number]["energy"].items()}
        return out

    try:
        yield record
    finally:
        if number is not None:
            _add(time.monotonic())
            _active.pop(number, None)


def energy_for(user_id: int, info: dict) -> float | None:
    """Watt-hours to put on this user's account for one request, or None when it isn't measured."""
    if not info or not info.get("local"):
        return None
    source = source_of(user_id)
    if source == "fixed":
        return round((settings_for(user_id).get("watts") or 0) * info.get("seconds", 0) / 3600, 6)
    value = (info.get("energy") or {}).get(source) if source else None
    return None if value is None else round(value, 6)
