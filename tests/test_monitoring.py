import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend import app as mod, db, monitoring

TOKEN = {"Authorization": "Bearer secret"}


class MonitoringTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for change in (patch.object(db, "DB_PATH", Path(folder.name) / "data" / "app.db"),
                       patch.dict(os.environ, {"ENCORE_MONITORING_TOKEN": "secret"}),
                       patch.object(monitoring.mcp, "conns", {})):
            change.start()
            self.addCleanup(change.stop)
        db.init()
        self.user = db.run("INSERT INTO users(username,pw_hash,created) VALUES('private-name','x',?)", time.time())
        self.client = TestClient(mod.app)

    def add_task(self, status, finished=None):
        db.run("INSERT INTO tasks(user_id,title,prompt,status,created,finished) VALUES(?,'private-title','private-prompt',?,?,?)",
               self.user, status, time.time(), finished)

    def read(self):
        response = self.client.get("/api/monitoring", headers=TOKEN)
        self.assertEqual(response.status_code, 200)
        return response

    def test_off_without_a_token(self):
        with patch.dict(os.environ, {"ENCORE_MONITORING_TOKEN": ""}):
            self.assertEqual(self.client.get("/api/monitoring", headers={"Authorization": "Bearer "}).status_code, 404)

    def test_rejects_missing_and_wrong_tokens(self):
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic secret"}):
            self.assertEqual(self.client.get("/api/monitoring", headers=headers).status_code, 401)

    def test_empty_server_is_ok(self):
        self.assertEqual(self.read().json()["status"], "ok")

    def test_counts_only_recent_tasks_and_shows_no_content(self):
        self.add_task("error", time.time() - 2 * monitoring.DAY)
        self.add_task("done", time.time())
        self.add_task("running")
        response = self.read()
        data = response.json()
        self.assertEqual((data["status"], data["tasks_done_24h"], data["tasks_failed_24h"], data["tasks_running"]), ("busy", 1, 0, 1))
        self.assertNotIn("private", response.text)

    def test_failed_task_is_a_problem(self):
        self.add_task("error", time.time())
        self.assertEqual(self.read().json()["status"], "problem")

    def test_disconnected_connector_is_a_problem(self):
        with patch.object(monitoring.mcp, "conns", {1: SimpleNamespace(status="connected"), 2: SimpleNamespace(status="error")}):
            data = self.read().json()
        self.assertEqual((data["status"], data["connectors_connected"], data["connectors"]), ("problem", 1, 2))


if __name__ == "__main__":
    unittest.main()
