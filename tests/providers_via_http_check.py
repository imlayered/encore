import asyncio,json,tempfile,threading
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from unittest.mock import patch
from fastapi.testclient import TestClient
from backend import app as mod,db
from backend.auth import current_user

seen=[]
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def do_POST(self):
        body=json.loads(self.rfile.read(int(self.headers['Content-Length'])));seen.append((self.path,body))
        if self.path.endswith('/messages'):
            events=[{'type':'message_start','message':{'usage':{'input_tokens':8,'output_tokens':0}}},{'type':'content_block_start','index':0,'content_block':{'type':'text','text':''}},{'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':'Remote reply'}},{'type':'content_block_stop','index':0},{'type':'message_delta','delta':{'stop_reason':'end_turn'},'usage':{'output_tokens':2}},{'type':'message_stop'}]
        else:events=[{'choices':[{'delta':{'content':'Remote reply'},'finish_reason':'stop'}]},{'choices':[],'usage':{'prompt_tokens':8,'completion_tokens':2}}]
        payload=''.join('data: '+json.dumps(event)+'\n\n' for event in events).encode()
        self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(payload)));self.end_headers();self.wfile.write(payload)

def main():
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        with tempfile.TemporaryDirectory() as tmp,patch.object(db,'DB_PATH',Path(tmp)/'test.db'),patch.object(mod.model_manager,'desired_loaded',False),patch.object(mod.model_manager,'lease',side_effect=AssertionError('Local model must stay unloaded')):
            db.init();db.run('INSERT INTO users(id,username,pw_hash,created) VALUES(1,?,?,0)','test','unused')
            mod.app.dependency_overrides[current_user]=lambda:{'id':1}
            client=TestClient(mod.app)
            for kind in ('openai','llama','anthropic'):
                connection=client.post('/api/model-connections',json={'name':kind,'kind':kind,'base_url':f'http://127.0.0.1:{server.server_port}/{kind}/v1','model':'test-model','api_key':'FAKE_KEY'}).json()
                response=client.post('/api/chat',json={'content':'Hello','connection_id':connection['id'],'web':False,'mcp':False})
                assert response.status_code==200 and 'Remote reply' in response.text,response.text
                before=db.one('SELECT COUNT(*) n FROM chats')['n']
                response=client.post('/api/incognito/chat',json={'incognito':True,'incognito_history':[{'role':'user','content':'Private input'}],'connection_id':connection['id'],'web':False,'mcp':False})
                assert response.status_code==200 and 'Remote reply' in response.text
                assert db.one('SELECT COUNT(*) n FROM chats')['n']==before
            assert len(seen)==6
            assert db.one('SELECT COUNT(*) n FROM usage_events')['n']==3
            assert all('top_k' not in body for _,body in seen)
            print('PASS: real HTTP/SSE requests through all three API adapters, remote incognito without chat/usage storage, and no local-model loading.')
    finally:
        mod.app.dependency_overrides.clear();server.shutdown();server.server_close()

if __name__=='__main__':main()
