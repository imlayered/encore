"""CPU / RAM / GPU usage for the sidebar dials."""
import shutil
import subprocess
import time

import psutil

_cache = {"t": 0.0, "data": None}
_NVSMI = shutil.which("nvidia-smi")
psutil.cpu_percent(None)  # prime so the first reading isn't 0


def _gpu():
    if not _NVSMI:
        return None
    try:
        out = subprocess.run(
            [_NVSMI, "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip().splitlines()[0]
        name, util, used, total, temp = [x.strip() for x in out.split(",")]
        return {"name": name, "util": float(util), "mem_used": float(used) / 1024, "mem_total": float(total) / 1024,
                "temp": float(temp)}
    except Exception:
        return None


def snapshot():
    if _cache["data"] and time.time() - _cache["t"] < 1.5:
        return _cache["data"]
    vm = psutil.virtual_memory()
    data = {
        "cpu": psutil.cpu_percent(None),
        "ram": vm.percent, "ram_used": (vm.total - vm.available) / 1024 ** 3, "ram_total": vm.total / 1024 ** 3,
        "gpu": _gpu(),
    }
    _cache.update(t=time.time(), data=data)
    return data
