import asyncio
from pathlib import Path
from playwright.async_api import async_playwright
from mobile_pwa_check import fixtures

async def main():
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(channel='msedge',headless=True)
        context=await browser.new_context(viewport={'width':390,'height':844},is_mobile=True,has_touch=True,service_workers='block')
        page=await context.new_page();await page.route('**/api/**',fixtures)
        await page.goto('http://127.0.0.1:8080/');await page.locator('#input').wait_for()
        await page.locator('#toggleSide').click();await page.locator('#userBtn').click();await page.locator('#openSettings').click()
        await page.locator('#setTabs [data-tab="about"]').click()
        await page.get_by_role('heading',name='System',exact=True).wait_for()
        assert await page.locator('#settingsModal .about-project a').get_attribute('href')=='https://encore.auri.lol/'
        assert await page.locator('.about-project').get_by_text('Copyright 2026 auri & contributors').is_visible()
        assert await page.locator('#tabPane').evaluate('(el)=>el.scrollWidth <= el.clientWidth')
        await page.locator('#setTabs [data-tab="account"]').click();await page.locator('#nuAdmin').scroll_into_view_if_needed()
        await page.locator('#nuAdmin').check();assert await page.locator('#nuAdmin').is_checked()
        checkbox=await page.locator('#nuAdmin').bounding_box();assert 17<=checkbox['width']<=19
        assert await page.locator('#tabPane').evaluate('(el)=>el.scrollWidth <= el.clientWidth')
        await page.wait_for_timeout(300);await page.screenshot(path=str(Path('data/mobile-add-user.png')))
        await page.set_viewport_size({'width':1280,'height':900});await page.wait_for_timeout(200)
        assert await page.locator('#tabPane').evaluate('(el)=>el.scrollWidth <= el.clientWidth')
        checkbox=await page.locator('#nuAdmin').bounding_box();assert 17<=checkbox['width']<=19
        await page.screenshot(path=str(Path('data/desktop-add-user.png')))
        auth=await context.new_page()
        await auth.route('**/api/auth/status',lambda route:route.fulfill(json={'needs_setup':False}))
        await auth.goto('http://127.0.0.1:8080/');await auth.locator('#auth').wait_for(state='visible')
        assert await auth.locator('#auth .project-credit').is_visible()
        assert await auth.locator('#auth .project-credit').inner_text()=='Encore is open source.\nCopyright 2026 auri & contributors'
        await context.close();await browser.close()
        print('PASS: credits on auth/settings, correct repository links, and Add user layout/admin checkbox at mobile and desktop widths.')

if __name__=='__main__':asyncio.run(main())
