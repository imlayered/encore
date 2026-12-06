import asyncio
from playwright.async_api import async_playwright
from mobile_pwa_check import fixtures

async def main():
    settings={'custom':'','temp':0.7,'memory':True,'display_name':'','default_reasoning':'off','default_web':True,'default_apps':True,'auto_scroll':True,'suggestions_enabled':True,'time_format':'system'}
    async def saved_settings(route):
        if route.request.method=='PUT':settings.update(route.request.post_data_json)
        await route.fulfill(json=settings)
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(channel='msedge',headless=True)
        context=await browser.new_context(viewport={'width':390,'height':844},is_mobile=True,has_touch=True,service_workers='block',locale='en-US',timezone_id='America/New_York')
        page=await context.new_page();await page.route('**/api/**',fixtures);await page.route('**/api/settings',saved_settings)
        await page.goto('http://127.0.0.1:8080/');await page.locator('#input').wait_for()
        await page.locator('#toggleSide').click();await page.locator('#userBtn').click();await page.locator('#openSettings').click()
        await page.locator('#displayNamePref').fill('Cat Friend');await page.locator('#displayNamePref').press('Tab')
        await page.wait_for_function("S.settings.display_name === 'Cat Friend'")
        await page.locator('#defaultReasoningPref').select_option('low')
        await page.locator('#defaultWebPref').click();await page.locator('#defaultAppsPref').click()
        await page.locator('#autoScrollPref').click();await page.locator('#suggestionsPref').click()
        await page.locator('#timeFormatPref').select_option('24h')
        await page.wait_for_function("S.settings.time_format === '24h' && S.settings.suggestions_enabled === false")
        await page.locator('#settingsModal [data-close]').click()
        assert 'Cat Friend' in await page.locator('.home-greeting').inner_text()
        assert not await page.locator('.suggest').is_visible()
        assert await page.evaluate("fmtClock('13:05')")=='13:05'
        await page.evaluate("S.settings.time_format='12h'")
        assert await page.evaluate("fmtClock('13:05')")=='1:05 PM'
        await page.evaluate("S.settings.time_format='24h'")
        await page.evaluate("document.getElementById('scroll').innerHTML='<div style=\"height:3000px\"></div>';document.getElementById('scroll').scrollTop=0;scrollDown(true)")
        assert await page.locator('#scroll').evaluate('(el)=>el.scrollTop')==0
        await page.reload();await page.locator('#input').wait_for()
        assert 'Cat Friend' in await page.locator('.home-greeting').inner_text()
        assert await page.evaluate("prefs.reasoning_level === 'low' && prefs.web === false && prefs.mcp === false")
        assert not await page.locator('.suggest').is_visible()
        await page.locator('#toggleSide').click();await page.locator('#newChat').click()
        assert await page.locator('#thinkLevelLabel').inner_text()=='Low'
        assert not await page.locator('#webToggle').evaluate("el=>el.classList.contains('on')")
        await context.close();await browser.close()
        print('PASS: display name, saved reasoning/tools defaults, disabled auto-scroll, hidden suggestions, 12/24-hour formatting, and persistence after reload.')

if __name__=='__main__':asyncio.run(main())
