"""ntfy notifications for finished tasks and reminders."""
import logging
import secrets
import httpx
from . import db


def device_config(user_id):
    row = db.one("SELECT data FROM notification_channels WHERE user_id=?", user_id)
    if row:
        return row["data"]
    config = {"enabled": False, "topic": "encore-" + secrets.token_hex(16), "include_preview": False, "base_url": ""}
    db.run("INSERT OR IGNORE INTO notification_channels(user_id,data) VALUES(?,?)", user_id, config)
    return db.one("SELECT data FROM notification_channels WHERE user_id=?", user_id)["data"]


async def send_devices(config, title, body, task_id=None, *, click_path=None, actions=None):
    if not config.get("enabled"):
        raise ValueError("Enable device notifications first")
    payload = {"topic": config["topic"], "title": "encore · " + title, "message": body[:1500]}
    if config.get("base_url"):
        payload["click"] = config["base_url"].rstrip("/") + (click_path or ("/#task/" + str(int(task_id)) if task_id is not None else "/#tasks"))
    if actions:
        payload["actions"] = actions[:3]   # ntfy buttons, e.g. Approve / Deny
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post("https://ntfy.sh", json=payload)
        response.raise_for_status()


async def task_finished(task, settings, *, failed=False, result=""):
    title = "Task failed" if failed else "Task finished"
    try:
        row = db.one("SELECT data FROM notification_channels WHERE user_id=?", task["user_id"])
        if row and row["data"].get("enabled"):
            config = row["data"]
            body = task["title"]
            if config.get("include_preview") and result:
                body += "\n\n" + result[:1000]
            await send_devices(config, title, body, task["id"])
    except Exception:
        logging.exception("Could not deliver cross-device task notification")
