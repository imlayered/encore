import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock,patch
from backend import db,reminders,notifications,agent

class RemindersTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.dbpatch=patch.object(db,'DB_PATH',Path(self.tmp.name)/'test.db');self.dbpatch.start();db.init();db.run('INSERT INTO users(id,username,pw_hash,created) VALUES(1,?,?,0)','test','unused')
        config=notifications.device_config(1);config['enabled']=True
        db.run('UPDATE notification_channels SET data=? WHERE user_id=1',config)
        self.clock=patch.object(reminders.time,'time',return_value=1800000000);self.clock.start()
    def tearDown(self):
        self.clock.stop();self.dbpatch.stop();self.tmp.cleanup()
    async def test_due_delivery_once_without_model(self):
        reminder=reminders.create(1,'Check oven',delay_seconds=10)
        self.assertEqual(reminder['due'],1800000010)
        with patch.object(notifications,'send_devices',AsyncMock()) as send:
            await reminders.tick(1800000009);send.assert_not_awaited()
            await reminders.tick(1800000010);await reminders.tick(1800000011)
            send.assert_awaited_once()
            self.assertEqual(send.call_args.args[2],'Check oven')
            self.assertEqual(reminders.list_for(1)[0]['status'],'sent')
    async def test_failed_delivery_retries(self):
        reminders.create(1,'Reminder',delay_seconds=1)
        with patch.object(notifications,'send_devices',AsyncMock(side_effect=RuntimeError('offline'))):await reminders.tick(1800000001)
        row=reminders.list_for(1)[0];self.assertEqual(row['status'],'pending');self.assertEqual(row['attempts'],1)
        with patch.object(notifications,'send_devices',AsyncMock()) as send:
            await reminders.tick(1800000030);send.assert_not_awaited()
            await reminders.tick(1800000031);send.assert_awaited_once()
        self.assertEqual(reminders.list_for(1)[0]['status'],'sent')
    async def test_owner_scoping_and_cancel(self):
        row=reminders.create(1,'Reminder',delay_seconds=1)
        self.assertFalse(reminders.cancel(2,row['id']));self.assertEqual(reminders.list_for(2),[])
        self.assertTrue(reminders.cancel(1,row['id']))
        with patch.object(notifications,'send_devices',AsyncMock()) as send:
            await reminders.tick(1800001000);send.assert_not_awaited()
    async def test_invalid_times_and_missing_ntfy_rejected(self):
        for args in ({'delay_seconds':0},{'delay_seconds':float('nan')},{'at':'2027-01-01T12:00:00'},{'at':'1970-01-01T00:00:00Z'},{'delay_seconds':2,'at':'2027-01-01T12:00:00Z'}):
            with self.assertRaises(ValueError):reminders.create(1,'Reminder',**args)
        with self.assertRaises(ValueError):reminders.create(2,'Reminder',delay_seconds=10)
    async def test_chat_tool_creates_real_reminder(self):
        step={}
        result=await agent._run_tool('create_reminder',{'message':'Drink water','delay_seconds':1200},{},step,user_id=1)
        self.assertIn('pending',result);self.assertEqual(step['type'],'reminder')
        self.assertEqual(reminders.list_for(1)[0]['due'],1800001200)

if __name__=='__main__':unittest.main()
