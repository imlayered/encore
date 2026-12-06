import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient
from backend import db, notifications
from backend import app as mod
from backend.auth import current_user

class DeviceNotificationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.dbpatch=patch.object(db,'DB_PATH',Path(self.tmp.name)/'test.db');self.dbpatch.start();db.init()
        mod.app.dependency_overrides[current_user]=lambda:{'id':1}
        self.client=TestClient(mod.app)
    def tearDown(self):
        mod.app.dependency_overrides.clear();self.dbpatch.stop();self.tmp.cleanup()
    async def test_configuration_is_opt_in_and_user_scoped(self):
        config=self.client.get('/api/notifications/devices').json()
        self.assertFalse(config['enabled'])
        self.assertFalse(config['include_preview'])
        self.assertEqual(config, self.client.get('/api/notifications/devices').json())
        self.assertNotEqual(config['topic'], notifications.device_config(2)['topic'])
        with patch.object(notifications,'send_devices',AsyncMock(side_effect=ValueError('Enable device notifications first'))):
            self.assertEqual(self.client.post('/api/notifications/devices/test').status_code,400)
        response=self.client.put('/api/notifications/devices',json={'enabled':True,'base_url':'https://encore.example'})
        self.assertEqual(response.status_code,200)
        self.assertTrue(response.json()['enabled'])
        self.assertFalse(notifications.device_config(2)['enabled'])
        self.assertEqual(self.client.put('/api/notifications/devices',json={'base_url':'javascript:alert(1)'}).status_code,400)
    async def test_preview_and_link_payload(self):
        config={'enabled':True,'topic':'test-topic','base_url':'https://encore.example','include_preview':False}
        class Response:
            def raise_for_status(self):pass
        post=AsyncMock(return_value=Response())
        class Client:
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
        client=Client();client.post=post
        with patch.object(notifications.httpx,'AsyncClient',return_value=client):
            await notifications.send_devices(config,'Task finished','Title',7)
        post.assert_awaited_once()
        self.assertEqual(post.call_args.kwargs['json']['click'],'https://encore.example/#task/7')
        self.assertEqual(post.call_args.args[0],'https://ntfy.sh')
        with patch.object(notifications.db,'one',return_value={'data':config}),patch.object(notifications,'send_devices',AsyncMock()) as send:
            await notifications.task_finished({'id':7,'user_id':1,'title':'Reminder'},{},result='Private result')
            self.assertEqual(send.call_args.args[2],'Reminder')
            config['include_preview']=True
            await notifications.task_finished({'id':7,'user_id':1,'title':'Reminder'},{},result='Preview')
            self.assertEqual(send.call_args.args[2],'Reminder\n\nPreview')

if __name__=='__main__':unittest.main()
