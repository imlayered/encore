"""Script each agent-finish path with ntfy mocked; report which ones actually publish. (scratch, delete after)"""
import asyncio
import json
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, "/home/herberto/Downloads/encore")

from backend import agent, checkins, db, notifications, tasks

tmp = tempfile.TemporaryDirectory()
patcher = patch.object(db, "DB_PATH", Path(tmp.name) / "app.db")
patcher.start()
db.init()
db.run("INSERT INTO users(id,username,pw_hash,is_admin,created) VALUES(1,'a','x',0,0)")
db.run("INSERT INTO notification_channels(user_id,data) VALUES(?,?)", 1,
       {"enabled": True, "topic": "test-topic", "include_preview": False, "base_url": ""})

posts = []


class FakeResponse:
    def raise_for_status(self):
        pass


class FakeClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        pass

    async def post(self, url, **kw):
        if url == "https://ntfy.sh":
            posts.append((url, kw.get("json")))
        return FakeResponse()


@asynccontextmanager
async def noop_lease(connection, **kwargs):
    yield


def scripted(replies, rounds):
    async def stream(client, connection, body, local, **kwargs):
        rounds.append(body)
        reply = replies[min(len(rounds), len(replies)) - 1]
        if isinstance(reply, str):
            yield {"choices": [{"delta": {"content": reply}, "finish_reason": "stop"}]}
            return
        yield {"choices": [{"delta": {"tool_calls": [{"index": n, "id": f"c{len(rounds)}_{n}", "function": {
            "name": name, "arguments": json.dumps(args)}} for n, (name, args) in enumerate(reply)]},
            "finish_reason": "tool_calls"}]}
    return stream


async def fake_run_agent(history, **kwargs):
    return {"content": "Task finished fine", "reasoning": "", "steps": []}


async def main():
    # ---- 1. background task agent ----
    with patch.object(notifications.httpx, "AsyncClient", return_value=FakeClient()), \
         patch.object(agent, "run_agent", fake_run_agent), \
         patch.object(tasks.providers, "model_lease", noop_lease):
        tid = tasks.create_task(1, "do a thing")
        await tasks._run(tid)
    print("TASK path  -> posts:", posts)
    posts.clear()

    # ---- 2. check-in agent (raises an item) ----
    rounds = []
    replies = [[("add_item", {"title": "Finish the CSV export tests", "detail": "Tests were left for later.",
                              "kind": "unfinished"})],
               "One thing: the CSV export tests are still open."]
    with patch.object(notifications.httpx, "AsyncClient", return_value=FakeClient()), \
         patch.object(agent.providers, "stream", scripted(replies, rounds)), \
         patch.object(checkins.providers, "model_lease", noop_lease):
        cid = checkins.start(1, "manual")
        await checkins._running[1]
    c = db.one("SELECT status,summary FROM checkins WHERE id=?", cid)
    print("CHECKIN path -> status:", c["status"], "| posts:", posts)
    posts.clear()

    # ---- 3. check-in agent (no items raised) ----
    rounds = []
    replies = ["Nothing needs you."]
    with patch.object(notifications.httpx, "AsyncClient", return_value=FakeClient()), \
         patch.object(agent.providers, "stream", scripted(replies, rounds)), \
         patch.object(checkins.providers, "model_lease", noop_lease):
        cid = checkins.start(1, "manual")
        await checkins._running[1]
    c = db.one("SELECT status,summary FROM checkins WHERE id=?", cid)
    print("CHECKIN (no items) -> status:", c["status"], "| posts:", posts)
    posts.clear()

    # ---- 4. coding agent _notify directly ----
    s = {"id": "s1", "user_id": 1, "title": "A coding session"}
    from backend import coder
    with patch.object(notifications.httpx, "AsyncClient", return_value=FakeClient()):
        await coder._notify(s, "Coding task finished", "done")
    print("CODER path -> posts:", posts)


asyncio.run(main())
