"""Chats get the same checklist (update_plan) and questions (ask_user) as coding sessions, while the user watches."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend import agent, db
from backend import app as mod
from backend.auth import current_user


def scripted(replies, rounds):
    """A fake model that sends `replies` in order: lists of (tool, args), or text."""
    async def stream(client, connection, body, local, **kwargs):
        rounds.append(body)
        reply = replies[min(len(rounds), len(replies)) - 1]
        if isinstance(reply, str):
            yield {"choices": [{"delta": {"content": reply}, "finish_reason": "stop"}]}
            return
        yield {"choices": [{"delta": {"tool_calls": [{"index": n, "id": f"c{len(rounds)}_{n}", "function": {
            "name": name, "arguments": json.dumps(args)}} for n, (name, args) in enumerate(reply)]}, "finish_reason": "tool_calls"}]}
    return stream


async def run(replies, *, ask=None, events=None, budget=6, web=False):
    rounds = []

    async def on_event(kind, payload):
        if events is not None:
            events.append((kind, json.loads(json.dumps(payload))))

    async def fake_tool(name, args, mcp_map, step, *a, **k):
        step.update(type="search", query=args.get("query"))
        return "results"

    with patch.object(agent.providers, "stream", scripted(replies, rounds)), patch.object(agent, "_run_tool", fake_tool):
        msg = await agent.run_agent([{"role": "system", "content": "x"}, {"role": "user", "content": "go"}], settings={},
                                    web=web, think=False, use_mcp=False, budget=budget, on_event=on_event, ask=ask)
    return msg, rounds


class ChatPlanTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_offered_when_the_user_is_watching(self):
        _, rounds = await run(["hi"], web=True)
        self.assertNotIn("update_plan", json.dumps(rounds[0].get("tools")))     # background tasks can't answer

        async def ask(step):
            return "x"
        _, rounds = await run(["hi"], ask=ask)
        names = [t["function"]["name"] for t in rounds[0]["tools"]]
        self.assertEqual(sorted(names), ["ask_user", "update_plan"])

    async def test_the_plan_is_sent_kept_short_and_does_not_use_the_tool_budget(self):
        events = []
        items = [{"text": f"part {n}", "status": "in_progress" if n == 0 else "pending"} for n in range(9)]
        searches = [("web_search", {"query": f"q{n}"}) for n in range(agent.PLAN_NUDGE_CALLS)]

        async def ask(step):
            return "x"
        msg, rounds = await run([[("update_plan", {"items": items})], searches, "Done."], ask=ask, events=events, budget=3, web=True)
        self.assertEqual(len(msg["plan"]), agent.PLAN_MAX_ITEMS)
        self.assertEqual([v for k, v in events if k == "plan"][-1], msg["plan"])   # the reply closed the checklist
        self.assertTrue(all(i["status"] == "done" for i in msg["plan"]))
        results = [m["content"] for m in rounds[-1]["messages"] if m["role"] == "tool"]
        self.assertTrue(results[0].startswith("Plan updated: 0 of 7 done."))
        self.assertTrue(all(r.startswith("results") for r in results[1:]))      # the budget of 3 covered the searches
        self.assertIn("mark them done with update_plan", results[-1])            # the reminder after a few calls
        self.assertNotIn("Checklist", results[-2])
        self.assertFalse([s for s in msg["steps"] if s.get("type") == "question"])

    async def test_a_leftover_plan_is_closed_when_the_reply_finishes(self):
        # A simple question: the model makes a one-item checklist, answers, and never ticks it off. The reply
        # finishing closes the list instead of leaving it stuck at "0 of 1 done, 1 in progress".
        events = []

        async def ask(step):
            return "x"
        msg, _ = await run([[("update_plan", {"items": [{"text": "answer", "status": "in_progress"}]})], "Done."], ask=ask, events=events)
        self.assertEqual([i["status"] for i in msg["plan"]], ["done"])
        self.assertEqual([v for k, v in events if k == "plan"][-1], msg["plan"])

    async def test_ask_user_waits_for_the_answer(self):
        asked = []

        async def ask(step):
            asked.append(json.loads(json.dumps(step)))
            await asyncio.sleep(0)
            return "Somewhere warm"
        options = [{"label": "Tokyo"}, {"label": "Lisbon", "recommended": True, "description": "Cheaper"}]
        msg, rounds = await run([[("ask_user", {"question": "Where to?", "options": options})], "Lisbon it is."], ask=ask)
        self.assertEqual(asked[0]["status"], "waiting")
        self.assertEqual([o["recommended"] for o in asked[0]["options"]], [False, True])
        q = msg["steps"][0]
        self.assertEqual((q["type"], q["status"], q["answer"]), ("question", "answered", "Somewhere warm"))
        result = [m["content"] for m in rounds[-1]["messages"] if m["role"] == "tool"][0]
        self.assertIn("The user answered: Somewhere warm", result)
        self.assertIn("own words", result)


class AnswerEndpointTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dbpatch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.dbpatch.start()
        db.init()
        mod.app.dependency_overrides[current_user] = lambda: {"id": 1}
        self.client = TestClient(mod.app)

    def tearDown(self):
        mod.app.dependency_overrides.clear()
        mod.chat_questions.clear()
        self.dbpatch.stop()
        self.tmp.cleanup()

    def test_only_the_asker_can_answer_and_only_once(self):
        loop = asyncio.new_event_loop()
        try:
            mine, theirs = loop.create_future(), loop.create_future()
            mod.chat_questions.update({"q1": (1, mine), "q2": (2, theirs)})
            self.assertEqual(self.client.post("/api/chat/answer", json={"step": "q2", "answer": "yes"}).status_code, 409)
            self.assertEqual(self.client.post("/api/chat/answer", json={"step": "nope", "answer": "yes"}).status_code, 409)
            self.assertEqual(self.client.post("/api/chat/answer", json={"step": "q1", "answer": " Lisbon "}).status_code, 200)
            self.assertEqual(mine.result(), "Lisbon")
            self.assertEqual(self.client.post("/api/chat/answer", json={"step": "q1", "answer": "again"}).status_code, 409)
            self.assertFalse(theirs.done())
        finally:
            loop.close()



class StreamShutdownTest(unittest.IsolatedAsyncioTestCase):
    """The dashboard's live streams end when the server is told to stop, or it would wait for them forever."""

    async def test_streams_end_when_the_server_stops(self):
        q = asyncio.Queue()
        q.put_nowait("event")
        self.assertEqual(await mod._next_event(q), "event")
        self.assertIsNone(await mod._next_event(q, timeout=0.05))     # quiet: time for a keep-alive
        waiting = asyncio.create_task(mod._next_event(q))
        await asyncio.sleep(0.05)
        mod.stopping.set()
        try:
            with self.assertRaises(mod.ServerStopping):
                await asyncio.wait_for(waiting, 1)
        finally:
            mod.stopping.clear()
        q.put_nowait("kept")
        self.assertEqual(await mod._next_event(q), "kept")        # the wait didn't take an event with it


if __name__ == "__main__":
    unittest.main()
