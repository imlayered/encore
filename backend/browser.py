"""A real web browser that agents drive and the user watches and takes over: headless Chromium through Playwright.

Each user has one browser (a Chromium context with its own cookies and tabs), shared by their chats and coding
sessions. Agents use it through the browser tool: every action answers with a snapshot of the page, its
clickable and typable elements numbered so the next action can name them. The dashboard's browser panel shows
the active tab live (a CDP screencast) and sends the user's clicks, scrolls and keys to it, so the user can
watch, take over (say, to sign in) and hand back at any time.

Cookies are saved when a browser closes (after a while unused), so sign-ins last. Browsers of users who aren't
admins can't open private or local addresses, the same rule as open_url.

Needs `pip install playwright` and `python -m playwright install --with-deps chromium` on the encore server
(the Docker image has both unless built with INSTALL_BROWSER=false).
"""
import asyncio
import base64
import ipaddress
import json
import logging
import re
import socket
import time
from urllib.parse import urlsplit

from . import db

VIEWPORT = {"width": 1280, "height": 800}
IDLE_SECONDS = 15 * 60           # a browser nobody used or watched for this long is closed
MAX_OPEN = 6                     # browsers open at once on the server; each one is a few hundred MB
CALLS_PER_REPLY = 60             # browser actions one reply may make (apart from the other tools' limit)
MAX_ELEMENTS = 120
TEXT_CHARS = 5000
ACTION_MS = 8000
NAV_MS = 25000
INSTALL_HINT = ("The browser isn't installed on this encore server. Install it with: pip install playwright && "
                "python -m playwright install --with-deps chromium (or rebuild the Docker image).")


class BrowserError(Exception):
    pass


TOOL = {"type": "function", "function": {
    "name": "browser",
    "description": "Use a real web browser that the user can watch and take over. Use it to interact with sites (click, "
                   "fill in forms, use web apps, test a site you're building); use open_url instead just to read a page. "
                   "Every action returns the page afterwards: its URL, tabs, the visible text, and its interactive "
                   "elements numbered like [3]. Refer to elements by that number in the next action.",
    "parameters": {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["open", "click", "type", "select", "press", "scroll", "back", "forward",
                                              "reload", "snapshot", "switch_tab", "close_tab", "wait"],
                   "description": "open a URL; click, type into or select an option of element [ref]; press a key "
                                  "(Enter, Tab, Escape, ArrowDown, Control+a...); scroll up or down; back/forward/reload; "
                                  "snapshot to look at the page again; switch_tab/close_tab by tab number; wait for the "
                                  "page to finish something (seconds)"},
        "url": {"type": "string", "description": "open: the address"},
        "new_tab": {"type": "boolean", "description": "open: in a new tab"},
        "ref": {"type": "integer", "description": "click/type/select/scroll: the element's number from the latest snapshot"},
        "text": {"type": "string", "description": "type: the text (replaces what's in the field); select: the option"},
        "submit": {"type": "boolean", "description": "type: press Enter afterwards"},
        "key": {"type": "string", "description": "press: the key or combination"},
        "direction": {"type": "string", "enum": ["down", "up"], "description": "scroll: which way (default down)"},
        "tab": {"type": "integer", "description": "switch_tab/close_tab: the tab number"},
        "seconds": {"type": "number", "description": "wait: how long, at most 10"}},
        "required": ["action"]}}}

PROMPT = ("You also have a real web browser (the browser tool) that the user can watch and take over. Use it when you need "
          "to do something on a site rather than just read it: click through it, fill in forms, use a web app, or check a "
          "site you built. It keeps the user's sign-ins. Never type passwords, payment or identity details: when a site "
          "needs them, ask the user to do that part in the browser panel and tell you when they're done.")

# Runs in the page: number the interactive elements (data-encore-ref) and collect the visible text.
_SNAPSHOT_JS = r"""
([maxEls, maxText]) => {
  document.querySelectorAll('[data-encore-ref]').forEach(e => e.removeAttribute('data-encore-ref'));
  const vh = innerHeight, clean = s => (s || '').replace(/\s+/g, ' ').trim(), cut = (s, n) => s.length > n ? s.slice(0, n - 1) + '…' : s;
  const sel = 'a[href],button,input:not([type=hidden]),select,textarea,summary,[role=button],[role=link],[role=checkbox],' +
    '[role=radio],[role=tab],[role=menuitem],[role=option],[role=switch],[role=combobox],[role=textbox],[role=searchbox],' +
    '[contenteditable=""],[contenteditable=true],[onclick]';
  const roleOf = el => {
    const r = el.getAttribute('role'); if (r) return r;
    const t = el.tagName;
    if (t === 'A') return 'link';
    if (t === 'BUTTON' || t === 'SUMMARY') return 'button';
    if (t === 'SELECT') return 'select';
    if (t === 'TEXTAREA') return 'textbox';
    if (t === 'INPUT') {
      const ty = (el.type || 'text').toLowerCase();
      return {checkbox: 'checkbox', radio: 'radio', submit: 'button', button: 'button', reset: 'button', image: 'button',
              range: 'slider', file: 'file picker', text: 'textbox'}[ty] || ty + ' field';
    }
    return el.isContentEditable ? 'textbox' : 'clickable';
  };
  const nameOf = el => {
    const al = el.getAttribute('aria-label'); if (clean(al)) return al;
    const lb = el.getAttribute('aria-labelledby');
    if (lb) { const t = lb.split(/\s+/).map(id => document.getElementById(id)?.innerText || '').join(' '); if (clean(t)) return t; }
    if (el.labels && el.labels.length) { const t = [...el.labels].map(l => l.innerText).join(' '); if (clean(t)) return t; }
    if (el.tagName === 'INPUT' && ['submit', 'button', 'reset'].includes(el.type)) return el.value;
    if (!['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName)) { const t = el.innerText; if (clean(t)) return t; }
    return el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('alt') ||
      el.querySelector?.('img[alt]')?.alt || el.getAttribute('name') || '';
  };
  const found = [];
  let i = 0;
  for (const el of document.querySelectorAll(sel)) {
    i++;
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1 || !el.checkVisibility({visibilityProperty: true, opacityProperty: true})) continue;
    if (el.closest('[aria-hidden=true]') || (el.tagName !== 'A' && el.parentElement?.closest(sel + ':not(a)') && !el.matches('input,select,textarea'))) continue;
    found.push({el, i, dist: r.bottom < 0 ? -r.bottom : r.top > vh ? r.top - vh : 0, where: r.bottom < 0 ? 'above' : r.top > vh ? 'below' : ''});
  }
  const picked = found.slice().sort((a, b) => a.dist - b.dist).slice(0, maxEls).sort((a, b) => a.i - b.i);
  const els = picked.map(({el, where}, n) => {
    el.setAttribute('data-encore-ref', n + 1);
    const role = roleOf(el), item = {ref: n + 1, role, name: cut(clean(nameOf(el)), 80)};
    if (where) item.where = where;
    if (el.disabled || el.getAttribute('aria-disabled') === 'true') item.disabled = true;
    if (role === 'checkbox' || role === 'radio' || role === 'switch')
      item.checked = el.checked ?? el.getAttribute('aria-checked') === 'true';
    else if (el.tagName === 'SELECT') {
      item.value = cut(clean(el.selectedOptions[0]?.text), 60);
      item.options = [...el.options].slice(0, 12).map(o => cut(clean(o.text), 40));
    } else if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA')
      item.value = el.type === 'password' ? (el.value ? '••••' : '') : cut(el.value || '', 100);
    if (role === 'link') { const h = el.getAttribute('href') || ''; if (h && !h.startsWith('javascript:')) item.href = cut(h, 100); }
    return item;
  });
  const blocks = 'p,li,h1,h2,h3,h4,h5,h6,tr,dt,dd,blockquote,pre,figcaption,td,th,label,button,option,legend';
  const walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT);
  let text = '', node, lastBlock = null;
  while ((node = walker.nextNode()) && text.length < maxText) {
    const t = clean(node.nodeValue), p = node.parentElement;
    if (!t || !p || /^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE)$/.test(p.tagName)) continue;
    const r = p.getBoundingClientRect();
    if (r.bottom < 0 || r.top > vh * 1.5 || r.width < 1 || !p.checkVisibility()) continue;
    const block = p.closest(blocks) || p.parentElement;
    text += (text && block !== lastBlock ? '\n' : text ? ' ' : '') + t;
    lastBlock = block;
  }
  const height = Math.max(document.documentElement.scrollHeight, document.body?.scrollHeight || 0);
  return {els, more: Math.max(0, found.length - picked.length), text: text.slice(0, maxText), y: Math.round(scrollY), vh, height,
          frames: document.querySelectorAll('iframe').length};
}
"""


# ------------------------------------------------------------------ the engine (one Chromium for the server)
_pw = None
_chromium = None
_ok: bool | None = None          # None until the first probe; then whether Chromium starts
_probed = 0.0
_problem = ""
_engine_lock: asyncio.Lock | None = None
sessions: dict[int, "Session"] = {}
_watchers: dict[int, set] = {}


def _lock() -> asyncio.Lock:
    global _engine_lock
    if _engine_lock is None:
        _engine_lock = asyncio.Lock()
    return _engine_lock


def available() -> bool:
    """Whether agents get the browser tool (known after probe(), which the server runs at startup)."""
    return bool(_ok)


def problem() -> str:
    return "" if _ok else (_problem or INSTALL_HINT)


async def probe(force: bool = False) -> bool:
    """Start Chromium once to learn whether the browser works here. Retried at most once a minute."""
    global _ok, _probed, _problem
    if _ok or (not force and _probed and time.time() - _probed < 60):
        return bool(_ok)
    _probed = time.time()
    try:
        await _engine()
        _ok, _problem = True, ""
    except BrowserError as exc:
        _ok, _problem = False, str(exc)
    return _ok


async def _engine():
    global _pw, _chromium
    async with _lock():
        if _chromium is not None and _chromium.is_connected():
            return _chromium
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            raise BrowserError(INSTALL_HINT) from None
        try:
            if _pw is None:
                _pw = await async_playwright().start()
            _chromium = await _pw.chromium.launch(args=["--disable-dev-shm-usage"])
        except Exception as exc:  # noqa: BLE001
            logging.warning("Could not start Chromium for the browser: %s", exc)
            if _pw is not None:
                try:
                    await _pw.stop()
                except Exception:  # noqa: BLE001
                    pass
                _pw = None
            raise BrowserError(INSTALL_HINT if "Executable doesn't exist" in str(exc) or "install" in str(exc)
                               else f"Chromium didn't start: {str(exc).splitlines()[0][:300]}") from None
        return _chromium


async def shutdown():
    global _pw, _chromium
    for uid in list(sessions):
        await close(uid)
    if _chromium is not None:
        try:
            await _chromium.close()
        except Exception:  # noqa: BLE001
            pass
    if _pw is not None:
        try:
            await _pw.stop()
        except Exception:  # noqa: BLE001
            pass
    _pw = _chromium = None


async def reaper():
    """Close browsers nobody has used or watched for a while (their cookies are saved), then Chromium itself."""
    while True:
        await asyncio.sleep(60)
        now = time.time()
        for uid, s in list(sessions.items()):
            if not _watchers.get(uid) and now - s.used > IDLE_SECONDS and not s.lock.locked():
                await close(uid)
        if not sessions and _chromium is not None:     # it starts again in a second when needed
            async with _lock():
                if not sessions and _chromium is not None:
                    try:
                        await _chromium.close()
                    except Exception:  # noqa: BLE001
                        pass
                    globals()["_chromium"] = None


# ------------------------------------------------------------------ addresses
_host_cache: dict[str, tuple[float, bool]] = {}


async def _private(host: str | None) -> bool:
    if not host:
        return False
    hit = _host_cache.get(host)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None)
        ips = [ipaddress.ip_address(i[4][0].split("%")[0]) for i in infos]
        private = any(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified
                      for ip in ips)
    except (OSError, ValueError, socket.gaierror):
        private = False     # it won't load anyway
    _host_cache[host] = (time.time(), private)
    return private


async def _guard(route):
    parts = urlsplit(route.request.url)
    if parts.scheme in ("http", "https", "ws", "wss") and await _private(parts.hostname):
        await route.abort("blockedbyclient")
    else:
        await route.continue_()


def _normalize_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        raise BrowserError("Give a URL to open.")
    if url == "about:blank":
        return url
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        url = ("http://" if re.match(r"^(localhost|127\.|\[?::1|\d+\.\d+\.\d+\.\d+)(:|/|$)", url) else "https://") + url
    if urlsplit(url).scheme not in ("http", "https"):
        raise BrowserError("The browser only opens http and https addresses.")
    return url


def _is_admin(user_id: int) -> bool:
    row = db.one("SELECT is_admin FROM users WHERE id=?", user_id)
    return bool(row and row["is_admin"])


def _state_file(user_id: int):
    return db.DB_PATH.parent / "browser" / f"{int(user_id)}.json"


# ------------------------------------------------------------------ one user's browser
class Session:
    def __init__(self, user_id: int, context, admin: bool):
        self.user_id, self.context, self.admin = user_id, context, admin
        self.page = None
        self.lock = asyncio.Lock()            # one agent action at a time
        self.cast_lock = asyncio.Lock()
        self.used = time.time()
        self.busy = ""                        # what an agent is doing right now, for the panel
        self.dialog = ""                      # the last alert/confirm a page showed, for the next snapshot
        self.names: dict[int, str] = {}       # element names from the latest snapshot, to describe actions
        self.frame = None                     # the latest screencast frame, for new watchers
        self.frames = 0                       # screencast frames so far
        self.cdp = self.cast_page = None
        self.closed = False
        context.on("page", self._on_page)

    # --- tabs
    def tabs(self) -> list:
        return [p for p in self.context.pages if not p.is_closed()]

    def _on_page(self, page):
        self.page = page
        page.on("dialog", lambda d: asyncio.ensure_future(self._on_dialog(d)))
        page.on("framenavigated", lambda f: f == page.main_frame and self._changed())
        page.on("load", lambda _: self._changed())
        page.on("close", lambda _: self._on_close(page))
        self._changed()

    def _on_close(self, page):
        if self.closed:
            return
        if self.page is page:
            tabs = self.tabs()
            self.page = tabs[-1] if tabs else None
        self._changed()

    async def _on_dialog(self, dialog):
        self.dialog = f"The page showed a {dialog.type} dialog: {dialog.message[:300]!r} (encore " + \
            ("dismissed it)" if dialog.type == "prompt" else "accepted it)")
        try:
            await (dialog.dismiss() if dialog.type == "prompt" else dialog.accept())
        except Exception:  # noqa: BLE001
            pass

    async def active(self):
        if self.page is None or self.page.is_closed():
            tabs = self.tabs()
            self.page = tabs[-1] if tabs else await self.context.new_page()
        return self.page

    # --- the live view
    def _changed(self):
        if not self.closed:
            asyncio.ensure_future(self.publish())

    async def state(self) -> dict:
        tabs = []
        for n, p in enumerate(self.tabs(), 1):
            try:
                title = await asyncio.wait_for(p.title(), 2)
            except Exception:  # noqa: BLE001
                title = ""
            tabs.append({"n": n, "title": title, "url": p.url, "active": p is self.page})
        cur = next((t for t in tabs if t["active"]), {"title": "", "url": ""})
        return {"t": "state", "open": True, "url": cur["url"], "title": cur["title"], "tabs": tabs, "busy": self.busy,
                "viewport": VIEWPORT}

    async def publish(self):
        if not _watchers.get(self.user_id):
            return
        _push(self.user_id, await self.state())
        await self.cast()

    async def cast(self):
        """Screencast the active tab while someone watches."""
        async with self.cast_lock:
            want = self.page if _watchers.get(self.user_id) and self.page is not None and not self.page.is_closed() and not self.closed else None
            if want is self.cast_page:
                return
            if self.cdp is not None:
                try:
                    await self.cdp.send("Page.stopScreencast")
                    await self.cdp.detach()
                except Exception:  # noqa: BLE001
                    pass
                self.cdp = self.cast_page = None
            if want is None:
                return
            try:
                cdp = await self.context.new_cdp_session(want)
                cdp.on("Page.screencastFrame", lambda e: self._on_frame(cdp, e))
                await cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 70, "maxWidth": VIEWPORT["width"],
                                                        "maxHeight": VIEWPORT["height"]})
                self.cdp, self.cast_page = cdp, want
                # The screencast only sends a frame when something changes: show the tab as it is now, unless a
                # newer frame came while the screenshot was taken (an agent may be clicking right now).
                seen = self.frames
                shot = await want.screenshot(type="jpeg", quality=70, timeout=5000)
                if self.frames == seen:
                    self.frame = base64.b64encode(shot).decode()
                    _push(self.user_id, {"t": "frame", "d": self.frame}, droppable=True)
            except Exception:  # noqa: BLE001
                logging.debug("screencast failed", exc_info=True)

    def _on_frame(self, cdp, event):
        asyncio.ensure_future(cdp.send("Page.screencastFrameAck", {"sessionId": event["sessionId"]}))
        if cdp is self.cdp:
            self.frames += 1
            self.frame = event["data"]
            _push(self.user_id, {"t": "frame", "d": event["data"]}, droppable=True)

    # --- what the agent sees
    async def snapshot(self) -> str:
        page = await self.active()
        try:
            data = await page.evaluate(_SNAPSHOT_JS, [MAX_ELEMENTS, TEXT_CHARS])
        except Exception as exc:  # noqa: BLE001  (navigating, a crashed tab...)
            await asyncio.sleep(1)
            try:
                data = await page.evaluate(_SNAPSHOT_JS, [MAX_ELEMENTS, TEXT_CHARS])
            except Exception:  # noqa: BLE001
                return f"URL: {page.url}\n(The page couldn't be read right now: {str(exc).splitlines()[0][:200]}. Try snapshot again.)"
        self.names = {e["ref"]: e["name"] or f"the {e['role']}" for e in data["els"]}
        tabs = self.tabs()
        try:
            title = await asyncio.wait_for(page.title(), 2)
        except Exception:  # noqa: BLE001
            title = ""
        lines = [f"Tab {tabs.index(page) + 1 if page in tabs else 1} of {len(tabs)}: {title or '(no title)'}", f"URL: {page.url}"]
        if len(tabs) > 1:
            lines.append("Other tabs: " + "; ".join(f"[{n}] {p.url[:80]}" for n, p in enumerate(tabs, 1) if p is not page))
        if self.dialog:
            lines.append(self.dialog)
            self.dialog = ""
        height, vh, y = data["height"], data["vh"], data["y"]
        if height > vh * 1.2:
            pct = round(100 * y / max(1, height - vh))
            lines.append(f"Scrolled {min(pct, 100)}% down the page" + (" (more below)" if y + vh < height - 5 else " (at the bottom)"))
        lines.append("")
        if data["els"]:
            lines.append("Interactive elements:")
            for e in data["els"]:
                line = f"[{e['ref']}] {e['role']} {json.dumps(e['name'], ensure_ascii=False)}"
                if "value" in e:
                    line += f" value={json.dumps(e['value'], ensure_ascii=False)}"
                if "options" in e:
                    line += " options: " + " | ".join(e["options"])
                if "checked" in e:
                    line += " (checked)" if e["checked"] else " (not checked)"
                if e.get("href"):
                    line += f" -> {e['href']}"
                if e.get("disabled"):
                    line += " (disabled)"
                if e.get("where"):
                    line += f" ({e['where']})"
                lines.append(line)
            if data["more"]:
                lines.append(f"(and {data['more']} more further away on the page; scroll to see them)")
        else:
            lines.append("No interactive elements found.")
        if data["frames"]:
            lines.append(f"(The page has {data['frames']} embedded frame(s) whose contents aren't listed.)")
        lines += ["", "Visible text:", data["text"] or "(none)"]
        return "\n".join(lines)

    # --- agent actions
    async def _element(self, ref):
        try:
            ref = int(ref)
        except (TypeError, ValueError):
            raise BrowserError("Give the element's number (ref) from the latest snapshot.") from None
        loc = (await self.active()).locator(f'[data-encore-ref="{ref}"]').first
        if not await loc.count():
            raise BrowserError(f"There's no element [{ref}] on the page now. Use the numbers from the latest snapshot below.")
        return loc

    async def settle(self):
        page = await self.active()
        for state, ms in (("domcontentloaded", 10000), ("networkidle", 2500)):
            try:
                await page.wait_for_load_state(state, timeout=ms)
            except Exception:  # noqa: BLE001
                pass

    async def goto(self, url: str, new_tab=False, wait="domcontentloaded"):
        url = _normalize_url(url)
        if not self.admin and url != "about:blank" and await _private(urlsplit(url).hostname):
            raise BrowserError("That's a private or local address. Only an admin's browser can open those.")
        if new_tab:
            page = self.page = await self.context.new_page()
        else:
            page = await self.active()
        try:
            await page.goto(url, wait_until=wait, timeout=NAV_MS)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc).splitlines()[0]
            if "ERR_BLOCKED_BY_CLIENT" in msg:
                raise BrowserError("That page redirected to a private or local address, which only an admin's browser can open.") from None
            if "Timeout" not in msg:
                raise BrowserError(f"Couldn't open {url}: {msg[:300]}") from None

    async def act(self, action: str, args: dict) -> str:
        page = await self.active()
        before = len(self.context.pages)
        note = await self._act(page, action, args)
        if action in ("click", "press", "type"):
            # A link with target=_blank opens a tab a moment after the click: look at that tab, as the user would.
            for _ in range(10):
                if len(self.context.pages) > before:
                    break
                await asyncio.sleep(0.1)
            if len(self.context.pages) > before:
                self.page = self.context.pages[-1]
                await self.settle()
        return note

    async def _act(self, page, action: str, args: dict) -> str:
        if action == "open":
            await self.goto(str(args.get("url") or ""), bool(args.get("new_tab")))
            await self.settle()
        elif action == "click":
            if args.get("ref") is None and args.get("x") is not None:
                await page.mouse.click(float(args["x"]), float(args.get("y") or 0))
            else:
                await (await self._element(args.get("ref"))).click(timeout=ACTION_MS)
            await self.settle()
        elif action == "type":
            loc, text = await self._element(args.get("ref")), str(args.get("text") or "")
            try:
                await loc.fill(text, timeout=ACTION_MS)
            except Exception:  # noqa: BLE001   (not a plain field: click it and type)
                await loc.click(timeout=ACTION_MS)
                await page.keyboard.type(text)
            if args.get("submit"):
                await page.keyboard.press("Enter")
                await self.settle()
        elif action == "select":
            loc, choice = await self._element(args.get("ref")), str(args.get("text") or args.get("value") or "")
            try:
                await loc.select_option(label=choice, timeout=ACTION_MS)
            except Exception:  # noqa: BLE001
                await loc.select_option(choice, timeout=ACTION_MS)
            await self.settle()
        elif action == "press":
            key = str(args.get("key") or "").strip()
            if not key:
                raise BrowserError("Say which key to press.")
            await page.keyboard.press(key)
            await self.settle()
        elif action == "scroll":
            if args.get("ref") is not None:
                await (await self._element(args["ref"])).scroll_into_view_if_needed(timeout=ACTION_MS)
            else:
                await page.mouse.move(VIEWPORT["width"] / 2, VIEWPORT["height"] / 2)
                await page.mouse.wheel(0, (-1 if args.get("direction") == "up" else 1) * VIEWPORT["height"] * 0.8)
            await asyncio.sleep(0.4)
        elif action in ("back", "forward"):
            moved = await (page.go_back if action == "back" else page.go_forward)(wait_until="domcontentloaded", timeout=NAV_MS)
            if moved is None and page.url in ("", "about:blank"):
                return f"There's no page to go {action} to."
            await self.settle()
        elif action == "reload":
            await page.reload(wait_until="domcontentloaded", timeout=NAV_MS)
            await self.settle()
        elif action in ("switch_tab", "close_tab"):
            tabs = self.tabs()
            n = args.get("tab")
            target = page if n is None and action == "close_tab" else None
            if target is None:
                try:
                    target = tabs[int(n) - 1]
                except (TypeError, ValueError, IndexError):
                    raise BrowserError(f"There's no tab {n}; there are {len(tabs)}.") from None
            if action == "switch_tab":
                self.page = target
                await target.bring_to_front()
                self._changed()
            else:
                await target.close()
                await self.active()
        elif action == "wait":
            try:
                secs = float(args.get("seconds") or 2)
            except (TypeError, ValueError):
                secs = 2
            await asyncio.sleep(max(0.0, min(secs, 10)))
        elif action != "snapshot":
            raise BrowserError(f"Unknown browser action {action!r}.")
        return ""


# ------------------------------------------------------------------ opening and closing
async def get(user_id: int, create: bool = True) -> Session | None:
    s = sessions.get(user_id)
    if (s and not s.closed) or not create:
        return s if s and not s.closed else None
    async with _lock():
        s = sessions.get(user_id)
        if s and not s.closed:
            return s
        if len(sessions) >= MAX_OPEN:
            idle = sorted((x for uid, x in sessions.items() if not _watchers.get(uid) and not x.lock.locked()), key=lambda x: x.used)
            if not idle:
                raise BrowserError("Too many browsers are open on this server right now. Try again in a few minutes.")
            await _close(idle[0])
    engine = await _engine()
    async with _lock():
        s = sessions.get(user_id)
        if s and not s.closed:
            return s
        saved = _state_file(user_id)
        try:
            storage = json.loads(saved.read_text()) if saved.exists() else None
        except (OSError, ValueError):
            storage = None
        ua = f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{engine.version} Safari/537.36"
        context = await engine.new_context(viewport=VIEWPORT, accept_downloads=False, storage_state=storage, user_agent=ua)
        admin = _is_admin(user_id)
        if not admin:
            await context.route("**/*", _guard)
        s = sessions[user_id] = Session(user_id, context, admin)
    await s.active()
    return s


async def _close(s: Session):
    s.closed = True
    sessions.pop(s.user_id, None)
    try:
        path = _state_file(s.user_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(await s.context.storage_state()))
        path.chmod(0o600)
    except Exception:  # noqa: BLE001
        logging.debug("could not save browser cookies", exc_info=True)
    try:
        await s.context.close()
    except Exception:  # noqa: BLE001
        pass
    _push(s.user_id, {"t": "state", "open": False})


async def close(user_id: int):
    s = sessions.get(user_id)
    if s:
        await _close(s)


# ------------------------------------------------------------------ the dashboard's view
def _push(user_id: int, event: dict, droppable: bool = False):
    data = f"data: {json.dumps(event)}\n\n"
    for q in list(_watchers.get(user_id, ())):
        if q.full():
            if not droppable:      # keep state changes: make room by dropping an old frame
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            else:
                continue
        try:
            q.put_nowait(data)
        except asyncio.QueueFull:
            pass


async def watch(user_id: int) -> asyncio.Queue:
    q = asyncio.Queue(maxsize=4)
    _watchers.setdefault(user_id, set()).add(q)
    s = await get(user_id, create=False)
    if s:
        s.used = time.time()
        q.put_nowait(f"data: {json.dumps(await s.state())}\n\n")
        if s.frame:
            q.put_nowait(f"data: {json.dumps({'t': 'frame', 'd': s.frame})}\n\n")
        await s.cast()
    else:
        q.put_nowait(f"data: {json.dumps(await public_state(user_id))}\n\n")
    return q


async def unwatch(user_id: int, q):
    watchers = _watchers.get(user_id)
    if watchers:
        watchers.discard(q)
        if not watchers:
            _watchers.pop(user_id, None)
    s = sessions.get(user_id)
    if s:
        s.used = time.time()
        await s.cast()


async def public_state(user_id: int) -> dict:
    s = await get(user_id, create=False)
    if s:
        return await s.state()
    if not _ok:
        await probe()
    return {"t": "state", "open": False, "available": available(), "problem": problem(), "viewport": VIEWPORT}


KEY_RE = re.compile(r"^((Control|Alt|Shift|Meta)\+)*([\x21-\x7e]|Space|[A-Z][A-Za-z0-9]{1,15})$")


async def user_input(user_id: int, ev: dict):
    """A click, scroll, key or navigation from the dashboard's browser panel."""
    kind = ev.get("kind")
    s = await get(user_id, create=kind in ("open", "new_tab"))
    if s is None:
        raise BrowserError("The browser isn't open. Enter an address to open it.")
    s.used = time.time()
    page = await s.active()
    x = max(0.0, min(float(ev.get("x") or 0), VIEWPORT["width"]))
    y = max(0.0, min(float(ev.get("y") or 0), VIEWPORT["height"]))
    button = ev.get("button") if ev.get("button") in ("left", "right", "middle") else "left"
    if kind == "move":
        await page.mouse.move(x, y)
    elif kind == "down":
        await page.mouse.move(x, y)
        await page.mouse.down(button=button, click_count=max(1, min(int(ev.get("count") or 1), 3)))
    elif kind == "up":
        await page.mouse.move(x, y)
        await page.mouse.up(button=button, click_count=max(1, min(int(ev.get("count") or 1), 3)))
    elif kind == "wheel":
        await page.mouse.move(x, y)
        await page.mouse.wheel(max(-5000, min(float(ev.get("dx") or 0), 5000)), max(-5000, min(float(ev.get("dy") or 0), 5000)))
    elif kind == "key":
        key = str(ev.get("key") or "")
        if not KEY_RE.match(key):
            raise BrowserError("Unknown key.")
        await page.keyboard.press(key)
    elif kind == "text":
        text = str(ev.get("text") or "")[:5000]
        await (page.keyboard.type(text) if len(text) <= 64 else page.keyboard.insert_text(text))
    elif kind in ("open", "new_tab"):
        await s.goto(str(ev.get("url") or ("about:blank" if kind == "new_tab" else "")), new_tab=kind == "new_tab", wait="commit")
    elif kind in ("back", "forward", "reload"):
        try:
            await {"back": page.go_back, "forward": page.go_forward, "reload": page.reload}[kind](wait_until="commit", timeout=NAV_MS)
        except Exception:  # noqa: BLE001
            pass
    elif kind in ("switch_tab", "close_tab"):
        await s.act(kind, {"tab": ev.get("tab")})
    else:
        raise BrowserError("Unknown input.")


# ------------------------------------------------------------------ the agent tool
def describe(user_id: int | None, args: dict) -> str:
    """A short label for an agent's browser action, e.g. 'Click “Sign in”'."""
    s = sessions.get(user_id)
    action = str(args.get("action") or "snapshot")
    ref = args.get("ref")
    try:
        name = (s.names.get(int(ref)) if s and ref is not None else None) or (f"[{ref}]" if ref is not None else "")
    except (TypeError, ValueError):
        name = f"[{ref}]"
    what = name if not name or name.startswith(("[", "the ")) else f"“{name}”"
    host = urlsplit(_safe_url(args.get("url"))).hostname or str(args.get("url") or "")
    return {
        "open": f"Open {host}" + (" in a new tab" if args.get("new_tab") else ""),
        "click": f"Click {what}" if what else "Click",
        "type": f"Type into {what}".strip(),
        "select": f"Choose “{args.get('text') or args.get('value') or ''}” in {what}",
        "press": f"Press {args.get('key') or ''}",
        "scroll": f"Scroll to {what}" if ref is not None else f"Scroll {'up' if args.get('direction') == 'up' else 'down'}",
        "back": "Go back", "forward": "Go forward", "reload": "Reload the page", "snapshot": "Look at the page",
        "switch_tab": f"Switch to tab {args.get('tab')}", "close_tab": "Close a tab", "wait": "Wait for the page",
    }.get(action, f"Browser: {action}")


def _safe_url(url) -> str:
    try:
        return _normalize_url(str(url or ""))
    except BrowserError:
        return ""


async def run_tool(user_id: int | None, args: dict, step: dict) -> str:
    """Run one browser action for an agent. Fills `step` (label, url, title, error) for the dashboard."""
    action = str(args.get("action") or "snapshot")
    step.update(type="browser", action=action, label=describe(user_id, args) if user_id is not None else action)
    if user_id is None:
        step["error"] = "The browser needs a signed-in user"
        return "Error: the browser isn't available here."
    try:
        s = await get(user_id)
    except BrowserError as exc:
        step["error"] = str(exc)
        return f"Error: {exc}"
    async with s.lock:
        s.used = time.time()
        s.busy = step["label"]
        asyncio.ensure_future(s.publish())
        note = ""
        try:
            note = await s.act(action, args)
        except BrowserError as exc:
            step["error"] = str(exc)
            note = f"Error: {exc}"
        except Exception as exc:  # noqa: BLE001   (Playwright: timeouts, detached elements...)
            first = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            step["error"] = first[:300]
            note = f"Error: {first[:500]}"
        finally:
            s.busy = ""
        if s.closed:
            return note or "The browser was closed."
        snap = await s.snapshot()
        page = await s.active()
        step["url"] = page.url
        try:
            step["title"] = (await asyncio.wait_for(page.title(), 2))[:200]
        except Exception:  # noqa: BLE001
            pass
        s.used = time.time()
        asyncio.ensure_future(s.publish())
    return (note + "\n\n" if note else "") + snap
