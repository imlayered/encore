"""GPU sharing between buddies: pairing, away hours, approvals and the gateway's limits.

Both buddies live in one test database (users 1 and 2), and every call between "their" encores goes to the
real gateway app in-process, so pairing back and unpairing run end to end.
"""
import asyncio
import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
from fastapi.testclient import TestClient

from backend import app as mod
from backend import db, pool, providers, share
from backend.auth import current_user

A, B = 1, 2
PROMPT = "my secret prompt about project zebra"


def gateway_client(*_, **__):
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=share.gateway, client=("100.64.0.9", 1234)), timeout=30)
    client._encore_share = True
    return client


class ShareTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dbpatch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.dbpatch.start()
        db.init()
        db.run("INSERT INTO users(id,username,pw_hash,is_admin,created) VALUES(1,'herb','x',1,0)")
        db.run("INSERT INTO users(id,username,pw_hash,is_admin,created) VALUES(2,'sam','x',1,0)")
        self.as_user = A
        mod.app.dependency_overrides[current_user] = lambda: db.one("SELECT id,username,is_admin FROM users WHERE id=?", self.as_user)
        self.client = TestClient(mod.app)
        share._models_cache.clear(); share._streams.clear(); share._failed.clear()
        pool._state.clear(); pool._affinity.clear()
        self.patches = [patch.object(share, "_client", gateway_client), patch.object(share, "network", self.no_network)]
        for p in self.patches:
            p.start()
        # Each user's own GPU server.
        self.gpu = {u: db.run("INSERT INTO model_connections(user_id,name,kind,base_url,model) VALUES(?,?,?,?,'')", u, f"gpu{u}", "llama",
                              f"http://gpu{u}.test/v1") for u in (A, B)}
        self.cloud = db.run("INSERT INTO model_connections(user_id,name,kind,base_url,model) VALUES(1,'claude','anthropic','https://api.anthropic.com/v1','')")

    def tearDown(self):
        for p in self.patches:
            p.stop()
        mod.app.dependency_overrides.clear()
        self.dbpatch.stop()
        self.tmp.cleanup()

    @staticmethod
    async def no_network():
        return {"state": "none"}

    def put(self, user, **changes):
        self.as_user = user
        r = self.client.put("/api/share/settings", json=changes)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    async def paired(self, both=True):
        self.put(A, enabled=True, url="http://a-share.test", connections=[self.gpu[A], self.cloud], any_time=True)
        if both:
            self.put(B, enabled=True, url="http://b-share.test", connections=[self.gpu[B]], any_time=True)
        invite = share.make_invite(A, "http://a-share.test")["invite"]
        connection = await share.pair(B, invite, "http://b-share.test" if both else None)
        await asyncio.sleep(0.05)        # A pairs back in the background
        return connection | {"api_key": providers.provider_keys.decrypt(connection["key_cipher"])}

    async def gateway(self, method, path, key=None, body=None):
        async with gateway_client() as client:
            return await client.request(method, "http://a-share.test" + path, json=body,
                                        headers={"Authorization": f"Bearer {key}"} if key else {})

    def fake_upstream(self, seen):
        async def fake(client, connection, body):
            seen.append((connection["name"], connection["model"], body))
            yield {"choices": [{"delta": {"content": "hi from the GPU"}, "finish_reason": "stop"}]}
            yield {"choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 3}}
        return patch.object(providers, "_completions", fake)

    def models(self, owner_models):
        async def fake(user_id):
            return owner_models.get(user_id, {})
        return patch.object(share, "shared_models", fake)

    # ----------------------------------------------------------------------------------------- pairing
    async def test_pairing_adds_each_others_gpus_and_only_lendable_connections_are_shared(self):
        connection = await self.paired()
        self.assertEqual(share.load(A)["connections"], [self.gpu[A]])      # never a Claude API key
        self.assertEqual((connection["user_id"], connection["name"], connection["base_url"]), (B, "herb's GPU", "http://a-share.test/v1"))
        self.assertTrue(connection["api_key"].startswith("ebk_"))
        self.assertNotIn(connection["api_key"], json.dumps(db.all("SELECT * FROM share_buddies")))   # kept hashed by the owner
        back = db.one("SELECT * FROM model_connections WHERE user_id=? AND buddy_peer<>''", A)
        self.assertEqual(back["name"], "sam's GPU")                          # B shares too, so A got theirs
        overview = await share.overview(A)
        self.assertEqual([(b["name"], "theirs_on_mine" in b, "mine_on_theirs" in b) for b in overview["buddies"]], [("sam", True, True)])
        self.assertNotIn(back["id"], [c["id"] for c in overview["connections"]])   # a buddy's GPU can't be lent on

    async def test_an_invite_works_once(self):
        self.put(A, enabled=True, url="http://a-share.test", any_time=True)
        invite = share.make_invite(A, "http://a-share.test")["invite"]
        await share.pair(B, invite, None)
        with self.assertRaisesRegex(share.ShareError, "used up"):
            await share.pair(B, invite, None)
        with self.assertRaisesRegex(share.ShareError, "isn't an encore buddy invite"):
            share.read_invite("hello")

    async def test_removing_a_buddy_unpairs_both_sides(self):
        await self.paired()
        await share.remove(B, share.load(A)["peer"])
        self.assertIsNone(db.one("SELECT * FROM model_connections WHERE buddy_peer<>''"))
        self.assertIsNone(db.one("SELECT * FROM share_buddies"))

    # ---------------------------------------------------------------------------------------- requests
    async def test_requests_wait_for_approval_then_stream_without_keeping_the_prompt(self):
        connection = await self.paired(both=False)
        seen = []
        body = {"model": "qwen4", "stream": True, "messages": [{"role": "user", "content": PROMPT, "_secret": 1}],
                "max_tokens": 99999, "temperature": 0.3, "chat_template_kwargs": {"reasoning_effort": "high"}, "n_probs": 5}
        with self.fake_upstream(seen), self.models({A: {"qwen4": self.gpu[A]}}):
            call = asyncio.create_task(self.gateway("POST", "/v1/chat/completions", connection["api_key"], body))
            for _ in range(50):
                await asyncio.sleep(0.02)
                if share.pending_requests(A):
                    break
            [req] = share.pending_requests(A)
            self.assertEqual((req["buddy"], req["status"]), ("sam", "pending"))
            self.as_user = A
            self.assertEqual(self.client.get("/api/health").json()["share_pending"], 1)
            share.decide(A, req["id"], True)
            response = await asyncio.wait_for(call, 10)
        self.assertEqual(response.status_code, 200)
        self.assertIn("hi from the GPU", response.text)
        self.assertTrue(response.text.rstrip().endswith("data: [DONE]"))
        name, model, sent = seen[0]
        self.assertEqual((name, model), ("gpu1", "qwen4"))
        self.assertEqual(sent["messages"], [{"role": "user", "content": PROMPT}])          # unknown fields dropped
        self.assertNotIn("max_tokens", sent)                                                 # the owner's limit applies
        self.assertEqual(sent["chat_template_kwargs"]["reasoning_effort"], "high")
        buddy = db.one("SELECT * FROM share_buddies")
        self.assertEqual((buddy["prompt_tokens"], buddy["completion_tokens"]), (11, 3))
        dump = Path(self.tmp.name, "test.db").read_bytes() + b"".join(Path(self.tmp.name).glob("*-wal") and [p.read_bytes() for p in Path(self.tmp.name).glob("*-wal")])
        self.assertNotIn(b"project zebra", dump)                                              # nothing of the prompt is kept
        # The approval lasts: the next request goes straight through.
        with self.fake_upstream(seen), self.models({A: {"qwen4": self.gpu[A]}}):
            again = await self.gateway("POST", "/v1/chat/completions", connection["api_key"], body)
        self.assertIn("hi from the GPU", again.text)
        self.assertEqual(share.pending_requests(A), [])

    async def test_denied_requests_end_with_an_error_the_borrower_sees(self):
        connection = await self.paired(both=False)
        body = {"model": "qwen4", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
        with self.fake_upstream([]), self.models({A: {"qwen4": self.gpu[A]}}):
            call = asyncio.create_task(self.gateway("POST", "/v1/chat/completions", connection["api_key"], body))
            for _ in range(50):
                await asyncio.sleep(0.02)
                if share.pending_requests(A):
                    break
            share.decide(A, share.pending_requests(A)[0]["id"], False)
            response = await asyncio.wait_for(call, 10)
        self.assertIn("denied", response.text)
        self.assertNotIn("hi from the GPU", response.text)

    async def test_unanswered_requests_approve_themselves(self):
        connection = await self.paired(both=False)
        r = await self.gateway("POST", "/share/v1/requests", connection["api_key"], {"hours": 3})
        self.assertEqual(r.json()["pending"]["hours"], 3)
        db.run("UPDATE share_requests SET decide_by=?", time.time() - 1)
        status = (await self.gateway("GET", "/share/v1/status", connection["api_key"])).json()
        self.assertIsNone(status["pending"])
        self.assertEqual(status["lease"]["decided_by"], "auto")
        self.assertIsNone(status["lease"]["expires"])                       # it lasts until the owner ends it

    async def test_an_approval_lasts_until_the_owner_ends_it(self):
        connection = await self.paired(both=False)
        self.put(A, away=self.hours_from_now(0))                              # approved during away hours...
        status = (await self.gateway("POST", "/share/v1/requests", connection["api_key"], {"hours": 1})).json()
        lease = share.decide(A, status["pending"]["id"], True)
        self.put(A, away=self.hours_from_now(5))                              # ...still works once they're over
        with patch.object(share.time, "time", return_value=time.time() + 30 * 86400):     # and a month later
            status = (await self.gateway("GET", "/share/v1/status", connection["api_key"])).json()
        self.assertEqual(status["lease"]["id"], lease["id"])
        share.end_lease(A, lease["id"])                                       # until the owner ends it
        status = (await self.gateway("GET", "/share/v1/status", connection["api_key"])).json()
        self.assertIsNone(status["lease"])
        # Approvals from before this change still end at their time.
        db.run("UPDATE share_requests SET expires=? WHERE id=?", time.time() + 60, lease["id"])
        self.assertEqual((await self.gateway("GET", "/share/v1/status", connection["api_key"])).json()["lease"]["id"], lease["id"])
        db.run("UPDATE share_requests SET expires=? WHERE id=?", time.time() - 1, lease["id"])
        self.assertIsNone((await self.gateway("GET", "/share/v1/status", connection["api_key"])).json()["lease"])

    async def test_notification_buttons_answer_with_their_one_time_token(self):
        connection = await self.paired(both=False)
        sent = []
        async def fake_send(config, title, body, task_id=None, *, click_path=None, actions=None):
            sent.append(actions)
        db.run("INSERT INTO notification_channels(user_id,data) VALUES(?,?)", A, {"enabled": True, "topic": "t", "base_url": "http://nas:8080"})
        with patch.object(share.notifications, "send_devices", fake_send):
            await self.gateway("POST", "/share/v1/requests", connection["api_key"], {})
            await asyncio.sleep(0.05)
        approve = sent[0][0]["url"]
        self.assertTrue(approve.startswith("http://nas:8080/api/share/requests/"))
        path = approve.removeprefix("http://nas:8080")
        self.assertEqual(self.client.post(path.replace("token=", "token=x")).status_code, 404)
        mod.app.dependency_overrides.clear()                                 # works without a login
        self.assertEqual(self.client.post(path).json()["status"], "approved")
        self.assertEqual(self.client.post(path).status_code, 409)            # once

    # ----------------------------------------------------------------------------------- away hours
    def test_away_hours_cross_midnight_and_skip_days(self):
        data = {"away": {"start": "22:00", "end": "08:00", "days": [0, 1, 2, 3, 4]}}
        tz = ZoneInfo("Europe/London")
        monday_night = datetime(2026, 12, 7, 23, 0, tzinfo=tz)
        tuesday_morning = datetime(2026, 12, 8, 7, 59, tzinfo=tz)
        tuesday_noon = datetime(2026, 12, 8, 12, 0, tzinfo=tz)
        saturday_night = datetime(2026, 12, 12, 23, 0, tzinfo=tz)
        self.assertTrue(share.window(data, monday_night)["open"])
        self.assertEqual(share.window(data, monday_night)["closes"], datetime(2026, 12, 8, 8, 0, tzinfo=tz).timestamp())
        self.assertTrue(share.window(data, tuesday_morning)["open"])
        self.assertFalse(share.window(data, tuesday_noon)["open"])
        self.assertEqual(share.window(data, tuesday_noon)["opens"], datetime(2026, 12, 8, 22, 0, tzinfo=tz).timestamp())
        self.assertFalse(share.window(data, saturday_night)["open"])
        self.assertEqual(share.describe_hours(data), "22:00–08:00, Mon–Fri")
        self.assertTrue(share.window({"away": None})["open"])

    def test_several_sets_of_hours_weekdays_and_weekends(self):
        data = {"away": [{"start": "08:00", "end": "16:00", "days": [0, 1, 2, 3, 4]}, {"start": "12:00", "end": "20:00", "days": [5, 6]}]}
        tz = ZoneInfo("America/Los_Angeles")
        at = lambda d, h, m=0: datetime(2026, 12, d, h, m, tzinfo=tz)          # Dec 7 2026 is a Monday
        self.assertTrue(share.window(data, at(7, 9))["open"])
        self.assertEqual(share.window(data, at(7, 9))["closes"], at(7, 16).timestamp())
        self.assertFalse(share.window(data, at(12, 9))["open"])                 # Saturday morning
        self.assertEqual(share.window(data, at(12, 9))["opens"], at(12, 12).timestamp())
        self.assertTrue(share.window(data, at(13, 19, 59))["open"])             # Sunday evening
        self.assertEqual(share.window(data, at(13, 21))["opens"], at(14, 8).timestamp())   # then Monday 08:00
        self.assertEqual(share.describe_hours(data), "08:00–16:00, Mon–Fri; 12:00–20:00, weekends")
        # Back-to-back hours count as one stretch, so an approval runs through both.
        chained = {"away": [{"start": "18:00", "end": "22:00", "days": [0]}, {"start": "22:00", "end": "02:00", "days": [0]}]}
        self.assertEqual(share.window(chained, at(7, 19))["closes"], at(8, 2).timestamp())

    def test_hours_are_saved_as_a_list_and_checked(self):
        two = [{"start": "08:00", "end": "16:00", "days": [0, 1, 2, 3, 4]}, {"start": "12:00", "end": "20:00", "days": [5, 6]}]
        self.assertEqual(self.put(A, away=two)["settings"]["away"], two)
        self.as_user = A
        bad = self.client.put("/api/share/settings", json={"away": [{"start": "08:00", "end": "16:00", "days": []}]})
        self.assertEqual(bad.status_code, 400)
        self.assertIsNone(self.put(A, any_time=True)["settings"]["away"])
        db.run("UPDATE share_settings SET data=? WHERE user_id=?", {**share.load(A), "away": two[0]}, A)   # saved before lists
        self.assertEqual(share.windows(share.load(A)), [two[0]])

    def hours_from_now(self, offset):
        start = (datetime.now().astimezone().hour + offset) % 24
        return [{"start": f"{start:02d}:00", "end": f"{(start + 1) % 24:02d}:00", "days": list(range(7))}]

    async def test_requests_outside_away_hours_wait_for_the_owner(self):
        connection = await self.paired(both=False)
        self.put(A, away=self.hours_from_now(2))                                  # away hours are later today
        status = (await self.gateway("POST", "/share/v1/requests", connection["api_key"], {"hours": 5})).json()
        self.assertFalse(status["open"])
        self.assertIsNone(status["auto_seconds"])
        self.assertIsNone(status["pending"]["decide_by"])                          # no auto-approval
        req = share.decide(A, status["pending"]["id"], True)
        self.assertIsNone(req["expires"])                                          # lasts until the owner ends it
        self.put(A, enabled=False)
        r = await self.gateway("POST", "/share/v1/requests", connection["api_key"], {})
        self.assertEqual((r.status_code, "paused" in r.json()["detail"]), (503, True))

    async def test_outside_away_hours_can_have_their_own_longer_wait(self):
        connection = await self.paired(both=False)
        self.put(A, away=self.hours_from_now(2), outside_seconds=900)
        status = (await self.gateway("POST", "/share/v1/requests", connection["api_key"], {})).json()
        self.assertEqual(status["auto_seconds"], 900)
        self.assertAlmostEqual(status["pending"]["decide_by"], time.time() + 900, delta=5)

    async def test_during_away_hours_requests_approve_themselves_after_30_seconds_by_default(self):
        connection = await self.paired(both=False)
        self.put(A, away=self.hours_from_now(0))
        status = (await self.gateway("POST", "/share/v1/requests", connection["api_key"], {})).json()
        self.assertTrue(status["open"])
        self.assertEqual(status["auto_seconds"], 30)
        self.assertAlmostEqual(status["pending"]["decide_by"], time.time() + 30, delta=5)

    async def test_a_request_from_before_away_hours_gets_the_quick_wait_once_they_begin(self):
        connection = await self.paired(both=False)
        self.put(A, away=self.hours_from_now(2))
        status = (await self.gateway("POST", "/share/v1/requests", connection["api_key"], {})).json()
        self.assertIsNone(status["pending"]["decide_by"])
        self.put(A, away=self.hours_from_now(0), auto_seconds=10)                 # (as if the clock reached them)
        status = (await self.gateway("GET", "/share/v1/status", connection["api_key"])).json()
        self.assertAlmostEqual(status["pending"]["decide_by"], time.time() + 10, delta=5)

    async def test_a_chat_waits_out_the_auto_approval_then_streams(self):
        connection = await self.paired(both=False)
        self.put(A, auto_seconds=1)
        body = {"model": "qwen4", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
        started = time.monotonic()
        with self.fake_upstream([]), self.models({A: {"qwen4": self.gpu[A]}}):
            response = await self.gateway("POST", "/v1/chat/completions", connection["api_key"], body)
        self.assertIn("hi from the GPU", response.text)
        self.assertLess(time.monotonic() - started, 3)                            # woke when it was due, not on the next 10 s tick
        self.assertEqual(db.one("SELECT decided_by FROM share_requests")["decided_by"], "auto")

    # ------------------------------------------------------------------- away from the computer
    def computer(self, **reading):
        """User A's watched computer, answering every presence check with `reading`."""
        device = db.run("INSERT INTO devices(user_id,name,token_hash,info,created) VALUES(1,'pc','h','{}',0)")
        share._presence.clear(); share._presence_tasks.clear(); share._held.clear()
        self.reading = {"idle_seconds": 0, "locked": False, "cpu": 5, "gpu": 3, "disk": 1, **reading}
        self.asked = 0

        async def call(device_id, tool, args, **kw):
            self.assertEqual((device_id, tool), (device, "_presence"))
            self.asked += 1
            return {"ok": True, "output": "", "display": dict(self.reading)}
        p = patch.object(share.devices, "call", call)
        p.start(); self.patches.append(p)
        return device

    async def ask(self, connection):
        return (await self.gateway("POST", "/share/v1/requests", connection["api_key"], {})).json()

    async def test_without_away_hours_requests_approve_themselves_only_once_you_left_the_computer(self):
        connection = await self.paired(both=False)
        self.put(A, watch_device=self.computer(idle_seconds=30), idle_minutes=10)
        status = await self.ask(connection)
        self.assertEqual(self.asked, 1)                                   # checked before answering
        self.assertFalse(status["open"])
        self.assertIsNone(status["pending"]["decide_by"])                 # you're at the computer: it waits for you
        self.reading["idle_seconds"] = 11 * 60
        share._presence[A]["at"] -= share.PRESENCE_TTL + 1               # the next look asks again
        await self.gateway("GET", "/share/v1/status", connection["api_key"])
        await asyncio.sleep(0.05)
        status = (await self.gateway("GET", "/share/v1/status", connection["api_key"])).json()
        self.assertTrue(status["open"])
        self.assertAlmostEqual(status["pending"]["decide_by"], time.time() + 30, delta=5)

    async def test_a_locked_screen_counts_as_away(self):
        connection = await self.paired(both=False)
        self.put(A, watch_device=self.computer(idle_seconds=3, locked=True))
        self.assertEqual((await self.ask(connection))["auto_seconds"], 30)

    async def test_being_at_the_computer_doesnt_close_away_hours(self):
        connection = await self.paired(both=False)
        self.put(A, away=self.hours_from_now(0), watch_device=self.computer(idle_seconds=0))
        self.assertEqual((await self.ask(connection))["auto_seconds"], 30)

    async def test_idle_outside_away_hours_counts_as_away(self):
        connection = await self.paired(both=False)
        self.put(A, away=self.hours_from_now(2), watch_device=self.computer(idle_seconds=3600), idle_minutes=15)
        self.assertEqual((await self.ask(connection))["auto_seconds"], 30)

    async def test_a_busy_computer_holds_the_automatic_approval(self):
        connection = await self.paired(both=False)
        self.put(A, watch_device=self.computer(idle_seconds=3600, gpu=92), busy_percent=50)
        status = await self.ask(connection)
        db.run("UPDATE share_requests SET decide_by=?", time.time() - 1)
        status = (await self.gateway("GET", "/share/v1/status", connection["api_key"])).json()
        self.assertIsNotNone(status["pending"])                           # not approved...
        self.assertAlmostEqual(status["pending"]["decide_by"], time.time() + share.BUSY_RETRY, delta=5)
        self.as_user = A
        held = self.client.get("/api/share/requests").json()
        self.assertEqual(held[0]["held"], "Your computer is busy (GPU 92%)")
        self.reading["gpu"] = 4                                            # ...until it calms down
        share._presence[A]["at"] -= share.PRESENCE_TTL + 1
        await self.gateway("GET", "/share/v1/status", connection["api_key"])
        await asyncio.sleep(0.05)
        db.run("UPDATE share_requests SET decide_by=?", time.time() - 1)  # (as if the minute went by)
        status = (await self.gateway("GET", "/share/v1/status", connection["api_key"])).json()
        self.assertIsNone(status["pending"])
        self.assertEqual(status["lease"]["decided_by"], "auto")

    async def test_an_offline_computer_doesnt_block_away_hours(self):
        connection = await self.paired(both=False)
        device = db.run("INSERT INTO devices(user_id,name,token_hash,info,created) VALUES(1,'pc','h','{}',0)")
        share._presence.clear(); share._presence_tasks.clear()
        self.put(A, away=self.hours_from_now(0), watch_device=device)     # no agent running: the check fails
        await self.ask(connection)
        self.assertIn("error", share._presence[A])
        db.run("UPDATE share_requests SET decide_by=?", time.time() - 1)
        status = (await self.gateway("GET", "/share/v1/status", connection["api_key"])).json()
        self.assertEqual(status["lease"]["decided_by"], "auto")

    def test_only_your_own_devices_can_be_watched(self):
        other = db.run("INSERT INTO devices(user_id,name,token_hash,info,created) VALUES(2,'theirs','h2','{}',0)")
        self.as_user = A
        r = self.client.put("/api/share/settings", json={"watch_device": other})
        self.assertEqual(r.status_code, 400)
        mine = db.run("INSERT INTO devices(user_id,name,token_hash,info,created) VALUES(1,'pc','h3','{}',0)")
        self.assertEqual(self.put(A, watch_device=mine)["settings"]["watch_device"], mine)
        self.assertIsNone(self.put(A, watch_device=0)["settings"]["watch_device"])

    def test_old_minute_settings_carry_over(self):
        db.run("INSERT INTO share_settings(user_id,data) VALUES(?,?)", A, {"auto_minutes": 5, "peer": "p" * 20})
        db.run("INSERT INTO share_settings(user_id,data) VALUES(?,?)", B, {"auto_minutes": 10, "peer": "q" * 20})
        self.assertEqual((share.load(A)["auto_seconds"], share.load(B)["auto_seconds"]), (300, 30))
        self.assertNotIn("auto_minutes", share.load(A))

    # ------------------------------------------------------------------------------------------ gateway
    async def test_gateway_only_serves_the_chat_api_to_known_keys(self):
        connection = await self.paired(both=False)
        self.assertEqual((await self.gateway("GET", "/v1/models")).status_code, 401)
        self.assertEqual((await self.gateway("GET", "/v1/models", "ebk_wrong")).status_code, 401)
        for path in ("/api/chats", "/api/settings", "/api/share", "/", "/api/devices"):
            self.assertEqual((await self.gateway("GET", path, connection["api_key"])).status_code, 404, path)
        with self.models({A: {"qwen4": self.gpu[A]}}):
            listed = (await self.gateway("GET", "/v1/models", connection["api_key"])).json()
            self.assertEqual([m["id"] for m in listed["data"]], ["qwen4"])
            r = await self.gateway("POST", "/v1/chat/completions", connection["api_key"], {"model": "gpt-5", "stream": True, "messages": [{"role": "user", "content": "x"}]})
            self.assertEqual(r.status_code, 404)
            r = await self.gateway("POST", "/v1/chat/completions", connection["api_key"], {"model": "qwen4", "messages": [{"role": "user", "content": "x"}]})
            self.assertEqual(r.status_code, 400)
        for _ in range(share.FAILED_AUTH_LIMIT):
            await self.gateway("GET", "/v1/models", "ebk_guess")
        self.assertEqual((await self.gateway("GET", "/v1/models", connection["api_key"])).status_code, 429)

    async def test_the_borrower_reaches_the_buddy_through_the_sharing_proxy(self):
        connection = await self.paired(both=False)
        self.assertEqual(providers.thinking_mode(connection), "llama")
        with patch.dict("os.environ", {"ENCORE_SHARE_PROXY": "http://encore-share:1055"}):
            with patch.object(httpx, "AsyncClient", wraps=httpx.AsyncClient) as made:
                providers.client_for(connection)
                providers.client_for({"base_url": "http://gpu1.test/v1"})
        self.assertEqual([c.kwargs.get("proxy") for c in made.call_args_list], ["http://encore-share:1055", None])
        self.as_user = B
        r = self.client.put(f"/api/model-connections/{connection['id']}", json={
            "name": "x", "kind": "llama", "base_url": connection["base_url"], "shared": True})
        self.assertEqual(r.status_code, 400)                                     # can't pass a buddy's GPU to everyone
