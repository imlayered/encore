"""The browser agents drive and the user watches: headless Chromium through Playwright.

The tests that need Chromium skip when it isn't installed (python -m playwright install chromium)."""
import asyncio
import functools
import http.server
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import agent, browser, coder, db

PAGES = {
    "/": """<!doctype html><title>Test shop</title><h1>Welcome</h1>
<label for=q>Search</label> <input id=q placeholder="Search items">
<button onclick="document.getElementById('out').textContent='Results for '+q.value">Go</button>
<select id=size><option>Small</option><option>Large</option></select>
<input type=checkbox id=agree><label for=agree>I agree</label>
<a href="/two" target="_blank">Open details</a><p id=out></p>""",
    "/two": "<!doctype html><title>Details</title><h1>Details page</h1>",
}


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGES.get(self.path.split("?")[0])
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write((body or "not found").encode())

    def log_message(self, *a):
        pass


class _Db(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = patch.object(db, "DB_PATH", Path(self.tmp.name) / "t.db")
        self.db.start()
        db.init()
        db.run("INSERT INTO users(id,username,pw_hash,created,is_admin) VALUES(1,'admin','x',0,1)")
        db.run("INSERT INTO users(id,username,pw_hash,created,is_admin) VALUES(2,'user','x',0,0)")

    def tearDown(self):
        self.db.stop()
        self.tmp.cleanup()


class BrowserTest(_Db):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    async def asyncSetUp(self):
        if not await browser.probe(force=True):
            self.skipTest(browser.problem())

    async def asyncTearDown(self):
        # Playwright belongs to this test's event loop: start afresh in the next one.
        await browser.shutdown()
        browser._ok, browser._probed, browser._engine_lock = None, 0.0, None
        browser._watchers.clear()

    async def act(self, user_id, **args):
        step = {}
        return await browser.run_tool(user_id, args, step), step

    async def test_an_agent_drives_a_page_by_its_numbered_elements(self):
        out, step = await self.act(1, action="open", url=self.url)
        self.assertEqual((step["type"], step["title"]), ("browser", "Test shop"))
        self.assertIn('[1] textbox "Search" value=""', out)
        self.assertIn('[2] button "Go"', out)
        self.assertIn("options: Small | Large", out)
        self.assertIn('checkbox "I agree" (not checked)', out)
        await self.act(1, action="type", ref=1, text="lamp")
        out, step = await self.act(1, action="click", ref=2)
        self.assertEqual(step["label"], "Click “Go”")
        self.assertIn("Results for lamp", out)
        _, step = await self.act(1, action="select", ref=3, text="Large")
        self.assertEqual(step["label"], "Choose “Large” in the select")     # no label on the page: named by its role
        out, _ = await self.act(1, action="click", ref=4)
        self.assertIn("(checked)", out)
        # A link that opens a new tab: the agent looks at that tab next, as a person would.
        out, _ = await self.act(1, action="click", ref=5)
        self.assertIn("Tab 2 of 2: Details", out)
        out, _ = await self.act(1, action="switch_tab", tab=1)
        self.assertIn("Tab 1 of 2: Test shop", out)
        out, step = await self.act(1, action="click", ref=42)
        self.assertTrue(out.startswith("Error: There's no element [42]"))
        self.assertIn("Interactive elements:", out)      # with the page as it is, to carry on from
        self.assertIn("no element", step["error"])

    async def test_private_addresses_are_for_admins_only(self):
        out, step = await self.act(2, action="open", url=self.url)
        self.assertIn("private or local address", step["error"])
        self.assertTrue(out.startswith("Error:"))
        out, _ = await self.act(1, action="open", url=self.url)
        self.assertIn("Test shop", out)

    async def test_the_user_watches_and_takes_over(self):
        q = await browser.watch(1)
        first = json.loads((await q.get())[6:])
        self.assertEqual((first["t"], first["open"]), ("state", False))
        await browser.user_input(1, {"kind": "open", "url": self.url})
        s = await browser.get(1)
        await s.settle()
        kinds = set()
        for _ in range(20):
            try:
                kinds.add(json.loads((await asyncio.wait_for(q.get(), 3))[6:])["t"])
            except TimeoutError:
                break
            if kinds >= {"state", "frame"}:
                break
        self.assertEqual(kinds, {"state", "frame"})       # the page, live
        box = await (await s.active()).locator("#q").bounding_box()
        await browser.user_input(1, {"kind": "down", "x": box["x"] + 5, "y": box["y"] + 5})
        await browser.user_input(1, {"kind": "up", "x": box["x"] + 5, "y": box["y"] + 5})
        await browser.user_input(1, {"kind": "text", "text": "chair"})
        await browser.user_input(1, {"kind": "key", "key": "Shift+Home"})
        await browser.user_input(1, {"kind": "text", "text": "desk"})
        self.assertEqual(await (await s.active()).locator("#q").input_value(), "desk")
        with self.assertRaises(browser.BrowserError):
            await browser.user_input(1, {"kind": "key", "key": "rm -rf"})
        await browser.unwatch(1, q)
        self.assertIsNone(s.cdp)      # no screencast with nobody watching

    async def test_sign_ins_survive_the_browser_closing(self):
        await self.act(1, action="open", url=self.url)
        await (await (await browser.get(1)).active()).evaluate("document.cookie = 'session=abc; max-age=3600'")
        await browser.close(1)
        self.assertTrue(browser._state_file(1).exists())
        s = await browser.get(1)
        await s.goto(self.url)
        self.assertIn("session=abc", await (await s.active()).evaluate("document.cookie"))


class OfferedTest(_Db):
    """Who gets the tool, and how its calls are counted (no Chromium needed)."""

    async def test_offered_with_web_access_to_a_users_own_chats(self):
        with patch.object(browser, "available", return_value=True):
            self.assertTrue(agent.browser_offered(True, 1, "chat"))
            self.assertTrue(agent.browser_offered(True, 1, "task"))
            self.assertFalse(agent.browser_offered(False, 1, "chat"))
            self.assertFalse(agent.browser_offered(True, None, "chat"))
            self.assertFalse(agent.browser_offered(True, 1, "incognito"))       # it keeps the user's cookies
            self.assertFalse(agent.browser_offered(True, 1, "chat", is_helper=True))
            self.assertIn("browser", [t["function"]["name"] for t in coder.tool_specs("edits", True)])
            self.assertNotIn("browser", [t["function"]["name"] for t in coder.tool_specs("edits", False)])
        self.assertFalse(agent.browser_offered(True, 1, "chat"))    # not when Chromium isn't there

    async def test_browser_actions_have_their_own_limit(self):
        rounds, ran = [], []
        clicks = [[("browser", {"action": "click", "ref": n})] for n in range(5)]
        replies = clicks + [[("web_search", {"query": "x"})], "Done."]

        async def stream(client, connection, body, local, **kwargs):
            rounds.append(body)
            reply = replies[min(len(rounds), len(replies)) - 1]
            if isinstance(reply, str):
                yield {"choices": [{"delta": {"content": reply}, "finish_reason": "stop"}]}
                return
            yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": f"c{len(rounds)}", "function": {
                "name": reply[0][0], "arguments": json.dumps(reply[0][1])}}]}, "finish_reason": "tool_calls"}]}

        async def run_tool(user_id, args, step):
            ran.append(args["action"])
            step.update(type="browser", label="Click")
            return "page"

        async def search(name, args, *a, **k):
            if name == "browser":
                return await browser.run_tool(1, args, a[1])
            return "results"

        with patch.object(browser, "available", return_value=True), patch.object(browser, "run_tool", run_tool), \
                patch.object(agent.providers, "stream", stream), patch.object(agent, "_run_tool", search):
            msg = await agent.run_agent([{"role": "system", "content": "x"}, {"role": "user", "content": "go"}], settings={},
                                        web=True, think=False, use_mcp=False, budget=1, user_id=1)
        self.assertEqual(ran, ["click"] * 5)
        results = [m["content"] for m in rounds[-1]["messages"] if m["role"] == "tool"]
        self.assertTrue(results[-1].startswith("results"))      # five clicks, and the one web search still fit a budget of 1
        self.assertEqual(msg["content"], "Done.")
        self.assertEqual([s.get("label") for s in msg["steps"]][:1], ["Click"])

    def test_labels(self):
        self.assertEqual(browser.describe(1, {"action": "open", "url": "example.com/a"}), "Open example.com")
        self.assertEqual(browser.describe(1, {"action": "press", "key": "Enter"}), "Press Enter")
        self.assertEqual(browser.describe(1, {"action": "click", "ref": 3}), "Click [3]")
        self.assertEqual(browser.describe(1, {"action": "scroll", "direction": "up"}), "Scroll up")


if __name__ == "__main__":
    unittest.main()
