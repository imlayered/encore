import asyncio,json
from pathlib import Path
from playwright.async_api import async_playwright

ROOT=Path(__file__).resolve().parents[1]
async def fixtures(route):
    path=route.request.url.split('/api/',1)[1].split('?')[0]
    values={
      'auth/status':{'user':{'id':1,'username':'alex','is_admin':True}},
      'settings':{'custom':'','temp':0.7,'memory':True},
      'suggestions':{'items':[]},
      'about':{'system':{'os':'Windows 11','architecture':'AMD64','processor':'Example CPU','physical_cores':8,'logical_cores':16,'ram_total':32,'gpu':{'name':'Example GPU','mem_total':8}},'server':{'python':'3.13','fastapi':'0.1','uptime_seconds':3600},'model':{'name':'Qwen4-35B-A3B','quantization':'Q4_K_M','engine':'llama.cpp','context_tokens':32768,'vision':True,'state':'ready','desired_loaded':True,'temporary':False}},
      'usage':{'totals':{'input_tokens':120,'output_tokens':30,'requests':1},'events':[]},
      'health':{'model':'ready','model_control':{'desired_loaded':True,'state':'ready','active_requests':0,'error':None},'unseen_tasks':0,'active_tasks':1,'mcp_tools':0},
      'chats':[{'id':'mobile','title':'Planning a balcony garden','updated':1800000000,'pinned':True}],
      'system':{'cpu':12,'ram':30,'ram_used':8,'ram_total':32,'gpu':None},
      'notifications/status':{'supported':True,'allowed':True,'message':'Ready'},
      'notifications/devices':{'topic':'test-topic','enabled':False,'include_preview':False,'base_url':''},
    }
    await route.fulfill(json=values.get(path,[]))

async def main():
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(channel='msedge',headless=True)
        context=await browser.new_context(viewport={'width':390,'height':844},is_mobile=True,has_touch=True,device_scale_factor=1,service_workers='block')
        page=await context.new_page();errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
        await page.route('**/api/**',fixtures)
        await page.goto('http://127.0.0.1:8080/');await page.locator('#input').wait_for(state='visible')
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert 'alex' in await page.locator('.home-greeting').inner_text()
        greeting=await page.locator('.home-greeting').inner_text();await page.evaluate('renderChat()')
        assert await page.locator('.home-greeting').inner_text()==greeting
        await page.reload();await page.locator('#input').wait_for()
        assert await page.locator('.home-greeting').inner_text()!=greeting
        assert 'alex' in await page.locator('.home-greeting').inner_text()
        title=await page.locator('header .title').bounding_box();toggle=await page.locator('#toggleSide').bounding_box()
        assert abs(title['y']+title['height']/2+2-toggle['y']-toggle['height']/2)<1
        assert await page.locator('.status-symbol').evaluate("el=>getComputedStyle(el).animationName")=='none'
        await page.wait_for_timeout(300);await page.screenshot(path=str(ROOT/'data/mobile-home.png'))
        await page.locator('#toggleSide').click();assert await page.locator('#sidebarBackdrop').is_visible()
        assert await page.locator('main').evaluate('(el)=>el.inert')
        spinner=await page.locator('#taskBadge .spin').bounding_box();tasks=await page.locator('#navTasks').bounding_box()
        assert abs(spinner['y']+spinner['height']/2-tasks['y']-tasks['height']/2)<1
        await page.wait_for_timeout(300);await page.screenshot(path=str(ROOT/'data/mobile-drawer.png'))
        await page.locator('#userBtn').click();await page.locator('#openSettings').click()
        assert not await page.locator('#sidebarBackdrop').is_visible()
        await page.wait_for_timeout(300);await page.screenshot(path=str(ROOT/'data/mobile-settings.png'))
        await page.locator('#settingsModal [data-close]').click()
        await page.locator('#toggleSide').click();await page.locator('#userBtn').click();await page.locator('#navUsage').click()
        await page.get_by_role('heading',name='Usage',exact=True).wait_for();assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await page.locator('#toggleSide').click();await page.locator('#navSched').click();await page.locator('#newReminderBtn').click()
        await page.locator('#reminderMessage').wait_for();assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await page.locator('#toggleSide').click();await page.locator('#newChat').click()
        await page.set_viewport_size({'width':320,'height':568});await page.wait_for_timeout(150);assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        send=await page.locator('#send').bounding_box();assert send['x']>=0 and send['x']+send['width']<=320
        await page.locator('#modelSelector').click();option=page.get_by_role('menuitemradio',name='Qwen4-35B-A3B')
        assert await option.is_visible() and await option.get_attribute('aria-checked')=='true'
        await option.click();await page.wait_for_function("document.getElementById('modelSelector').getAttribute('aria-expanded') === 'false'")
        await page.set_viewport_size({'width':390,'height':400});await page.wait_for_timeout(150);send=await page.locator('#send').bounding_box();assert send['y']+send['height']<=400
        await page.locator('#thinkToggle').click();slider=page.get_by_role('slider',name='Reasoning level')
        await slider.focus();await slider.press('Home');await slider.press('ArrowRight')
        assert await slider.get_attribute('aria-valuetext')=='Low'
        assert await page.evaluate("JSON.parse(localStorage.getItem('qprefs')).reasoning_level")=='low'
        bounds=await slider.bounding_box()
        await slider.click(position={'x':bounds['width']*0.875,'y':bounds['height']/2})
        assert await slider.get_attribute('aria-valuetext')=='Extra High'
        await page.wait_for_timeout(200);await page.screenshot(path=str(ROOT/'data/reasoning-popup.png'))
        await slider.press('Escape')
        await page.locator('#composerPlus').click();assert await page.locator('#composerMenu').is_visible()
        assert not errors,errors
        await context.close()
        pwa=await browser.new_context(viewport={'width':390,'height':844})
        offline=await pwa.new_page();await offline.goto('http://127.0.0.1:8080/')
        await offline.evaluate('navigator.serviceWorker.ready')
        await offline.wait_for_function('navigator.serviceWorker.controller !== null')
        manifest=await offline.evaluate('fetch("/manifest.webmanifest").then(r=>r.json())')
        assert manifest['display']=='standalone' and len(manifest['icons'])==3
        cached=await offline.evaluate('caches.keys().then(async keys=>(await Promise.all(keys.map(k=>caches.open(k).then(c=>c.keys())))).flat().map(r=>r.url))')
        assert not any('/api/' in url for url in cached)
        await pwa.set_offline(True);await offline.reload();await offline.get_by_role('heading',name='encore is offline').wait_for()
        await pwa.close();await browser.close()
        print('PASS: 390px/320px mobile layout, keyboard-height viewport, drawer, settings, tools popup, PWA manifest, service worker, private API cache exclusion, and offline screen.')

if __name__=='__main__':asyncio.run(main())
