"""Built-in tools: web search (ddgs) and fetching a page as text."""
import ipaddress
import re
import socket
import urllib.parse
import urllib.request
from html.parser import HTMLParser

from ddgs import DDGS

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"
MAX_PAGE_CHARS = 8000


def web_search(query: str, max_results: int = 6, news: bool = False):
    with DDGS() as d:
        if news:
            rows = d.news(query, max_results=max_results)
            return [{"title": r.get("title"), "url": r.get("url"), "snippet": r.get("body"),
                     "date": r.get("date"), "source": r.get("source")} for r in rows]
        rows = d.text(query, max_results=max_results)
        return [{"title": r.get("title"), "url": r.get("href"), "snippet": r.get("body")} for r in rows]


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form", "aside", "iframe", "template", "button"}
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article", "pre", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.skip, self.title, self._in_title = [], 0, "", False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in self.BLOCK:
            self.parts.append("\n")
        if tag in ("h1", "h2", "h3") and not self.skip:
            self.parts.append("## ")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self.skip:
            self.parts.append(data)

    def text(self):
        t = "".join(self.parts)
        t = re.sub(r"[ \t\r\f\v]+", " ", t)
        t = re.sub(r"\n\s*\n+", "\n\n", t)
        return t.strip()


def _is_public(host: str) -> bool:
    """Refuse localhost / LAN addresses."""
    try:
        for info in socket.getaddrinfo(host, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        return True
    except Exception:
        return False


def fetch_page(url: str):
    p = urllib.parse.urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("Only http(s) URLs are allowed")
    if not _is_public(p.hostname):
        raise ValueError("Refusing to fetch a local/private address")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,text/plain,*/*"})
    with urllib.request.urlopen(req, timeout=15) as r:
        ctype = r.headers.get("Content-Type", "")
        raw = r.read(3_000_000)
        final_url = r.geturl()
    charset = re.search(r"charset=([\w-]+)", ctype)
    html = raw.decode(charset.group(1) if charset else "utf-8", errors="replace")
    if "html" in ctype or html.lstrip().startswith("<"):
        ex = _TextExtractor()
        ex.feed(html)
        title, text = ex.title.strip(), ex.text()
    elif ctype.startswith("text/") or "json" in ctype:
        title, text = "", html
    else:
        raise ValueError(f"Unsupported content type: {ctype}")
    if len(text) < 200:
        raise ValueError("The page has almost no readable text (it probably needs JavaScript). Try another result.")
    return {"url": final_url, "title": title, "text": text[:MAX_PAGE_CHARS], "truncated": len(text) > MAX_PAGE_CHARS}
