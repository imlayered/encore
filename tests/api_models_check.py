import asyncio,json
from playwright.async_api import async_playwright
from mobile_pwa_check import fixtures

async def main():
    saved=[];requests=[];messages=[]
    async def connections(route):
        if route.request.method=='POST':
            data=route.request.post_data_json;saved.append({k:v for k,v in data.items() if k!='api_key'}|{'id':1,'has_key':bool(data.get('api_key'))})
            await route.fulfill(json=saved[-1])
        else:await route.fulfill(json=saved)
    async def unloaded(route):await route.fulfill(json={'model':'offline','model_control':{'desired_loaded':False,'state':'unloaded','active_requests':0,'error':None},'unseen_tasks':0,'active_tasks':0,'mcp_tools':0})
    async def reply(route):
        data=route.request.post_data_json;requests.append(data)
        events=[{'t':'chat','id':'remote','title':'Remote chat'},{'t':'content','d':'API reply'},{'t':'done','message':{'role':'assistant','content':'API reply','steps':[]}}]
        messages.extend([{'role':'user','content':data['content']},{'role':'assistant','content':'API reply'}])
        await route.fulfill(content_type='text/event-stream',body=''.join('data: '+json.dumps(e)+'\n\n' for e in events))
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(channel='msedge',headless=True)
        context=await browser.new_context(viewport={'width':390,'height':844},is_mobile=True,has_touch=True,service_workers='block')
        page=await context.new_page();page.set_default_timeout(5000);errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
        await page.route('**/api/**',fixtures);await page.route('**/api/health',unloaded)
        await page.route('**/api/model-connections',connections);await page.route('**/api/chat',reply)
        await page.route('**/api/chats/remote',lambda route:route.fulfill(json={'id':'remote','title':'Remote chat','connection_id':1,'messages':messages}))
        await page.goto('http://127.0.0.1:8080/');await page.get_by_role('heading',name='Choose a model').wait_for()
        await page.locator('#toggleSide').click();await page.locator('#userBtn').click();await page.locator('#openSettings').click()
        await page.locator('#setTabs [data-tab="models"]').click();await page.locator('#addApiModel').click()
        await page.locator('#apiModelName').fill('My Cloud');await page.locator('#apiModelId').fill('test-model');await page.locator('#apiModelKey').fill('FAKE_INPUT')
        await page.locator('#saveApiModel').click();await page.locator('[data-api-model="1"]').wait_for()
        assert await page.locator('#tabPane').evaluate('(el)=>el.scrollWidth<=el.clientWidth')
        assert await page.evaluate("!JSON.stringify(S.connections).includes('FAKE_INPUT')")
        await page.locator('[data-api-model="1"] [data-action="use"]').click()
        await page.locator('#input').wait_for();assert await page.locator('#modelSelector').inner_text()=='My Cloud'
        await page.locator('#input').fill('Hello API');await page.locator('#send').click()
        await page.wait_for_function("!S.controller && S.chat?.messages?.length===2")
        assert requests[0]['connection_id']==1
        await page.locator('#modelSelector').click();await page.locator('#defaultModelOption').click()
        await page.locator('#newChat2').click();await page.locator('#homeChooseModel').click()
        await page.get_by_role('menuitemradio',name='My Cloud').click()
        await page.locator('#input').wait_for();assert await page.locator('#modelSelector').inner_text()=='My Cloud'
        await page.locator('#toggleSide').click();await page.locator('#navTasks').click();await page.locator('#newTaskBtn').click()
        assert await page.locator('[data-model-connection]').input_value()=='1'
        assert not errors,errors
        await context.close();await browser.close()
        print('PASS: model connection form, masked saved key, selector, remote reply while local model is unloaded, unloaded-home model picker, and task model selection.')

if __name__=='__main__':asyncio.run(main())
