import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from backend import app as mod
from backend import agent, coder, db, devices, pool, providers
from backend.auth import current_user

ADMIN, USER = 1, 2


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dbpatch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.dbpatch.start()
        db.init()
        db.run("INSERT INTO users(id,username,pw_hash,is_admin,created) VALUES(1,'admin','x',1,0)")
        db.run("INSERT INTO users(id,username,pw_hash,is_admin,created) VALUES(2,'user','x',0,0)")
        self.as_user = ADMIN
        mod.app.dependency_overrides[current_user] = lambda: db.one("SELECT id,username,is_admin FROM users WHERE id=?", self.as_user)
        self.client = TestClient(mod.app)
        pool._state.clear()
        pool._affinity.clear()
        devices.links.clear()   # device ids restart at 1 in each test database

        async def probe(row):    # no network in tests: probes find nothing new
            pool.state(row).checked = 9e12
        self.probe = patch.object(pool, "_probe", probe)
        self.probe.start()
        self.addCleanup(self.probe.stop)

    def tearDown(self):
        mod.app.dependency_overrides.clear()
        self.dbpatch.stop()
        self.tmp.cleanup()
        pool._state.clear()
        pool._affinity.clear()

    def add(self, name, *, shared=False, pool_name="", url=None, as_user=ADMIN, expect=200):
        self.as_user = as_user
        r = self.client.post("/api/model-connections", json={
            "name": name, "kind": "llama", "base_url": url or f"http://{name}.test/v1", "api_key": "KEY_" + name,
            "shared": shared, "pool": pool_name, "slots": 1})
        self.assertEqual(r.status_code, expect, r.text)
        return r.json()


class SharingTest(Base):
    def test_shared_connections_are_for_everyone_but_only_admins_edit_them(self):
        shared = self.add("gpu", shared=True)
        self.add("mine", as_user=USER)
        self.add("nope", shared=True, as_user=USER, expect=403)

        self.as_user = USER
        listed = {c["name"]: c for c in self.client.get("/api/model-connections").json()}
        self.assertEqual(set(listed), {"gpu", "mine"})
        self.assertFalse(listed["gpu"]["editable"])
        self.assertNotIn("base_url", listed["gpu"])          # users don't see where a shared server is
        self.assertTrue(listed["mine"]["editable"])
        self.assertEqual(providers.get(shared["id"], USER, "m")["api_key"], "KEY_gpu")
        body = {"name": "x", "kind": "llama", "base_url": "http://evil.test/v1"}
        self.assertEqual(self.client.put(f"/api/model-connections/{shared['id']}", json=body).status_code, 403)
        self.assertEqual(self.client.delete(f"/api/model-connections/{shared['id']}").status_code, 403)

        self.as_user = ADMIN
        self.assertEqual(self.client.get("/api/model-connections").json()[0]["base_url"], "http://gpu.test/v1")

    def test_admins_only_policy(self):
        self.add("gpu", shared=True)
        mine = self.add("mine", as_user=USER)
        admin_own = self.add("admin-private")

        self.as_user = USER
        self.assertEqual(self.client.put("/api/connection-policy", json={"admins_only": True}).status_code, 403)
        self.as_user = ADMIN
        self.assertTrue(self.client.put("/api/connection-policy", json={"admins_only": True}).json()["admins_only"])

        self.as_user = USER
        self.assertEqual(self.client.get("/api/connection-policy").json(), {"admins_only": True, "can_add": False})
        self.assertEqual([c["name"] for c in self.client.get("/api/model-connections").json()], ["gpu"])
        self.add("another", as_user=USER, expect=403)
        with self.assertRaises(ValueError):
            providers.get(mine["id"], USER, "m")             # old personal connections stop working
        self.assertEqual(self.client.put("/api/settings", json={"default_connection_id": mine["id"], "default_model": "m"}).json()["default_connection_id"], None)

        self.as_user = ADMIN
        names = {c["name"] for c in self.client.get("/api/model-connections").json()}
        self.assertEqual(names, {"gpu", "admin-private"})    # admins keep their own
        self.assertEqual(providers.get(admin_own["id"], ADMIN, "m")["name"], "admin-private")


class RoutingTest(Base):
    async def test_requests_go_only_to_servers_with_the_model(self):
        a, b = self.rows()
        pool.state(a).models = {"gemma"}
        pool.state(b).models = {"gemma", "glm"}
        self.assertEqual(pool.pick(providers.get(a["id"], USER, "glm"))["name"], "gpu-b")
        self.assertEqual(pool.pick(providers.get(b["id"], USER, "gemma"))["name"], "gpu-b")   # both have it: keep the pick

    async def test_same_model_under_another_servers_name(self):
        a, b = self.rows()
        pool.state(a).models = {"qwen/qwen3.5-9b"}
        pool.state(b).models = {"qwen3.5:9b", "qwen2.5:7b-instruct"}
        conn = providers.get(a["id"], USER, "qwen/qwen3.5-9b")
        async with pool.use(pool.pick(conn)):                    # a is busy, so b takes it under Ollama's name
            member = pool.pick(conn)
            self.assertEqual((member["name"], pool.resolve(member, conn)["model"]), ("gpu-b", "qwen3.5:9b"))
        picked_on_b = providers.get(a["id"], USER, "qwen3.5:9b")    # picked from b's list, sent to a by its name
        self.assertEqual(pool.resolve(pool.pick(picked_on_b), picked_on_b)["model"], "qwen/qwen3.5-9b")
        self.assertIsNone(pool.match_model({"gemma-4-12b-qat"}, "google/gemma-4-12b"))
        self.assertEqual(pool.match_model({"llama3:latest"}, "llama3"), "llama3:latest")

    def rows(self):
        a = self.add("gpu-a", shared=True, pool_name="qwen")
        b = self.add("gpu-b", shared=True, pool_name="qwen")
        self.add("other", shared=True, pool_name="different")
        return a, b

    async def test_least_busy_member_and_affinity(self):
        a, b = self.rows()
        conn = providers.get(a["id"], USER, "m")
        self.assertEqual([m["name"] for m in pool.members(conn)], ["gpu-a", "gpu-b"])
        self.assertEqual(pool.pick(conn)["name"], "gpu-a")
        async with pool.use(pool.pick(conn)):
            self.assertEqual(pool.pick(conn)["name"], "gpu-b")   # a is full, so the next request goes to b
            target = pool.resolve(pool.pick(conn), conn)
            self.assertEqual((target["api_key"], target["model"]), ("KEY_gpu-b", "m"))
        pool._remember("chat:1", b["id"])
        self.assertEqual(pool.pick(conn, "chat:1")["name"], "gpu-b")  # sticks for the prompt cache
        async with pool.use(pool.resolve(pool.members(conn)[1], conn)):
            self.assertEqual(pool.pick(conn, "chat:1")["name"], "gpu-a")  # unless it's busy and another isn't

    async def test_failover_when_a_member_is_unreachable(self):
        a, b = self.rows()
        conn = providers.get(a["id"], USER, "m")
        hosts = []

        class Response:
            status_code = 200
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}'

        class Client:
            def stream(self, method, url, **kw):
                hosts.append(httpx.URL(url).host)
                if "gpu-a" in url:
                    raise httpx.ConnectError("refused")
                return Response()

        body = {"messages": [{"role": "user", "content": "x"}], "temperature": 0.5, "chat_template_kwargs": {}}
        events = [e async for e in providers.completions(Client(), conn, body, "chat:9", report_endpoint=True)]
        self.assertEqual(hosts, ["gpu-a.test", "gpu-b.test"])
        self.assertEqual([e["_endpoint"]["name"] for e in events if "_endpoint" in e], ["gpu-a", "gpu-b"])
        self.assertEqual(events[-1]["choices"][0]["delta"]["content"], "hi")
        self.assertFalse(pool.state(a).up)
        self.assertEqual(pool._affinity["chat:9"][0], b["id"])
        self.assertEqual(pool.pick(conn)["name"], "gpu-b")      # a is skipped while it's down
        self.assertEqual(pool.state(b).active, 0)

    async def test_busy_status_is_shared_between_users(self):
        single = self.add("solo", shared=True)

        async def probe(row):
            ep = pool.state(row); ep.up = True; ep.checked = 9e12

        with patch.object(pool, "_probe", probe):
            self.as_user = USER
            self.assertEqual(self.client.get("/api/model-connections/status").json()[str(single["id"])]["status"], "ready")
            pool.state(single).active = 1                 # the admin is using it
            status = self.client.get("/api/model-connections/status").json()[str(single["id"])]
            self.assertEqual((status["status"], status["in_use"], status["capacity"]), ("busy", 1, 1))
            # The user's own connection to the same machine is busy too: state is per server, not per connection.
            own = self.add("my-solo", url="http://solo.test/v1/", as_user=USER)
            self.assertEqual(self.client.get("/api/model-connections/status").json()[str(own["id"])]["status"], "busy")


class ContextTest(Base):
    def fake_client(self, contexts):
        """Ollama-like servers: /api/ps lists the loaded model with its context; LM Studio and llama.cpp paths 404."""
        class Resp:
            def __init__(self, code, data=None): self.status_code, self._data = code, data
            def json(self): return self._data

        class Client:
            async def get(self, url, **kw):
                host = httpx.URL(url).host
                if url.endswith("/api/ps") and host in contexts:
                    return Resp(200, {"models": [{"name": "qwen3.5:9b", "context_length": contexts[host]}]})
                return Resp(404)

            async def post(self, url, **kw):
                return Resp(404)
        return Client()

    async def test_ollama_context_and_the_smallest_in_a_pool(self):
        a = self.add("gpu-a", shared=True, pool_name="p")
        self.add("gpu-b", shared=True, pool_name="p")
        providers._context_cache.clear()
        client = self.fake_client({"gpu-a.test": 32768, "gpu-b.test": 4096})
        alone = providers.get(a["id"], USER, "qwen/qwen3.5-9b") | {"pool": ""}
        self.assertEqual(await providers.loaded_context(client, alone), 32768)   # matched under Ollama's name
        providers._context_cache.clear()
        pooled = providers.get(a["id"], USER, "qwen/qwen3.5-9b")
        self.assertEqual(await providers.loaded_context(client, pooled), 4096)   # fits whichever server takes it

    def test_too_small_context_is_explained_and_ollama_overflow_is_recognised(self):
        with self.assertRaisesRegex(RuntimeError, "OLLAMA_CONTEXT_LENGTH"):
            coder._budget(4096, 1, "x" * 9000, coder.tool_specs("auto", False), "qwen3.5:9b")
        self.assertGreater(coder._budget(32768, 1, "x" * 9000, coder.tool_specs("auto", False), "m"), 50_000)
        self.assertEqual(coder._budget(None, 2, "", [], "m"), coder.DEFAULT_CONTEXT_CHARS // 2)
        self.assertTrue(agent.CONTEXT_OVERFLOW.search("API request failed (HTTP 400): the prompt is longer than the context length "
                                                      "currently available to the model; shorten the prompt"))


class HelperTest(Base):
    async def test_parallel_helpers_report_back(self):
        did = devices.pair(devices.create_pairing(ADMIN)["code"], "d", {"shell": "bash"})["device_id"]
        device = db.one("SELECT * FROM devices WHERE id=?", did)
        a = self.add("gpu-a", pool_name="p")
        self.add("gpu-b", pool_name="p")
        live, peak, main_rounds = [0], [0], []

        async def fake_completions(client, connection, body):
            system = body["messages"][0]["content"]
            if "You are a helper" in system:
                task = body["messages"][1]["content"]
                if body["messages"][-1]["role"] == "user":
                    live[0] += 1; peak[0] = max(peak[0], live[0])
                    await asyncio.sleep(0.05)                    # both helpers are mid-request at once
                    live[0] -= 1
                    yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "r" + task[-1], "function": {"name": "read_file", "arguments": json.dumps({"path": task[-1] + ".py"})}}]}, "finish_reason": "tool_calls"}]}
                else:
                    yield {"choices": [{"delta": {"content": f"Report {task[-1]} from {connection['name']}"}, "finish_reason": "stop"}]}
                return
            main_rounds.append(body)
            if len(main_rounds) == 1:
                calls = [{"index": i, "id": f"d{i}", "function": {"name": "delegate", "arguments": json.dumps({"task": f"look at {x}", "title": x})}} for i, x in enumerate("ab")]
                yield {"choices": [{"delta": {"tool_calls": calls}, "finish_reason": "tool_calls"}]}
            else:
                yield {"choices": [{"delta": {"content": "Done."}, "finish_reason": "stop"}]}

        async def agent_loop():
            while True:
                for cmd in await devices.poll(device, [], None):
                    out = ("{}", {"context": None}) if cmd["tool"] == "_context" else (f"contents of {cmd['args']['path']}", {"path": cmd["args"]["path"]})
                    devices.deliver_result(device, {"id": cmd["id"], "ok": True, "output": out[0], "display": out[1]})

        bot = asyncio.create_task(agent_loop())
        with patch.object(providers, "_completions", fake_completions), patch.object(providers, "loaded_context", return_value=None):
            s = coder.create(ADMIN, did, "/w", "ask", {"connection_id": a["id"], "model": "m"})
            run = coder.start_turn(s, "investigate")
            await asyncio.wait_for(run.task, 5)
        bot.cancel()
        self.assertEqual(peak[0], 2)
        saved = db.one("SELECT * FROM code_sessions WHERE id=?", s["id"])
        self.assertEqual(saved["status"], "idle")
        helpers = [p for p in saved["messages"][-1]["parts"] if p.get("tool") == "delegate"]
        self.assertEqual([h["status"] for h in helpers], ["done", "done"])
        self.assertEqual({h["endpoint"] for h in helpers}, {"gpu-a", "gpu-b"})   # spread over the pool
        self.assertEqual([h["steps"][0]["path"] for h in helpers], ["a.py", "b.py"])
        results = [m for m in saved["history"] if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in results], ["d0", "d1"])
        self.assertTrue(results[0]["content"].startswith("Report a from"))
        self.assertIn("delegate", json.dumps(main_rounds[0]["tools"]))


class HelperModelTest(Base):
    """The Helper model setting sends helpers to another model, and back to the session's when that one is down."""
    async def run_helper(self, mac_down=False):
        did = devices.pair(devices.create_pairing(ADMIN)["code"], "d", {"shell": "bash"})["device_id"]
        device = db.one("SELECT * FROM devices WHERE id=?", did)
        pc, mac = self.add("pc"), self.add("mac")
        self.as_user = ADMIN
        r = self.client.put("/api/settings", json={"helper_connection_id": mac["id"], "helper_model": "small"})
        self.assertEqual((r.json()["helper_connection_id"], r.json()["helper_model"]), (mac["id"], "small"))
        helper_calls, main_rounds = [], []

        async def fake_completions(client, connection, body):
            if "You are a helper" in body["messages"][0]["content"]:
                helper_calls.append((connection["name"], connection["model"]))
                if connection["name"] == "mac" and mac_down:
                    raise httpx.ConnectError("asleep")
                yield {"choices": [{"delta": {"content": f"Report from {connection['name']}"}, "finish_reason": "stop"}]}
                return
            main_rounds.append(body)
            if len(main_rounds) == 1:
                call = {"index": 0, "id": "d0", "function": {"name": "delegate", "arguments": json.dumps({"task": "look", "title": "x"})}}
                yield {"choices": [{"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]}
            else:
                yield {"choices": [{"delta": {"content": "Done."}, "finish_reason": "stop"}]}

        async def agent_loop():
            while True:
                for cmd in await devices.poll(device, [], None):
                    devices.deliver_result(device, {"id": cmd["id"], "ok": True, "output": "{}", "display": {"context": None}})

        bot = asyncio.create_task(agent_loop())
        with patch.object(providers, "_completions", fake_completions), patch.object(providers, "loaded_context", return_value=None):
            s = coder.create(ADMIN, did, "/w", "ask", {"connection_id": pc["id"], "model": "big"})
            await asyncio.wait_for(coder.start_turn(s, "investigate").task, 5)
        bot.cancel()
        saved = db.one("SELECT * FROM code_sessions WHERE id=?", s["id"])
        helper = next(p for p in saved["messages"][-1]["parts"] if p.get("tool") == "delegate")
        return helper, helper_calls, main_rounds

    async def test_helpers_use_the_chosen_model(self):
        helper, calls, main_rounds = await self.run_helper()
        self.assertEqual(calls, [("mac", "small")])
        self.assertEqual((helper["status"], helper["endpoint"]), ("done", "mac"))
        self.assertEqual(len(main_rounds), 2)

    async def test_helpers_fall_back_to_the_session_model_when_the_chosen_one_is_down(self):
        helper, calls, _ = await self.run_helper(mac_down=True)
        self.assertEqual(calls, [("mac", "small"), ("pc", "big")])
        self.assertEqual((helper["status"], helper["endpoint"]), ("done", "pc"))
        self.assertIn("Report from pc", helper["report"])

    def test_same_as_the_session_is_the_default_and_can_be_chosen_again(self):
        mac = self.add("mac")
        self.assertIsNone(self.client.get("/api/settings").json()["helper_connection_id"])
        self.client.put("/api/settings", json={"helper_connection_id": mac["id"], "helper_model": "small"})
        self.assertEqual(providers.helper_connection(ADMIN)["name"], "mac")
        r = self.client.put("/api/settings", json={"helper_connection_id": None, "helper_model": ""})
        self.assertIsNone(r.json()["helper_connection_id"])
        self.assertIsNone(providers.helper_connection(ADMIN))

class ThinkingTest(Base):
    def test_automatic_thinking_control(self):
        mode = lambda kind, url, m="auto": providers.thinking_mode({"kind": kind, "base_url": url, "reasoning_mode": m})
        self.assertEqual(mode("openai", "http://192.168.1.25:1234/v1"), "openai")       # LM Studio: reasoning_effort
        self.assertEqual(mode("llama", "http://192.168.1.204:11434/v1"), "both")        # Ollama or llama.cpp: both switches
        self.assertEqual(mode("llama", "http://ollama:11434/v1"), "both")               # a Docker service name
        self.assertEqual(mode("openai", "http://host.docker.internal:1234/v1"), "openai")
        self.assertEqual(mode("openai", "https://api.openai.com/v1"), "none")           # cloud: send nothing
        self.assertEqual(mode("openai", "http://192.168.1.25:1234/v1", "none"), "none") # "server decides" is kept

    async def test_requests_carry_the_thinking_level(self):
        sent = []

        class Response:
            status_code = 200
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}'

        class Client:
            def stream(self, method, url, json=None, **kw):
                sent.append(json); return Response()

        base = {"model": "m", "api_key": "", "max_tokens": 512, "reasoning_mode": "auto"}
        body = {"messages": [{"role": "user", "content": "x"}], "temperature": 0.5,
                "chat_template_kwargs": {"enable_thinking": False, "reasoning_effort": "off"}}
        for conn in ({"kind": "openai", "base_url": "http://192.168.1.25:1234/v1"}, {"kind": "llama", "base_url": "http://192.168.1.204:11434/v1"},
                     {"kind": "openai", "base_url": "https://api.openai.com/v1"}):
            [e async for e in providers.completions(Client(), base | conn, body)]
        self.assertEqual((sent[0].get("reasoning_effort"), "chat_template_kwargs" in sent[0]), ("none", False))
        self.assertEqual((sent[1].get("reasoning_effort"), sent[1]["chat_template_kwargs"]["enable_thinking"]), ("none", False))
        self.assertNotIn("reasoning_effort", sent[2]); self.assertNotIn("chat_template_kwargs", sent[2])

    def test_old_provider_default_connections_move_to_automatic_once(self):
        cloud = db.run("INSERT INTO model_connections(user_id,name,kind,base_url,model) VALUES(1,'c','anthropic','https://api.anthropic.com/v1','')")
        db.run("DELETE FROM server_settings WHERE key='migrated_auto_reasoning'")
        old = db.run("INSERT INTO model_connections(user_id,name,kind,base_url,model) VALUES(1,'o','openai','http://192.168.1.2:1234/v1','')")
        db.init()
        self.assertEqual(db.one("SELECT reasoning_mode FROM model_connections WHERE id=?", old)["reasoning_mode"], "auto")
        self.assertEqual(db.one("SELECT reasoning_mode FROM model_connections WHERE id=?", cloud)["reasoning_mode"], "none")
        db.update("model_connections", old, reasoning_mode="none")    # chosen later: left alone
        db.init()
        self.assertEqual(db.one("SELECT reasoning_mode FROM model_connections WHERE id=?", old)["reasoning_mode"], "none")
        self.assertTrue(self.add("auto-one")["thinking"] is False)     # API default stays "server decides"


class ChatAgentsTest(Base):
    def test_agent_count_in_the_message(self):
        ask = lambda text: agent.helpers_requested([{"role": "user", "content": text}])
        self.assertEqual(ask("Use 3 agents to compare these phones"), 3)
        self.assertEqual(ask("please use three helpers"), 3)
        self.assertEqual(ask("split the work between 2 agents"), 2)
        self.assertEqual(ask("use 50 agents"), agent.MAX_HELPERS)
        self.assertIsNone(ask("what are AI agents?"))
        self.assertEqual(agent.helpers_requested([{"role": "user", "content": [{"type": "text", "text": "use 2 agents"}]}]), 2)

    async def test_use_three_agents_runs_three_helpers_on_three_servers(self):
        first = self.add("gpu-a", shared=True, pool_name="p")
        for name in ("gpu-b", "gpu-c"):
            self.add(name, shared=True, pool_name="p")
        live, peak, parent_rounds = [0], [0], []

        async def fake_completions(client, connection, body):
            if body["messages"][0]["content"].startswith("You are a helper agent"):
                live[0] += 1; peak[0] = max(peak[0], live[0])
                await asyncio.sleep(0.05)
                live[0] -= 1
                yield {"choices": [{"delta": {"content": f"{body['messages'][1]['content'].splitlines()[-1]} done"}, "finish_reason": "stop"}]}
                return
            parent_rounds.append(body)
            if len(parent_rounds) == 1:
                calls = [{"index": i, "id": "", "function": {"name": "delegate", "arguments": json.dumps({"task": f"part {i}", "title": f"Part {i}"})}}
                         for i in range(3)]       # no ids, as some servers send them
                yield {"choices": [{"delta": {"tool_calls": calls}, "finish_reason": "tool_calls"}]}
            else:
                yield {"choices": [{"delta": {"content": "Combined."}, "finish_reason": "stop"}]}

        history = [{"role": "system", "content": agent.system_prompt({}, web=False, mcp_on=False, task_mode=False, budget=6)},
                   {"role": "user", "content": "use 3 agents to plan a trip"}]
        connection = providers.get(first["id"], USER, "m")
        with patch.object(providers, "_completions", fake_completions), patch.object(providers, "loaded_context", return_value=None), \
                patch.object(providers, "model_loaded", return_value=None):
            result = await agent.run_agent(history, settings={}, web=False, think=False, use_mcp=False, budget=6, user_id=USER,
                                           connection=connection, affinity="chat:x", helpers=True)
        self.assertEqual(result["content"], "Combined.")
        self.assertIn("call delegate 3 times", json.dumps(parent_rounds[0]["messages"][-1]))   # the nudge, on that request only
        self.assertNotIn("call delegate 3 times", json.dumps(history))
        self.assertNotIn("call delegate", json.dumps(parent_rounds[1]["messages"][-1]))
        self.assertEqual(peak[0], 3)
        agents = [st for st in result["steps"] if st["type"] == "agent"]
        self.assertEqual([a["report"] for a in agents], ["part 0 done", "part 1 done", "part 2 done"])
        self.assertEqual({a["endpoint"] for a in agents}, {"gpu-a", "gpu-b", "gpu-c"})
        self.assertFalse(any(a.get("pending") for a in agents))
        results = [m["content"] for m in history if m["role"] == "tool"]
        self.assertEqual(results, ["part 0 done", "part 1 done", "part 2 done"])
        self.assertEqual(len({m["tool_call_id"] for m in history if m["role"] == "tool"}), 3)


class DelegateBudgetTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_model_that_keeps_delegating_still_finishes(self):
        """Delegate calls count against the tool budget, so the loop can't run forever."""
        from unittest.mock import AsyncMock
        rounds, helpers = [], []

        async def fake_stream(client, connection, body, local, **kwargs):
            rounds.append([t["function"]["name"] for t in body.get("tools", [])])
            if len(rounds) > 20:
                raise AssertionError("the agent kept looping")
            if not body.get("tools"):
                yield {"choices": [{"delta": {"content": "Done"}, "finish_reason": "stop"}]}
                return
            calls = [{"index": i, "id": f"c{len(rounds)}_{i}", "function": {"name": "delegate", "arguments": json.dumps({"task": "t"})}}
                     for i in range(2)]
            yield {"choices": [{"delta": {"tool_calls": calls}, "finish_reason": "tool_calls"}]}

        async def fake_helper(step, args, *a, **k):
            helpers.append(step)
            return "report"

        history = [{"role": "system", "content": "x"}, {"role": "user", "content": "hi"}]
        with patch.object(providers, "stream", fake_stream), patch.object(agent, "_run_helper", fake_helper), \
             patch.object(providers, "model_loaded", AsyncMock(return_value=None)), \
             patch.object(providers, "loaded_context", AsyncMock(return_value=None)):
            result = await agent.run_agent(history, settings={}, web=False, think=False, use_mcp=False, budget=3,
                                           connection={"kind": "openai", "model": "m", "base_url": "http://x/v1",
                                                       "api_key": "", "reasoning_mode": "none", "max_tokens": 1024},
                                           helpers=True)
        self.assertEqual(result["content"], "Done")
        self.assertEqual(len(helpers), 3)          # the budget, not 2 per round forever
        self.assertIn("Skipped: tool budget used up.", [m["content"] for m in history if m["role"] == "tool"][3])


if __name__ == "__main__":
    unittest.main()
