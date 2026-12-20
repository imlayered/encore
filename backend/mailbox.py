"""Read-only email over IMAP, for check-ins. The folder is opened read-only, so nothing is marked read,
moved or deleted, and there's no way to send. Gmail, Outlook, iCloud and Fastmail need an app password."""
import asyncio
import email
import email.policy
import email.utils
import html
import imaplib
import re
import ssl
from datetime import datetime, timedelta, timezone

TIMEOUT = 20
MAX_BODY = 6000


def security(cfg: dict) -> str:
    """How the connection is protected: "ssl" (TLS from the start), "starttls" (upgraded after connecting) or "none".
    Older settings had no choice: 143 and Proton Mail Bridge's 1143 meant STARTTLS, anything else TLS."""
    if cfg.get("security") in ("ssl", "starttls", "none"):
        return cfg["security"]
    return "starttls" if int(cfg.get("port") or 993) in (143, 1143) else "ssl"


def _context(cfg: dict) -> ssl.SSLContext:
    context = ssl.create_default_context()
    if cfg.get("verify") is False:
        # A local bridge (Proton Mail Bridge) signs its own certificate; the user chose to accept it.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def _connect(cfg: dict) -> imaplib.IMAP4:
    host, port, how = cfg["host"], int(cfg.get("port") or 993), security(cfg)
    try:
        if how == "ssl":
            box = imaplib.IMAP4_SSL(host, port, ssl_context=_context(cfg), timeout=TIMEOUT)
        else:
            box = imaplib.IMAP4(host, port, timeout=TIMEOUT)
            if how == "starttls":
                box.starttls(ssl_context=_context(cfg))
    except ssl.SSLCertVerificationError as exc:
        raise ValueError("The mail server's certificate isn't trusted. For a local bridge such as Proton Mail Bridge, "
                         "turn on \"Accept its own certificate\".") from exc
    except ssl.SSLError as exc:
        raise ValueError(f"Couldn't set up a secure connection ({exc.reason or exc}). Check the security setting: "
                         "port 993 is usually SSL/TLS, 143 and 1143 STARTTLS.") from exc
    except (TimeoutError, OSError) as exc:
        raise ValueError(f"Couldn't reach {host}:{port} ({exc.strerror or exc}). Check the server and port, and that "
                         "encore's machine can reach it.") from exc
    try:
        box.login(cfg["username"], cfg["password"])
    except imaplib.IMAP4.error as exc:
        box.logout()
        raise ValueError("The mail server refused the sign-in. Many need an app password instead of your usual one.") from exc
    folder = cfg.get("folder") or "INBOX"
    typ, _ = box.select(f'"{folder}"', readonly=True)
    if typ != "OK":
        box.logout()
        raise ValueError(f"There's no folder called {folder!r}")
    return box


def _header(msg, name) -> str:
    return " ".join(str(msg.get(name, "")).split())[:300]


def _text(msg) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        body = part.get_content()
    except (LookupError, ValueError):
        body = part.get_payload(decode=True).decode("utf-8", errors="replace") if part.get_payload(decode=True) else ""
    if part.get_content_type() == "text/html":
        body = re.sub(r"(?is)<(script|style).*?</\1>", " ", body)
        body = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", body)
        body = html.unescape(re.sub(r"<[^>]+>", " ", body))
    body = re.sub(r"[ \t\r\f\v]+", " ", body)
    return re.sub(r"\n\s*\n+", "\n\n", body).strip()


def _list(cfg: dict, days: int, unread_only: bool, query: str, limit: int) -> list[dict]:
    box = _connect(cfg)
    try:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")
        criteria = ["SINCE", since] + (["UNSEEN"] if unread_only else [])
        ascii_query = query and query.isascii()
        if ascii_query:
            criteria += ["TEXT", '"' + query.replace('"', "").replace("\\", "") + '"']
        typ, data = box.uid("SEARCH", None, *criteria)
        uids = (data[0] or b"").split() if typ == "OK" else []
        uids = uids[-max(limit * 3 if query and not ascii_query else limit, 1):]
        if not uids:
            return []
        typ, data = box.uid("FETCH", b",".join(uids).decode(), "(FLAGS BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
        out = []
        for item in data:
            if not isinstance(item, tuple):
                continue
            meta, raw = item[0].decode(errors="replace"), item[1]
            uid = re.search(r"UID (\d+)", meta)
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            entry = {"id": uid.group(1) if uid else "", "from": _header(msg, "From"), "subject": _header(msg, "Subject") or "(no subject)",
                     "date": _header(msg, "Date"), "unread": "\\Seen" not in meta}
            if query and not ascii_query and query.lower() not in (entry["from"] + entry["subject"]).lower():
                continue
            out.append(entry)
        out.sort(key=lambda e: int(e["id"] or 0), reverse=True)
        return out[:limit]
    finally:
        try:
            box.logout()
        except Exception:  # noqa: BLE001
            pass


def _read(cfg: dict, uid: str) -> str:
    if not re.fullmatch(r"\d{1,12}", str(uid)):
        raise ValueError("Give the id of an email from the list")
    box = _connect(cfg)
    try:
        typ, data = box.uid("FETCH", str(uid), "(BODY.PEEK[])")
        raw = next((item[1] for item in data or [] if isinstance(item, tuple)), None)
        if typ != "OK" or raw is None:
            raise ValueError("That email isn't there any more")
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        attachments = [p.get_filename() for p in msg.iter_attachments() if p.get_filename()]
        body = _text(msg)
        head = "\n".join(f"{k}: {_header(msg, k)}" for k in ("From", "To", "Cc", "Date", "Subject") if msg.get(k))
        if attachments:
            head += "\nAttachments: " + ", ".join(attachments[:10])
        return head + "\n\n" + (body[:MAX_BODY] + ("\n…(cut)" if len(body) > MAX_BODY else ""))
    finally:
        try:
            box.logout()
        except Exception:  # noqa: BLE001
            pass


async def list_messages(cfg: dict, days: int = 3, unread_only: bool = False, query: str = "", limit: int = 15) -> list[dict]:
    return await asyncio.to_thread(_list, cfg, max(1, min(int(days), 31)), bool(unread_only), str(query or "")[:100],
                                   max(1, min(int(limit), 30)))


async def read_message(cfg: dict, uid: str) -> str:
    return await asyncio.to_thread(_read, cfg, uid)


def describe(messages: list[dict]) -> str:
    return "\n".join(f"- [{m['id']}] {'(unread) ' if m['unread'] else ''}{m['from']} — {m['subject']} ({m['date']})"
                     for m in messages) or "(no emails)"
