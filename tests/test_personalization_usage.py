import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from backend import db, usage, recommendations, titles, tasks
from backend import app as mod
from backend.auth import current_user


class PersonalizationUsageTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(db, 'DB_PATH', Path(self.temp.name) / 'test.db')
        self.db_patch.start(); db.init()
        db.run('INSERT INTO users(id,username,pw_hash,created) VALUES(1,?,?,0)', 'test', 'unused')
        db.run('INSERT INTO chats(id,user_id,title,updated,messages) VALUES(?,1,?,?,?)',
               'chat', 'Balcony garden', time.time()-120, [{'role':'user','content':'Help grow tomatoes'}])
        recommendations._retry_after.clear(); titles.active.clear()
        mod.app.dependency_overrides[current_user] = lambda: {'id':1}

    def tearDown(self):
        mod.app.dependency_overrides.clear(); self.db_patch.stop(); self.temp.cleanup()

    async def test_usage_is_model_reported_and_user_scoped(self):
        usage.record(1, 'chat', {'prompt_tokens':12,'completion_tokens':8})
        usage.record(2, 'chat', {'prompt_tokens':900,'completion_tokens':900})
        usage.record(1, 'task', None)
        result=TestClient(mod.app).get('/api/usage').json()
        self.assertEqual(result['totals']['input_tokens'],12)
        self.assertEqual(result['totals']['output_tokens'],8)
        self.assertEqual(result['totals']['requests'],1)
        self.assertEqual(len(result['events']),1)

    async def test_idle_suggestions_stored_separately_and_cached(self):
        import json
        items=[{'title':f'Garden idea {i}','description':'Next step','prompt':'Plan watering'} for i in range(4)]
        class Response:
            def raise_for_status(self): pass
            def json(self): return {'choices':[{'message':{'content':json.dumps(items)}}], 'usage':{'prompt_tokens':20,'completion_tokens':30}}
        class Client:
            calls=0
            async def __aenter__(self): return self
            async def __aexit__(self,*args): pass
            async def post(self,*args,**kwargs): Client.calls+=1; return Response()
        with patch.object(recommendations.httpx,'AsyncClient',return_value=Client()):
            titles.active.add('chat'); await recommendations.tick(); self.assertEqual(Client.calls,0)
            titles.active.clear(); await recommendations.tick(); await recommendations.tick()
            self.assertEqual(Client.calls,1)
        result=TestClient(mod.app).get('/api/suggestions').json()
        self.assertEqual(result['items'],items)
        self.assertEqual(db.one('SELECT COUNT(*) n FROM memories')['n'],0)
        self.assertEqual(db.one('SELECT kind FROM usage_events')['kind'],'suggestions')
        TestClient(mod.app).delete('/api/chats/chat')
        self.assertEqual(TestClient(mod.app).get('/api/suggestions').json()['items'],[])

if __name__=='__main__': unittest.main()
