"""Server-wide counts for dashboards, behind a token of their own."""
import hashlib
import hmac
import os
import time

from fastapi import HTTPException, Request

from . import approvals, coder, db, devices
from .mcp_manager import manager as mcp

DAY = 24 * 60 * 60
STARTED_AT = time.monotonic()


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


def require_token(request: Request):
    token = os.environ.get("ENCORE_MONITORING_TOKEN", "").strip()
    if not token:
        raise HTTPException(404, "Monitoring is not enabled")
    scheme, _, given = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(_digest(given.strip()), _digest(token)):
        raise HTTPException(401, "Invalid monitoring token")


def snapshot() -> dict:
    since = time.time() - DAY
    task = db.one("SELECT COALESCE(SUM(status='running'),0) running, COALESCE(SUM(status='queued'),0) queued, "
                  "COALESCE(SUM(status='done' AND finished>=?),0) done, COALESCE(SUM(status='error' AND finished>=?),0) failed "
                  "FROM tasks", since, since)
    used = db.one("SELECT COUNT(*) n, COALESCE(SUM(prompt_tokens+completion_tokens),0) tokens FROM usage_events WHERE created>=?", since)
    paired = [row["id"] for row in db.all("SELECT id FROM devices")]
    connectors = [conn.status for conn in list(mcp.conns.values())]
    connected = connectors.count("connected")
    starting = connectors.count("starting")
    agents = len(coder.runs)
    if task["failed"] or connected + starting < len(connectors):
        status = "problem"
    elif task["running"] or agents:
        status = "busy"
    else:
        status = "ok"
    return {"status": status, "tasks_running": task["running"], "tasks_queued": task["queued"], "tasks_done_24h": task["done"],
            "tasks_failed_24h": task["failed"], "agents_running": agents, "approvals_waiting": len(approvals.waiting),
            "requests_24h": used["n"], "tokens_24h": used["tokens"], "devices": len(paired),
            "devices_online": sum(devices.online(device) for device in paired), "connectors": len(connectors),
            "connectors_connected": connected, "uptime_seconds": round(time.monotonic() - STARTED_AT)}
