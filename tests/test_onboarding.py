import tempfile,unittest
from pathlib import Path
from unittest.mock import AsyncMock,patch
from fastapi.testclient import TestClient
from backend import db
from backend import app as mod
from backend.auth import current_user
from backend.model_manager import ModelManager

class OnboardingTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.dbpatch=patch.object(db,'DB_PATH',Path(self.tmp.name)/'test.db');self.dbpatch.start();db.init()
        for uid in (1,2):db.run('INSERT INTO users(id,username,pw_hash,created) VALUES(?,?,?,0)',uid,str(uid),'unused')
        mod.app.dependency_overrides[current_user]=lambda:{'id':1}
        self.client=TestClient(mod.app)
    def tearDown(self):mod.app.dependency_overrides.clear();self.dbpatch.stop();self.tmp.cleanup()
    def connect(self):
        payload={'name':'LM Studio','kind':'openai','base_url':'http://127.0.0.1:1234/v1'}
        return self.client.post('/api/model-connections',json=payload).json()['id']
    def test_new_accounts_need_setup_and_it_requires_a_model_connection(self):
        self.assertFalse(self.client.get('/api/settings').json()['onboarded'])
        body={'display_name':' Alex ','custom':'Be brief','default_web':False,'default_apps':True,'memory':False,'suggestions_enabled':True,'model':'glm-4'}
        self.assertEqual(self.client.post('/api/onboarding',json=body|{'connection_id':999}).status_code,400)
        mod.app.dependency_overrides[current_user]=lambda:{'id':2}
        other=self.connect()
        mod.app.dependency_overrides[current_user]=lambda:{'id':1}
        self.assertEqual(self.client.post('/api/onboarding',json=body|{'connection_id':other}).status_code,400)
        cid=self.connect()
        self.assertEqual(self.client.post('/api/onboarding',json=body|{'connection_id':cid,'model':''}).status_code,422)
        saved=self.client.post('/api/onboarding',json=body|{'connection_id':cid}).json()
        self.assertTrue(saved['onboarded']);self.assertEqual(saved['display_name'],'Alex');self.assertEqual(saved['custom'],'Be brief')
        self.assertFalse(saved['default_web']);self.assertFalse(saved['memory'])
        self.assertEqual((saved['default_connection_id'],saved['default_model']),(cid,'glm-4'))
        # Later settings changes keep setup and the default model.
        later=self.client.put('/api/settings',json={'time_format':'24h'}).json()
        self.assertTrue(later['onboarded']);self.assertEqual(later['default_model'],'glm-4')
        self.assertIsNone(self.client.put('/api/settings',json={'default_connection_id':other}).json()['default_connection_id'])
    def test_a_time_zone_the_server_does_not_know_does_not_block_setup(self):
        body={'model':'glm-4','connection_id':self.connect()}
        saved=self.client.post('/api/onboarding',json=body|{'timezone':'Mars/Olympus'})
        self.assertEqual(saved.status_code,200);self.assertTrue(saved.json()['onboarded']);self.assertIsNone(saved.json()['timezone'])
        self.assertEqual(self.client.post('/api/onboarding',json=body|{'timezone':'Europe/London'}).json()['timezone'],'Europe/London')
    def test_existing_accounts_skip_setup(self):
        self.connect()  # a connection made during an unfinished setup does not count
        self.assertFalse(self.client.get('/api/settings').json()['onboarded'])
        db.run("INSERT INTO chats(id,user_id,title,updated) VALUES('old',1,'Old',0)")
        self.assertTrue(self.client.get('/api/settings').json()['onboarded'])

class BundledModelOptInTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.dbpatch=patch.object(db,'DB_PATH',Path(self.tmp.name)/'test.db');self.dbpatch.start();db.init()
    def tearDown(self):self.dbpatch.stop();self.tmp.cleanup()
    async def test_new_installs_do_not_start_the_bundled_model(self):
        manager=ModelManager()
        with patch.object(ModelManager,'installed',return_value=True),patch.object(manager,'_find_process',return_value=None),patch.object(manager,'_stop',AsyncMock()):
            await manager.start()
        self.assertFalse(manager.desired_loaded);self.assertIsNone(manager._operation)
    async def test_missing_bundled_model_is_never_loaded(self):
        db.run("INSERT INTO server_settings(key,data) VALUES('model',?)",{'desired_loaded':True})
        manager=ModelManager()
        with patch.object(ModelManager,'installed',return_value=False),patch.object(manager,'_find_process',return_value=None),patch.object(manager,'_stop',AsyncMock()):
            await manager.start()
            self.assertFalse(manager.desired_loaded);self.assertFalse(manager.snapshot()['installed'])

class UsageByModelTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.dbpatch=patch.object(db,'DB_PATH',Path(self.tmp.name)/'test.db');self.dbpatch.start();db.init()
        db.run('INSERT INTO users(id,username,pw_hash,created) VALUES(1,?,?,0)','1','unused')
        mod.app.dependency_overrides[current_user]=lambda:{'id':1}
    def tearDown(self):mod.app.dependency_overrides.clear();self.dbpatch.stop();self.tmp.cleanup()
    def test_usage_events_record_their_model(self):
        from backend import usage
        usage.record(1,'chat',{'prompt_tokens':10,'completion_tokens':5},'zai-org/glm-4.6v-flash')
        usage.record(1,'title',{'prompt_tokens':3,'completion_tokens':1})
        events=TestClient(mod.app).get('/api/usage').json()['events']
        self.assertEqual([e['model'] for e in events],['zai-org/glm-4.6v-flash',usage.BUILT_IN])

class ModelLoadingTest(unittest.IsolatedAsyncioTestCase):
    connection={'kind':'openai','model':'zai-org/glm','base_url':'http://lmstudio.test/v1','api_key':'','reasoning_mode':'none','max_tokens':1024}
    def client(self,routes):
        import httpx
        def handler(request):
            for path,(status,body) in routes.items():
                if request.url.path==path:return httpx.Response(status,json=body)
            return httpx.Response(404,json={})
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async def test_detects_lm_studio_and_ollama_load_state(self):
        from backend import providers
        async with self.client({'/api/v0/models/zai-org/glm':(200,{'state':'not-loaded'})}) as c:
            self.assertIs(await providers.model_loaded(c,self.connection),False)
        async with self.client({'/api/v0/models/zai-org/glm':(200,{'state':'loaded'})}) as c:
            self.assertIs(await providers.model_loaded(c,self.connection),True)
        ollama=self.connection|{'kind':'llama'}
        async with self.client({'/api/ps':(200,{'models':[{'name':'zai-org/glm'}]})}) as c:
            self.assertIs(await providers.model_loaded(c,ollama),True)
        async with self.client({}) as c:
            self.assertIsNone(await providers.model_loaded(c,self.connection))
    async def test_agent_reports_loading_until_first_output(self):
        from backend import agent,providers
        async def fake_stream(*args,**kwargs):
            yield {'choices':[{'delta':{'content':'Hi'},'finish_reason':'stop'}]}
        seen=[]
        async def on_event(kind,payload):
            if kind!='context':seen.append(kind)    # context size updates come and go around these
        with patch.object(providers,'model_loaded',AsyncMock(return_value=False)),patch.object(providers,'loaded_context',AsyncMock(return_value=None)),patch.object(providers,'stream',fake_stream):
            await agent.run_agent([{'role':'system','content':'x'},{'role':'user','content':'hi'}],settings={},web=False,think=False,use_mcp=False,budget=0,on_event=on_event,connection=self.connection)
        self.assertEqual(seen[:3],['loading','loaded','content'])

class ContextOverflowRetryTest(unittest.IsolatedAsyncioTestCase):
    connection={'kind':'openai','model':'glm','base_url':'http://lmstudio.test/v1','api_key':'','reasoning_mode':'none','max_tokens':1024}
    async def run_with(self,failures):
        from backend import agent,providers,mcp_manager
        sent=[]
        async def fake_stream(client,connection,body,local,**kwargs):
            sent.append([t['function']['name'] for t in body.get('tools',[])])
            if len(sent)<=failures:
                raise RuntimeError('The API returned an error while generating a reply: The number of tokens to keep from the initial prompt is greater than the context length.')
            yield {'choices':[{'delta':{'content':'Hi'},'finish_reason':'stop'}]}
        app_tool={'type':'function','function':{'name':'app_tool','description':'x','parameters':{'type':'object','properties':{}}}}
        steps=[]
        async def on_event(kind,payload):
            if kind=='steps':steps.append([s['text'] for s in payload['steps']])
        with patch.object(providers,'model_loaded',AsyncMock(return_value=None)),patch.object(providers,'loaded_context',AsyncMock(return_value=None)),\
             patch.object(providers,'stream',fake_stream),patch.object(agent.mcp,'tool_specs',return_value=([app_tool],{'app_tool':('srv','app_tool')})):
            result=await agent.run_agent([{'role':'system','content':'x'},{'role':'user','content':'hi'}],settings={},web=True,think=False,use_mcp=True,budget=5,on_event=on_event,connection=self.connection)
        return result,sent,steps
    async def test_retries_without_apps_then_without_tools(self):
        result,sent,steps=await self.run_with(1)
        self.assertEqual(result['content'],'Hi')
        self.assertIn('app_tool',sent[0]);self.assertNotIn('app_tool',sent[1]);self.assertTrue(sent[1])
        self.assertTrue(steps[-1][0].startswith('Apps were left out'))
        result,sent,_=await self.run_with(2)
        self.assertEqual(sent[2],[]);self.assertEqual(result['content'],'Hi')
    async def test_gives_a_clear_error_when_even_no_tools_overflows(self):
        with self.assertRaisesRegex(RuntimeError,'too long for glm'):
            await self.run_with(5)

class SystemModelTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.dbpatch=patch.object(db,'DB_PATH',Path(self.tmp.name)/'test.db');self.dbpatch.start();db.init()
        db.run('INSERT INTO users(id,username,pw_hash,created) VALUES(1,?,?,0)','1','unused')
        mod.app.dependency_overrides[current_user]=lambda:{'id':1}
        self.client=TestClient(mod.app)
    def tearDown(self):mod.app.dependency_overrides.clear();self.dbpatch.stop();self.tmp.cleanup()
    def test_background_jobs_use_the_chosen_system_model(self):
        from backend import providers
        add=lambda name:self.client.post('/api/model-connections',json={'name':name,'kind':'openai','base_url':f'http://{name}.test/v1'}).json()['id']
        chat_conn,system_conn=add('chat'),add('system')
        db.run("INSERT INTO chats(id,user_id,title,updated,connection_id,model_label) VALUES('c',1,'t',1,?,'chat-model')",chat_conn)
        self.assertEqual(providers.system_connection(1,chat_conn)['model'],'chat-model')   # automatic
        self.assertIsNone(providers.system_connection(1,None))
        saved=self.client.put('/api/settings',json={'system_connection_id':system_conn,'system_model':'small-model'}).json()
        self.assertEqual((saved['system_connection_id'],saved['system_model']),(system_conn,'small-model'))
        for fallback in (chat_conn,None):
            chosen=providers.system_connection(1,fallback)
            self.assertEqual((chosen['id'],chosen['model']),(system_conn,'small-model'))
        self.assertTrue(providers.system_model_set(1))
        self.client.delete(f'/api/model-connections/{system_conn}')
        self.assertEqual(providers.system_connection(1,chat_conn)['model'],'chat-model')   # removed → automatic again
    def test_a_failing_system_model_falls_back_to_the_default_model(self):
        import asyncio
        from backend import providers
        add=lambda name:self.client.post('/api/model-connections',json={'name':name,'kind':'openai','base_url':f'http://{name}.test/v1'}).json()['id']
        chat_conn,system_conn,default_conn=add('chat'),add('system'),add('default')
        self.client.put('/api/settings',json={'system_connection_id':system_conn,'system_model':'small-model',
                                              'default_connection_id':default_conn,'default_model':'main-model'})
        db.run("INSERT INTO chats(id,user_id,title,updated,connection_id,model_label) VALUES('c',1,'t',1,?,'chat-model')",chat_conn)
        order=[(c['id'],c['model']) for c in providers.system_connections(1,chat_conn)]
        self.assertEqual(order[:2],[(system_conn,'small-model'),(default_conn,'main-model')])
        self.assertEqual(order[2][0],chat_conn)
        tried=[]
        async def job(connection):
            tried.append(connection['model'])
            if connection['model']=='small-model':raise RuntimeError('system model is down')
            return 'title from '+connection['model']
        self.assertEqual(asyncio.run(providers.with_fallback(1,chat_conn,job)),'title from main-model')
        self.assertEqual(tried,['small-model','main-model'])
        async def always_fails(connection):raise RuntimeError('down: '+connection['model'])
        with self.assertRaisesRegex(RuntimeError,'down'):
            asyncio.run(providers.with_fallback(1,chat_conn,always_fails))

class KeepLoadedAndDurationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.dbpatch=patch.object(db,'DB_PATH',Path(self.tmp.name)/'test.db');self.dbpatch.start();db.init()
        db.run('INSERT INTO users(id,username,pw_hash,created) VALUES(1,?,?,0)','1','unused')
        mod.app.dependency_overrides[current_user]=lambda:{'id':1}
        self.client=TestClient(mod.app)
    def tearDown(self):mod.app.dependency_overrides.clear();self.dbpatch.stop();self.tmp.cleanup()
    async def sent_body(self,connection):
        import httpx,json
        from backend import providers
        seen={}
        def handler(request):
            seen.update(json.loads(request.content))
            return httpx.Response(200,text='data: [DONE]\n\n',headers={'content-type':'text/event-stream'})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            async for _ in providers.stream(c,connection,{'messages':[{'role':'user','content':'hi'}],'temperature':0.7,'chat_template_kwargs':{}},'http://unused'):pass
        return seen
    async def test_keep_loaded_is_saved_and_sent(self):
        from backend import providers
        payload={'name':'LM','kind':'openai','base_url':'http://lm.test/v1'}
        cid=self.client.post('/api/model-connections',json=payload).json()['id']
        self.assertFalse(self.client.get('/api/model-connections').json()[0]['keep_loaded'])
        self.assertNotIn('ttl',await self.sent_body(providers.get(cid,1,'glm')))
        self.assertTrue(self.client.put(f'/api/model-connections/{cid}',json=payload|{'keep_loaded':True}).json()['keep_loaded'])
        self.assertEqual((await self.sent_body(providers.get(cid,1,'glm')))['ttl'],providers.KEEP_LOADED_SECONDS)
        ollama=providers.get(cid,1,'glm')|{'kind':'llama'}
        self.assertEqual((await self.sent_body(ollama))['keep_alive'],-1)
    async def test_duration_format(self):
        from backend.agent import _duration
        self.assertEqual([_duration(4.21),_duration(38.4),_duration(125)],['4.2s','38s','2m 05s'])
