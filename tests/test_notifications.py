import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch
from backend import notifications, tasks


@asynccontextmanager
async def fake_lease(**kwargs):
    yield


class NotificationTest(unittest.IsolatedAsyncioTestCase):
    async def test_finished_and_failed_tasks_notify_devices(self):
        task={'id':7,'user_id':1,'title':'Reminder','status':'queued','options':{},'prompt':'Remind me','data':{'enabled':False}}
        for failure in (False, True):
            with patch.object(tasks.model_manager,'lease',fake_lease), patch.object(tasks.db,'one',return_value=task), patch.object(tasks.db,'update') as update, patch.object(tasks,'user_settings',return_value={}), patch.object(tasks,'memories_for',return_value=None), patch.object(tasks.agent,'run_agent',AsyncMock(return_value={'content':'Done','steps':[]},side_effect=RuntimeError('Model offline') if failure else None)), patch.object(notifications,'task_finished',AsyncMock()) as finished:
                await tasks._run(7)
                finished.assert_awaited_once()
                self.assertEqual(finished.call_args.kwargs.get('failed',False),failure)
                self.assertEqual(update.call_args.kwargs['status'],'error' if failure else 'done')

    async def test_device_delivery_failure_does_not_change_task_result(self):
        config={'enabled':True,'topic':'t','include_preview':False,'base_url':''}
        with patch.object(notifications.db,'one',return_value={'data':config}), patch.object(notifications,'send_devices',AsyncMock(side_effect=RuntimeError('offline'))), self.assertLogs(level='ERROR'):
            await notifications.task_finished({'id':7,'user_id':1,'title':'Reminder'},{})

    def test_windows_notifications_are_gone(self):
        self.assertFalse(hasattr(notifications,'send'))
        self.assertFalse(hasattr(notifications,'toaster'))

if __name__=='__main__':unittest.main()
