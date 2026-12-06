import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient
from backend import db
from backend.model_manager import ModelManager, ModelUnavailable
from backend import app as mod
from backend.auth import current_user,admin_user

class ModelLifecycleTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.dbpatch=patch.object(db,'DB_PATH',Path(self.tmp.name)/'test.db');self.dbpatch.start();db.init()
        self.manager=ModelManager()
        async def load(): self.manager.state='ready'
        async def stop(): self.manager.state='unloaded'
        self.load=AsyncMock(side_effect=load);self.stop=AsyncMock(side_effect=stop)
        self.patches=[patch.object(self.manager,'_ensure_ready',self.load),patch.object(self.manager,'_stop',self.stop)]
        for p in self.patches:p.start()
    def tearDown(self):
        for p in self.patches:p.stop()
        self.dbpatch.stop();self.tmp.cleanup();mod.app.dependency_overrides.clear()
    async def test_scheduled_task_temporarily_loads_and_unloads(self):
        await self.manager.set_loaded(False)
        self.stop.reset_mock()
        with self.assertRaises(ModelUnavailable):
            async with self.manager.lease():pass
        self.load.assert_not_awaited()
        async with self.manager.lease(scheduled=True):
            self.assertEqual(self.manager.state,'ready')
            self.assertFalse(self.manager.desired_loaded)
        self.assertEqual(self.manager.state,'unloaded');self.assertEqual(self.manager.leases,0)
        self.stop.assert_awaited_once()
    async def test_unload_refuses_active_work(self):
        async with self.manager.lease():
            with self.assertRaises(ModelUnavailable):await self.manager.set_loaded(False)
        self.assertTrue(self.manager.desired_loaded)
    async def test_failure_and_cancellation_release_temporary_model(self):
        self.manager.desired_loaded=False
        with self.assertRaises(RuntimeError):
            async with self.manager.lease(scheduled=True):raise RuntimeError('failed')
        self.assertEqual(self.manager.state,'unloaded')
        with self.assertRaises(asyncio.CancelledError):
            async with self.manager.lease(scheduled=True):raise asyncio.CancelledError()
        self.assertEqual(self.manager.leases,0);self.assertEqual(self.manager.state,'unloaded')
    async def test_shared_temporary_leases_unload_only_after_last_release(self):
        self.manager.desired_loaded=False
        async with self.manager.lease(scheduled=True):
            async with self.manager.lease(scheduled=True):self.assertEqual(self.manager.leases,2)
            self.stop.assert_not_awaited()
        self.stop.assert_awaited_once()
    async def test_manual_enable_during_scheduled_work_keeps_model_loaded(self):
        self.manager.desired_loaded=False
        async with self.manager.lease(scheduled=True):await self.manager.set_loaded(True)
        self.assertTrue(self.manager.desired_loaded);self.stop.assert_not_awaited()
    async def test_unloaded_preference_survives_restart(self):
        await self.manager.set_loaded(False)
        other=ModelManager()
        with patch.object(other,'_find_process',return_value=None),patch.object(other,'_stop',AsyncMock()) as stop:
            await other.start();self.assertFalse(other.desired_loaded);self.assertIsNone(other._operation);stop.assert_awaited_once()
    async def test_model_controls_require_admin(self):
        mod.app.dependency_overrides[current_user]=lambda:{'id':2,'is_admin':False}
        with patch.object(mod.auth,'current_user',return_value={'id':2,'is_admin':False}), patch.object(mod.model_manager,'set_loaded',AsyncMock()) as change:
            r=TestClient(mod.app).post('/api/model',json={'loaded':False})
            self.assertEqual(r.status_code,403);change.assert_not_awaited()
        mod.app.dependency_overrides[admin_user]=lambda:{'id':1,'is_admin':True}
        with patch.object(mod.model_manager,'set_loaded',AsyncMock(return_value={'state':'unloaded'})) as change:
            r=TestClient(mod.app).post('/api/model',json={'loaded':False})
            self.assertEqual(r.status_code,200);change.assert_awaited_once_with(False)

if __name__=='__main__':unittest.main()
