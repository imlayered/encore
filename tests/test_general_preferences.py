import tempfile,time,unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from backend import db,tasks,recommendations
from backend import app as mod
from backend.auth import current_user

class GeneralPreferencesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.dbpatch=patch.object(db,'DB_PATH',Path(self.tmp.name)/'test.db');self.dbpatch.start();db.init()
        db.run('INSERT INTO users(id,username,pw_hash,created) VALUES(1,?,?,0)','test','unused')
        mod.app.dependency_overrides[current_user]=lambda:{'id':1}
        self.client=TestClient(mod.app)
    def tearDown(self):
        mod.app.dependency_overrides.clear();self.dbpatch.stop();self.tmp.cleanup()
    async def test_preferences_persist_and_partial_updates_preserve_other_fields(self):
        data={'display_name':'  Cat Person  ','default_reasoning':'xhigh','default_web':False,'default_apps':False,'auto_scroll':False,'suggestions_enabled':False,'time_format':'24h','custom':'Keep it brief'}
        response=self.client.put('/api/settings',json=data);self.assertEqual(response.status_code,200)
        self.assertEqual(response.json()['display_name'],'Cat Person')
        self.client.put('/api/settings',json={'time_format':'12h'})
        result=self.client.get('/api/settings').json()
        for key,value in data.items():
            if key not in ('display_name','time_format'):self.assertEqual(result[key],value)
        self.assertEqual(result['time_format'],'12h')
        self.assertEqual(tasks.user_settings(2)['display_name'],'')
    async def test_invalid_preference_values_are_rejected(self):
        for body in ({'default_reasoning':'medium'},{'time_format':'bad'},{'auto_scroll':'false'}):
            self.assertEqual(self.client.put('/api/settings',json=body).status_code,400)
    async def test_suggestions_off_hides_cached_cards_and_stops_generation(self):
        db.run('INSERT INTO chats(id,user_id,title,updated,messages) VALUES(?,1,?,?,?)','chat','Garden',time.time()-120,[{'role':'user','content':'Garden advice'}])
        db.run('INSERT INTO recommendations(user_id,data,source_updated,generated) VALUES(1,?,?,?)',[{'title':'Old suggestion'}],1,1)
        self.client.put('/api/settings',json={'suggestions_enabled':False})
        self.assertEqual(self.client.get('/api/suggestions').json()['items'],[])
        with patch.object(recommendations.httpx,'AsyncClient') as client:
            await recommendations.tick();client.assert_not_called()
    async def test_system_tasks_off_stops_suggestions_and_defaults_on(self):
        self.assertTrue(self.client.get('/api/settings').json()['system_tasks'])
        db.run('INSERT INTO chats(id,user_id,title,updated,messages) VALUES(?,1,?,?,?)','chat','Garden',time.time()-120,[{'role':'user','content':'Garden advice'}])
        db.run('INSERT INTO recommendations(user_id,data,source_updated,generated) VALUES(1,?,?,?)',[{'title':'Old suggestion'}],1,1)
        self.assertFalse(self.client.put('/api/settings',json={'system_tasks':False}).json()['system_tasks'])
        self.assertTrue(self.client.get('/api/settings').json()['suggestions_enabled'])   # its own switch is kept
        self.assertEqual(self.client.get('/api/suggestions').json()['items'],[])
        with patch.object(recommendations.httpx,'AsyncClient') as client:
            await recommendations.tick();client.assert_not_called()
        self.assertEqual(self.client.put('/api/settings',json={'system_tasks':'no'}).status_code,400)
    async def test_timezone_setting_validates_and_drives_recurring_tasks(self):
        self.assertIsNone(self.client.get('/api/settings').json()['timezone'])   # unset until the app sends the device's zone
        self.assertEqual(self.client.put('/api/settings',json={'time_format':'24h'}).json()['timezone'],None)   # other saves keep it unset
        self.assertEqual(self.client.put('/api/settings',json={'timezone':''}).json()['timezone'],'')   # explicit server default sticks
        self.assertEqual(self.client.put('/api/settings',json={'timezone':'Mars/Olympus'}).status_code,400)
        self.assertEqual(self.client.put('/api/settings',json={'timezone':'Asia/Tokyo'}).json()['timezone'],'Asia/Tokyo')
        body={'title':'Briefing','prompt':'News','kind':'daily','spec':{'time':'09:00'}}
        self.assertEqual(self.client.post('/api/tasks',json=body).status_code,200)
        nxt=datetime.fromtimestamp(db.one('SELECT next_run FROM tasks WHERE kind IS NOT NULL')['next_run'],ZoneInfo('Asia/Tokyo'))
        self.assertEqual((nxt.hour,nxt.minute),(9,0))
        self.client.put('/api/settings',json={'timezone':'America/New_York'})   # changing zone moves upcoming runs
        nxt=datetime.fromtimestamp(db.one('SELECT next_run FROM tasks WHERE kind IS NOT NULL')['next_run'],ZoneInfo('America/New_York'))
        self.assertEqual((nxt.hour,nxt.minute),(9,0))
    def test_next_run_uses_wall_clock_in_zone_across_dst(self):
        tz=ZoneInfo('America/New_York')
        after=datetime(2026,3,7,12,0,tzinfo=tz).timestamp()   # the day before DST starts
        nxt=tasks.next_run('daily',{'time':'08:00'},after,tz)
        self.assertEqual(datetime.fromtimestamp(nxt,tz),datetime(2026,3,8,8,0,tzinfo=tz))
        once=tasks.next_run('once',{'at':'2026-03-09T07:30'},after,tz)
        self.assertEqual(once,datetime(2026,3,9,7,30,tzinfo=tz).timestamp())

if __name__=='__main__':unittest.main()
