import asyncio,json,tempfile,unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock,patch
from fastapi.testclient import TestClient
from backend import db,agent,usage,titles
from backend import app as mod
from backend.auth import current_user

@asynccontextmanager
async def fake_lease(**kwargs):yield

class IncognitoTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.dbpatch=patch.object(db,'DB_PATH',Path(self.tmp.name)/'test.db');self.dbpatch.start();db.init()
        db.run('INSERT INTO users(id,username,pw_hash,created) VALUES(1,?,?,0)','test','unused')
        db.run('INSERT INTO chats(id,user_id,title,updated,messages) VALUES(?,1,?,?,?)','saved','Saved chat',1,[{'role':'user','content':'Saved message'}])
        db.run('INSERT INTO memories(user_id,content,created) VALUES(1,?,0)','SAVED_PRIVATE_FACT')
        db.run('INSERT INTO user_settings(user_id,data) VALUES(1,?)',{'display_name':'PROFILE_ALIAS','custom':'PROFILE_CUSTOM'})
        mod.app.dependency_overrides[current_user]=lambda:{'id':1}
        self.client=TestClient(mod.app)
        self.lease=patch.object(mod.model_manager,'lease',fake_lease);self.lease.start()
        self.desired=patch.object(mod.model_manager,'desired_loaded',True);self.desired.start()
    def tearDown(self):
        self.desired.stop();self.lease.stop();mod.app.dependency_overrides.clear();self.dbpatch.stop();self.tmp.cleanup()
    def state(self):
        return {table:db.all('SELECT * FROM '+table) for table in ('chats','memories','usage_events','tasks','reminders','recommendations','notification_channels')}
    async def test_success_keeps_history_images_and_does_not_write_any_chat_data(self):
        before=self.state();seen=[]
        image='data:image/png;base64,aGVsbG8='
        async def fake(history,**kwargs):
            seen.append((history,kwargs));usage.record(kwargs['user_id'],'incognito',{'prompt_tokens':10,'completion_tokens':3})
            await kwargs['on_event']('content','Private answer')
            return {'role':'assistant','content':'Private answer','reasoning':'Private reasoning','steps':[]}
        payload={'incognito':True,'web':False,'mcp':True,'incognito_history':[{'role':'user','content':'private image','images':[image]},{'role':'assistant','content':'Prior reply'},{'role':'user','content':'Private follow-up'}]}
        with patch.object(agent,'run_agent',fake),patch.object(mod.tasks,'memories_for',side_effect=AssertionError('Do not read memories')),patch.object(db,'run',wraps=db.run) as writes:
            response=self.client.post('/api/incognito/chat',json=payload)
            self.assertEqual(response.status_code,200);self.assertIn('Private answer',response.text)
            self.assertNotIn('"t": "chat"',response.text);writes.assert_not_called()
        self.assertEqual(self.state(),before)
        history,kwargs=seen[0];self.assertIsNone(kwargs['user_id']);self.assertFalse(kwargs['use_memory']);self.assertFalse(kwargs['use_mcp'])
        self.assertEqual(kwargs['usage_kind'],'incognito');self.assertNotIn('SAVED_PRIVATE_FACT',history[0]['content']);self.assertNotIn('PROFILE_ALIAS',history[0]['content']);self.assertNotIn('PROFILE_CUSTOM',history[0]['content'])
        self.assertEqual(history[1]['content'][1]['image_url']['url'],image)
        self.assertFalse(titles.active)
    async def test_personalization_opt_in_reads_context_without_writing(self):
        before=self.state();seen=[]
        async def fake(history,**kwargs):
            seen.append((history,kwargs));return {'role':'assistant','content':'Private answer','steps':[]}
        with patch.object(agent,'run_agent',fake),patch.object(db,'run',wraps=db.run) as writes:
            result=self.client.post('/api/incognito/chat',json={'incognito':True,'incognito_personalization':True,'incognito_history':[{'role':'user','content':'Hello'}]})
            self.assertEqual(result.status_code,200);writes.assert_not_called()
        history,kwargs=seen[0]
        for value in ('SAVED_PRIVATE_FACT','PROFILE_ALIAS','PROFILE_CUSTOM'):self.assertIn(value,history[0]['content'])
        self.assertIsNone(kwargs['user_id']);self.assertFalse(kwargs['use_memory']);self.assertFalse(kwargs['use_mcp'])
        self.assertEqual(before,self.state())

    async def test_error_and_cancellation_do_not_persist(self):
        before=self.state();payload={'incognito':True,'incognito_history':[{'role':'user','content':'secret'}]}
        with patch.object(agent,'run_agent',AsyncMock(side_effect=RuntimeError('Private error'))):
            response=self.client.post('/api/incognito/chat',json=payload);self.assertIn('Private error',response.text)
        async def wait(history,**kwargs):
            await kwargs['on_event']('content','Partial private answer');await asyncio.Event().wait()
        with patch.object(agent,'run_agent',wait):
            response=await mod.incognito_chat(mod.Send(**payload),{'id':1})
            await anext(response.body_iterator);await anext(response.body_iterator);await response.body_iterator.aclose()
        self.assertEqual(self.state(),before);self.assertFalse(titles.active)
    async def test_saved_ids_and_system_messages_rejected(self):
        for payload in ({'incognito':True,'chat_id':'saved','incognito_history':[{'role':'user','content':'secret'}]}, {'incognito':False,'content':'secret'}, {'incognito':True,'incognito_history':[{'role':'system','content':'bad'}]}):
            self.assertIn(self.client.post('/api/incognito/chat',json=payload).status_code,(400,422))
        self.assertEqual(len(db.all('SELECT * FROM chats')),1)
    async def test_agent_does_not_offer_persistent_tools_cache_prompt_or_record_usage(self):
        bodies=[]
        class Response:
            status_code=200
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
            async def aiter_lines(self):
                yield 'data: '+json.dumps({'choices':[{'delta':{'content':'Private'},'finish_reason':'stop'}]})
                yield 'data: '+json.dumps({'choices':[],'usage':{'prompt_tokens':10,'completion_tokens':1}})
                yield 'data: [DONE]'
        class Client:
            def __init__(self,*args,**kwargs):pass
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
            def stream(self,*args,**kwargs):bodies.append(kwargs['json']);return Response()
        with patch.object(agent.httpx,'AsyncClient',Client):
            await agent.run_agent([{'role':'user','content':'Secret'}],settings={},web=False,think=False,use_mcp=False,budget=6,user_id=None,use_memory=True,usage_kind='incognito')
        self.assertNotIn('tools',bodies[0]);self.assertIs(bodies[0]['cache_prompt'],False)
        self.assertEqual(db.one('SELECT COUNT(*) n FROM usage_events')['n'],0)

    async def test_unadvertised_tools_are_not_executed(self):
        rounds=[]
        class Response:
            status_code=200
            def __init__(self, first):self.first=first
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
            async def aiter_lines(self):
                if self.first:
                    delta={'tool_calls':[{'index':0,'id':'bad','function':{'name':'save_memory','arguments':'{"fact":"secret"}'}}]}
                else:delta={'content':'Private reply'}
                yield 'data: '+json.dumps({'choices':[{'delta':delta,'finish_reason':'tool_calls' if self.first else 'stop'}]})
        class Client:
            def __init__(self,*args,**kwargs):pass
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
            def stream(self,*args,**kwargs):rounds.append(kwargs['json']);return Response(len(rounds)==1)
        with patch.object(agent.httpx,'AsyncClient',Client),patch.object(agent,'_run_tool',AsyncMock()) as tool:
            result=await agent.run_agent([{'role':'user','content':'Secret'}],settings={},web=False,think=False,use_mcp=False,budget=2,user_id=None,usage_kind='incognito')
            tool.assert_not_awaited()
        self.assertIn('Tool unavailable',result['steps'][0]['error'])

    async def test_persistent_tools_cannot_write_without_user_identity(self):
        before=self.state()
        for name,args in [('save_memory',{'fact':'secret'}),('delete_memory',{'id':1}),('create_reminder',{'message':'secret','delay_seconds':20})]:
            result=await agent._run_tool(name,args,{}, {},user_id=None);self.assertTrue(result.startswith('Error:'))
        self.assertEqual(self.state(),before)

if __name__=='__main__':unittest.main()
