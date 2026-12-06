import asyncio,json
from playwright.async_api import async_playwright
from mobile_pwa_check import fixtures

async def main():
    requests=[]
    async def private_reply(route):
        body=route.request.post_data_json;requests.append(body)
        events=[{'t':'incognito'},{'t':'content','d':'Private answer'},{'t':'done','message':{'role':'assistant','content':'Private answer','reasoning':'','steps':[]}}]
        await route.fulfill(status=200,content_type='text/event-stream',body=''.join('data: '+json.dumps(event)+'\n\n' for event in events))
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(channel='msedge',headless=True)
        context=await browser.new_context(viewport={'width':390,'height':844},is_mobile=True,has_touch=True,service_workers='block')
        page=await context.new_page();errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
        await page.route('**/api/**',fixtures);await page.route('**/api/incognito/chat',private_reply)
        await page.goto('http://127.0.0.1:8080/');await page.locator('#input').wait_for()
        await page.locator('#incognitoToggle').click()
        await page.get_by_role('heading',name="I won't peek",exact=True).wait_for()
        assert await page.locator('#incognitoToggle').get_attribute('aria-pressed')=='true'
        assert await page.locator('.suggest').count()==0
        assert await page.locator('#input').get_attribute('placeholder')=='Ask anything privately'
        assert await page.locator('#incognitoLabel').count()==0
        assert await page.locator('header #incognitoOptions').count()==1
        option=await page.locator('#incognitoPersonalization').bounding_box();toggle=await page.locator('#toggleSide').bounding_box()
        assert abs(option['y']+option['height']/2-toggle['y']-toggle['height']/2)<1
        await page.set_viewport_size({'width':320,'height':568});await page.wait_for_timeout(100)
        option=await page.locator('#incognitoPersonalization').bounding_box();private=await page.locator('#incognitoToggle').bounding_box()
        assert option['x']+option['width']<=private['x']
        await page.set_viewport_size({'width':390,'height':844});await page.wait_for_timeout(100)
        assert await page.locator('#incognitoPersonalization').get_attribute('aria-checked')=='false'
        await page.wait_for_timeout(200);await page.screenshot(path='data/incognito-home.png')
        assert await page.locator('#bgToggle').is_disabled()
        await page.locator('#bgTooltipAnchor').hover()
        await page.locator('#bgTooltip').wait_for(state='visible')
        assert await page.locator('#bgTooltip').inner_text()=='Background tasks are unavailable while using Incognito'
        assert await page.locator('#bgToggle').get_attribute('title') is None
        assert await page.locator('#mcpToggle').is_disabled()
        await page.locator('#input').fill('INC0GNITO_SECRET');await page.locator('#send').click()
        await page.wait_for_function("S.chat?.messages?.length === 2 && !S.controller")
        assert await page.evaluate("S.chatId === null && S.chat.messages[1].content === 'Private answer'")
        assert '#c/' not in page.url
        await page.locator('#incognitoPersonalization').click()
        assert await page.locator('#incognitoPersonalization').get_attribute('aria-checked')=='true'
        await page.locator('#input').fill('Follow up');await page.locator('#send').click()
        await page.wait_for_function("S.chat?.messages?.length === 4 && !S.controller")
        assert requests[1]['incognito'] and requests[1]['mcp'] is False
        assert requests[0]['incognito_personalization'] is False and requests[1]['incognito_personalization'] is True
        assert len(requests[1]['incognito_history'])==3
        assert requests[1]['incognito_history'][0]['content']=='INC0GNITO_SECRET'
        assert await page.evaluate("!JSON.stringify({...localStorage,...sessionStorage}).includes('INC0GNITO_SECRET')")
        await page.locator('#incognitoToggle').click()
        assert await page.locator('.home-greeting').is_visible()
        assert 'INC0GNITO_SECRET' not in await page.locator('body').inner_text()
        await page.locator('#incognitoToggle').click()
        await page.locator('#input').fill('Gone on reload');await page.locator('#send').click()
        await page.wait_for_function('!S.controller')
        await page.reload();await page.locator('#input').wait_for()
        assert await page.locator('#incognitoToggle').get_attribute('aria-pressed')=='false'
        assert 'Gone on reload' not in await page.locator('body').inner_text()
        assert not errors,errors
        await context.close();await browser.close()
        print('PASS: incognito intro, disabled persistent actions, private streaming/follow-up, no saved chat ID or browser storage, and clearing on exit/reload.')

if __name__=='__main__':asyncio.run(main())
