import tempfile, unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from backend import agent, audit, db, memory, providers, share
from backend import app as mod
from backend.auth import current_user


@asynccontextmanager
async def noop_lease(connection, *, scheduled=False):
    yield


class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


class FakeClient:
    """A minimal httpx.AsyncClient stand-in: records calls, returns canned responses by URL."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append(url)
        status, body = self.responses.get(url, (404, {}))
        return FakeResponse(status, body)


class ExactContextTest(unittest.IsolatedAsyncioTestCase):
    LLAMA_CONN = {"kind": "llama", "model": "m", "base_url": "http://localhost:8080/v1", "api_key": ""}
    MSGS = {"messages": [{"role": "user", "content": "hi"}]}

    def setUp(self):
        agent._no_exact.clear()
        agent._count_via.clear()

    async def test_counts_tokens_from_apply_template_tokens_field(self):
        client = FakeClient({"http://localhost:8080/apply-template": (200, {"prompt": "x", "tokens": [1, 2, 3]})})
        self.assertEqual(await agent.exact_prompt_tokens(client, self.LLAMA_CONN, self.MSGS), 3)

    async def test_counts_tokens_via_tokenize_when_template_returns_prompt(self):
        client = FakeClient({
            "http://localhost:8080/apply-template": (200, {"prompt": "hello"}),
            "http://localhost:8080/tokenize": (200, {"tokens": [1, 2, 3, 4, 5]}),
        })
        self.assertEqual(await agent.exact_prompt_tokens(client, self.LLAMA_CONN, self.MSGS), 5)

    async def test_missing_endpoints_return_none_and_are_remembered(self):
        client = FakeClient({"http://localhost:8080/apply-template": (404, {})})
        self.assertIsNone(await agent.exact_prompt_tokens(client, self.LLAMA_CONN, self.MSGS))
        self.assertIn(("http://localhost:8080", "m"), agent._no_exact)
        # it tried both ways of counting (llama.cpp's and Anthropic's), and remembers: a second call doesn't hit the server
        self.assertEqual(client.calls, ["http://localhost:8080/apply-template", "http://localhost:8080/v1/messages/count_tokens"])
        self.assertIsNone(await agent.exact_prompt_tokens(client, self.LLAMA_CONN, self.MSGS))
        self.assertEqual(len(client.calls), 2)

    async def test_counts_through_anthropic_count_tokens_and_splits_exactly(self):
        """Strata has no /apply-template but counts Anthropic-style; each part is the drop when it's emptied."""
        class Counting(FakeClient):
            async def post(self, url, json=None, headers=None, timeout=None):
                self.calls.append(url)
                if not url.endswith("/count_tokens"):
                    return FakeResponse(404, {})
                n = 3 + len(json.get("system") or "")           # 3: the template's own tokens
                for m in json["messages"]:
                    n += 2                                         # role markers
                    for part in m["content"]:
                        n += len(part.get("text") or "") + len(str(part.get("content") or "")) + len(str(part.get("input") or "")) - 2 * (part.get("input") == {})
                n += 50 * len(json.get("tools") or [])
                return FakeResponse(200, {"input_tokens": n})
        conn = {"kind": "openai", "model": "m", "base_url": "http://localhost:11502/v1", "api_key": "k"}
        body = {"messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello"},
                             {"role": "assistant", "content": "ok", "tool_calls": [{"id": "1", "type": "function", "function": {"name": "f", "arguments": '{"a": 1}'}}]},
                             {"role": "tool", "tool_call_id": "1", "content": "result!"}],
                "tools": [{"type": "function", "function": {"name": "f", "description": "", "parameters": {}}}]}
        client = Counting({})
        self.assertEqual(await agent.exact_prompt_tokens(client, conn, body), client_total := await agent.count_tokens(client, conn, body["messages"], body["tools"]))
        parts = await agent.exact_parts(client, conn, body)
        self.assertEqual(parts["tools"], 50)
        self.assertEqual(round(sum(parts.values())), client_total)
        self.assertGreater(parts["tool"], parts["user"])          # "result!" is longer than "hello"
        ctx = agent.context_breakdown(body["messages"], body["tools"], 1000, {"prompt_tokens": client_total}, split=parts)
        self.assertTrue(ctx["split_exact"])
        self.assertEqual({p["key"]: p["tokens"] for p in ctx["parts"]}["tools"], 50)

    async def test_cloud_connection_is_skipped_without_http(self):
        conn = {"kind": "openai", "model": "m", "base_url": "https://api.openai.com/v1", "api_key": ""}
        client = FakeClient({})
        self.assertIsNone(await agent.exact_prompt_tokens(client, conn, self.MSGS))
        self.assertEqual(client.calls, [])

    async def test_shared_buddy_is_skipped(self):
        conn = dict(self.LLAMA_CONN, buddy_peer="peer")
        client = FakeClient({})
        self.assertIsNone(await agent.exact_prompt_tokens(client, conn, self.MSGS))
        self.assertEqual(client.calls, [])

    async def test_builtin_server_uses_local_llama_root(self):
        client = FakeClient({"http://127.0.0.1:8081/apply-template": (200, {"tokens": [1, 2]})})
        self.assertEqual(await agent.exact_prompt_tokens(client, None, self.MSGS), 2)

    def test_breakdown_source_is_reported(self):
        msgs = [{"role": "user", "content": "x" * 360}]
        self.assertEqual(agent.context_breakdown(msgs, None, 1000)["source"], "estimate")
        self.assertEqual(agent.context_breakdown(msgs, None, 1000, exact=123)["source"], "tokenizer")
        self.assertEqual(agent.context_breakdown(msgs, None, 1000, exact=123)["used"], 123)
        ctx = agent.context_breakdown(msgs, None, 1000, {"prompt_tokens": 500})
        self.assertEqual(ctx["source"], "server")
        self.assertEqual(ctx["used"], 500)


class NewFeaturesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dbpatch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.dbpatch.start()
        db.init()
        db.run("INSERT INTO users(id,username,pw_hash,is_admin,created) VALUES(?,?,?,?,0)", 1, "herberto", "unused", 0)
        mod.app.dependency_overrides[current_user] = lambda: {"id": 1, "username": "herberto", "is_admin": 0}
        self.client = TestClient(mod.app)

    def tearDown(self):
        mod.app.dependency_overrides.clear()
        self.dbpatch.stop()
        self.tmp.cleanup()

    def test_prepare_documents_text_and_limits(self):
        docs = mod._prepare_documents([{"name": "notes.txt", "text": "line one\nline two"}])
        self.assertEqual(docs, [{"name": "notes.txt", "text": "line one\nline two"}])
        # empty doc rejected
        with self.assertRaises(Exception):
            mod._prepare_documents([{"name": "empty.txt", "text": "   "}])
        # too many docs rejected
        with self.assertRaises(Exception):
            mod._prepare_documents([{"name": f"d{i}.txt", "text": "x"} for i in range(mod.MAX_DOCS + 1)])

    def test_prepare_documents_pdf_invalid(self):
        # invalid base64 -> 400
        with self.assertRaises(Exception):
            mod._prepare_documents([{"name": "bad.pdf", "data": "not!valid!base64"}])

    def test_chat_with_document_prepends_text_and_saves(self):
        seen = {}
        async def fake_run_agent(history, **kwargs):
            seen["history"] = history
            return {"role": "assistant", "content": "Got it", "reasoning": "", "steps": []}
        with patch.object(mod.agent, "run_agent", fake_run_agent), patch.object(mod.model_manager, "desired_loaded", True), \
             patch.object(mod.providers, "model_lease", noop_lease):
            r = self.client.post("/api/chat", json={
                "content": "Summarize this.",
                "documents": [{"name": "report.txt", "text": "Quarterly revenue rose 12%."}],
            })
        self.assertEqual(r.status_code, 200, r.text)
        # the document text should be in the user message sent to the model
        user_msgs = [m for m in seen["history"] if m["role"] == "user"]
        self.assertTrue(any("Quarterly revenue rose 12%" in str(m["content"]) for m in user_msgs))
        # and saved on the chat
        chat = db.one("SELECT messages FROM chats ORDER BY id DESC LIMIT 1")
        self.assertEqual(chat["messages"][0]["documents"][0]["name"], "report.txt")

    def test_audit_log_roundtrip(self):
        audit.log(1, "Signed in", "from 1.2.3.4")
        audit.log(1, "Device paired", "My laptop")
        events = audit.list_for(1)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["action"], "Device paired")  # newest first
        r = self.client.get("/api/audit")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()), 2)

    def test_memory_prompt_block_auto(self):
        block_on = memory.prompt_block([], auto=True)
        block_off = memory.prompt_block([], auto=False)
        self.assertIn("own initiative", block_on)
        self.assertNotIn("own initiative", block_off)

    def test_share_quota_blocks_when_exceeded(self):
        buddy = {"id": 1, "user_id": 1, "name": "Alice", "prompt_tokens": 100, "completion_tokens": 50}
        data = {"quota_tokens": 0}
        share._check_quota(buddy, data)  # no limit -> ok
        data = {"quota_tokens": 100}
        with self.assertRaises(share.ShareError):
            share._check_quota(buddy, data)  # 150 >= 100 -> blocked
        data = {"quota_tokens": 1000}
        share._check_quota(buddy, data)  # 150 < 1000 -> ok

    def test_settings_auto_memory_roundtrip(self):
        r = self.client.put("/api/settings", json={"auto_memory": False})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["auto_memory"])
        r = self.client.put("/api/settings", json={"auto_memory": True})
        self.assertTrue(r.json()["auto_memory"])


if __name__ == "__main__":
    unittest.main()