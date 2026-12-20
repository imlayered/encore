"""GPU time and energy per request, and keeping prompts reusable by the model server's cache."""
import asyncio
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from backend import agent, clock, db, power, providers, usage


class _Db(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = patch.object(db, "DB_PATH", Path(self.tmp.name) / "app.db")
        self.db_path.start()
        db.init()
        db.run("INSERT INTO users(id,username,pw_hash,is_admin,created) VALUES(1,'a','x',1,0)")

    def tearDown(self):
        self.db_path.stop()
        self.tmp.cleanup()

    def set_power(self, **settings):
        db.run("INSERT INTO user_settings(user_id,data) VALUES(1,?) ON CONFLICT(user_id) DO UPDATE SET data=excluded.data",
               {"power": {**power.defaults(), **settings}})


class MeterTest(_Db):
    def test_requests_running_together_share_the_gpu(self):
        async def main():
            readings = {"host": 300.0}

            async def read(source):
                power._watts[source], power._read_at[source] = readings[source], time.time()
                return readings[source]
            with patch.object(power, "_read", read), patch.object(power, "_host_readable", return_value=True), \
                    patch.object(power, "_measured_devices", return_value=frozenset()), patch.object(power, "SAMPLE_SECONDS", 0.05):
                async with power.measure(True) as one:
                    async with power.measure(True) as two:
                        await asyncio.sleep(0.5)
                        both = two()
                    await asyncio.sleep(0.5)
                    alone = one()
                async with power.measure(False) as cloud:
                    pass
            return both, alone, cloud()
        both, alone, cloud = asyncio.run(main())
        # 300 W for 0.5 s shared by two, then 0.5 s alone: about 300*0.25/3600 and 300*0.75/3600 Wh.
        self.assertAlmostEqual(both["energy"]["host"], 300 * 0.25 / 3600, delta=0.012)
        self.assertAlmostEqual(alone["energy"]["host"], 300 * 0.75 / 3600, delta=0.012)
        self.assertTrue(alone["local"])
        self.assertEqual(cloud, {"seconds": cloud["seconds"], "local": False})     # a cloud API isn't metered

    def test_each_user_is_charged_from_their_own_source(self):
        info = {"seconds": 36, "local": True, "energy": {"host": 1.5, "device:7": 2.5}}
        self.set_power(source="host")
        self.assertEqual(power.energy_for(1, info), 1.5)
        self.set_power(source="fixed", watts=200)
        self.assertEqual(power.energy_for(1, info), 2.0)          # 200 W for 36 s
        self.set_power(source="off")
        self.assertIsNone(power.energy_for(1, info))
        self.set_power(source="host")
        self.assertIsNone(power.energy_for(1, {**info, "local": False}))

    def test_usage_keeps_time_energy_and_cached_tokens(self):
        self.set_power(source="fixed", watts=100)
        usage.record(1, "chat", {"prompt_tokens": 1000, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 960},
                                 "_encore": {"seconds": 72, "local": True}})
        row = db.one("SELECT cached_tokens,seconds,energy_wh,local FROM usage_events")
        self.assertEqual((row["cached_tokens"], row["seconds"], row["energy_wh"], row["local"]), (960, 72, 2.0, 1))

    def test_settings_are_checked(self):
        with self.assertRaises(ValueError):
            power.clean_settings({"source": "fixed"}, 1)               # no watts
        with self.assertRaises(ValueError):
            power.clean_settings({"source": "device", "device": 99}, 1)   # not their computer
        out = power.clean_settings({"source": "auto", "price_kwh": "0.3", "currency": "€"}, 1)
        self.assertEqual((out["price_kwh"], out["currency"]), (0.3, "€"))

    def test_only_local_models_are_metered(self):
        self.assertTrue(providers._metered(None))
        self.assertTrue(providers._metered({"base_url": "http://192.168.1.20:8080/v1"}))
        self.assertFalse(providers._metered({"base_url": "https://api.example.com/v1"}))
        self.assertFalse(providers._metered({"base_url": "http://100.64.0.2:8080/v1", "buddy_peer": "x"}))


class StampTest(unittest.TestCase):
    def test_each_request_only_adds_to_the_last(self):
        # Hybrid models (a running state, as in Qwen's) reuse nothing of a prompt that changed partway: the
        # older messages must come out exactly as they did in the last request.
        t1 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc).timestamp()
        t2 = datetime(2026, 12, 19, 9, 5, tzinfo=timezone.utc).timestamp()
        turn1 = [{"role": "user", "content": "hi", "_sent": t1}]
        turn2 = turn1 + [{"role": "assistant", "content": "hello"}, {"role": "user", "content": "more", "_sent": t2}]
        first, second = agent.with_clock(turn1, "UTC"), agent.with_clock(turn2, "UTC")
        self.assertEqual(second[0], first[0])
        self.assertIn("09:00", second[0]["content"])
        self.assertIn("09:05", second[2]["content"])

    def test_saved_messages_carry_their_time(self):
        self.assertEqual(agent.replay({"role": "user", "content": "x", "sent": 5}), [{"role": "user", "content": "x", "_sent": 5}])
        self.assertEqual(agent.replay({"role": "assistant", "content": "y", "sent": 5}), [{"role": "assistant", "content": "y"}])


class WarmTest(unittest.IsolatedAsyncioTestCase):
    async def test_warm_up_sends_the_reply_request_without_the_new_message(self):
        sent = []

        async def stream(client, connection, body, local, **kwargs):
            sent.append((connection, body))
            yield {"choices": [], "usage": {"prompt_tokens": 900, "completion_tokens": 1, "prompt_tokens_details": {"cached_tokens": 0},
                                            "_encore": {"seconds": 1, "local": True}}}
        recorded = []
        history = [{"role": "system", "content": "sys"}, {"role": "user", "content": "q", "_sent": 1.0}, {"role": "assistant", "content": "a"}]
        with patch.object(agent.providers, "stream", stream), patch.object(agent.usage, "record", lambda *a: recorded.append(a)):
            result = await agent.run_agent(history, settings={}, web=False, think=False, use_mcp=False, budget=6,
                                           connection={"model": "m", "max_tokens": 4096, "kind": "openai", "base_url": "http://localhost:1/v1"},
                                           user_id=1, warm=True, helpers=True)
        connection, body = sent[0]
        self.assertEqual(result, {"warmed": True, "prompt_tokens": 900, "cached_tokens": 0})
        self.assertEqual(connection["max_tokens"], 1)
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user", "assistant"])
        self.assertEqual(recorded[0][1], "warmup")
        self.assertEqual((recorded[0][2]["prompt_tokens"], recorded[0][2]["completion_tokens"]), (0, 0))   # not counted twice

    def test_cloud_models_are_never_warmed(self):
        from backend import app as mod
        self.assertEqual(mod._warm_skip({"kind": "openai", "base_url": "https://api.example.com/v1"}, "chat:x", "v"), "not a local model")
        self.assertIsNone(mod._warm_skip({"kind": "llama", "base_url": "http://127.0.0.1:8080/v1"}, "chat:y", "v"))
        mod._warmed["chat:y"] = (time.time(), "v")
        try:
            self.assertEqual(mod._warm_skip({"kind": "llama", "base_url": "http://127.0.0.1:8080/v1"}, "chat:y", "v"), "warmed recently")
        finally:
            mod._warmed.pop("chat:y", None)


if __name__ == "__main__":
    unittest.main()
