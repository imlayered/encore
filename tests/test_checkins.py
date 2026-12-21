"""Check-ins: calendars from iCal links, settings that keep secrets, and the agent raising and closing items."""
import asyncio
import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from backend import agent, calendars, checkins, db

LA = ZoneInfo("America/Los_Angeles")

ICS = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:standup
DTSTART;TZID=America/Los_Angeles:20261207T093000
DTEND;TZID=America/Los_Angeles:20261207T094500
RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR
EXDATE;TZID=America/Los_Angeles:20261218T093000
SUMMARY:Standup
BEGIN:VALARM
TRIGGER:-PT10M
SUMMARY:not an event
END:VALARM
END:VEVENT
BEGIN:VEVENT
UID:standup
RECURRENCE-ID;TZID=America/Los_Angeles:20261216T093000
DTSTART;TZID=America/Los_Angeles:20261216T110000
DTEND;TZID=America/Los_Angeles:20261216T111500
SUMMARY:Standup (moved)
END:VEVENT
BEGIN:VEVENT
UID:dentist
DTSTART:20261217T180000Z
DURATION:PT1H
SUMMARY:Dentist\\, Dr. Lee
LOCATION:Main St
END:VEVENT
BEGIN:VEVENT
UID:rent
DTSTART;VALUE=DATE:20261101
RRULE:FREQ=MONTHLY;BYDAY=1TU
SUMMARY:Pay rent
END:VEVENT
BEGIN:VEVENT
UID:gone
DTSTART:20261215T170000Z
SUMMARY:Cancelled thing
STATUS:CANCELLED
END:VEVENT
BEGIN:VEVENT
UID:outlook
DTSTART;TZID=Pacific Standard Time:20261215T140000
DTEND;TZID=Pacific Standard Time:20261215T150000
SUMMARY:Review with a long
  folded title
END:VEVENT
END:VCALENDAR
"""


class CalendarTest(unittest.TestCase):
    def events(self, start, days):
        s = datetime.combine(start, datetime.min.time()).replace(tzinfo=LA)
        return calendars.events_between(ICS, s, s + timedelta(days=days), LA, "Work")

    def test_repeats_exceptions_and_moves(self):
        evs = self.events(datetime(2026, 12, 14).date(), 7)
        titles = [(e["start"].astimezone(LA).strftime("%a %d %H:%M"), e["title"]) for e in evs]
        self.assertEqual(titles, [
            ("Mon 14 09:30", "Standup"),
            ("Tue 15 14:00", "Review with a long folded title"),     # a Windows zone name, a folded line
            ("Wed 16 11:00", "Standup (moved)"),                     # the moved one replaces Wednesday's
            ("Thu 17 10:00", "Dentist, Dr. Lee"),
        ])                                                           # Friday's is excepted; the cancelled one is gone

    def test_monthly_nth_weekday_and_all_day(self):
        evs = [e for e in self.events(datetime(2027, 1, 1).date(), 31) if e["title"] == "Pay rent"]
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["start"].date().isoformat(), "2027-01-05")     # the first Tuesday
        self.assertTrue(evs[0]["all_day"])
        self.assertIn("(all day)", calendars.describe(evs, LA))

    def test_links(self):
        self.assertEqual(calendars.normalize_url("webcal://example.com/a.ics"), "https://example.com/a.ics")
        with self.assertRaises(ValueError):
            calendars.normalize_url("file:///etc/passwd")


class _Db(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = patch.object(db, "DB_PATH", Path(self.tmp.name) / "app.db")
        self.db_path.start()
        db.init()
        db.run("INSERT INTO users(id,username,pw_hash,is_admin,created) VALUES(1,'a','x',0,0)")

    def tearDown(self):
        self.db_path.stop()
        self.tmp.cleanup()


class SettingsTest(_Db):
    def test_secrets_stay_on_the_server(self):
        cfg = checkins.update(1, {"email": {"host": "imap.example.com", "username": "me", "password": "app-pass"},
                                  "calendars": [{"name": "Work", "url": "webcal://cal.example.com/secret-token.ics"}],
                                  "times": ["17:00", "09:00"], "enabled": True})
        shown = json.dumps(checkins.public(cfg))
        self.assertNotIn("app-pass", shown)
        self.assertNotIn("secret-token", shown)
        self.assertIn("cal.example.com", shown)
        self.assertEqual(checkins.email_config(cfg)["password"], "app-pass")
        # Saving again without the password or link keeps them.
        cfg = checkins.update(1, {"email": {"host": "imap.example.com", "username": "me"}, "calendars": [{"name": "Job", "keep": 0}]})
        self.assertEqual(checkins.email_config(cfg)["password"], "app-pass")
        self.assertEqual(checkins.public(cfg)["calendars"], [{"name": "Job", "site": "cal.example.com"}])
        self.assertIsNotNone(db.one("SELECT next_run FROM checkin_config WHERE user_id=1")["next_run"])
        with self.assertRaises(ValueError):
            checkins.update(1, {"times": ["25:00"]})


def scripted(replies, rounds):
    async def stream(client, connection, body, local, **kwargs):
        rounds.append(body)
        reply = replies[min(len(rounds), len(replies)) - 1]
        if isinstance(reply, str):
            yield {"choices": [{"delta": {"content": reply}, "finish_reason": "stop"}]}
            return
        yield {"choices": [{"delta": {"tool_calls": [{"index": n, "id": f"c{len(rounds)}_{n}", "function": {
            "name": name, "arguments": json.dumps(args)}} for n, (name, args) in enumerate(reply)]}, "finish_reason": "tool_calls"}]}
    return stream


class RunTest(_Db):
    async def test_a_check_in_raises_and_closes_items(self):
        now = time.time()
        db.run("INSERT INTO chats(id,user_id,title,updated,messages) VALUES(?,?,?,?,?)", "c1", 1, "CSV export", now - 3600,
               [{"role": "user", "content": "add a csv export"}, {"role": "assistant", "content": "Started; I'll finish the tests next.",
                                                                    "plan": [{"text": "write tests", "status": "pending"}]}])
        old = db.run("INSERT INTO checkin_items(user_id,created,updated,kind,title,detail) VALUES(1,?,?,'event','Dentist','Thursday')", now - 86400, now - 86400)
        rounds = []
        replies = [[("read_chat", {"id": "c1"}),
                    ("add_item", {"title": "Finish the CSV export tests", "detail": "Tests were left for later.", "kind": "unfinished",
                                  "source_type": "chat", "source_id": "c1", "prompt": "Let's finish the CSV export tests"}),
                    ("add_item", {"title": "finish the csv export tests", "detail": "dup", "kind": "unfinished"}),
                    ("update_item", {"id": old, "status": "done"})],
                   "One thing: the CSV export tests are still open."]
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def lease(connection, **kwargs):     # no built-in model in tests
            yield
        with patch.object(agent.providers, "stream", scripted(replies, rounds)), patch.object(checkins.providers, "model_lease", lease):
            cid = checkins.start(1, "manual")
            await checkins._running[1]
        c = db.one("SELECT * FROM checkins WHERE id=?", cid)
        self.assertEqual((c["status"], c["summary"]), ("done", "One thing: the CSV export tests are still open."))
        items = db.all("SELECT title,status,data FROM checkin_items ORDER BY id")
        self.assertEqual([(i["title"], i["status"]) for i in items], [("Dentist", "done"), ("Finish the CSV export tests", "open")])
        self.assertEqual(items[1]["data"], {"type": "chat", "id": "c1"})
        digest = rounds[0]["messages"][1]["content"]
        self.assertIn("unfinished checklist: write tests", digest)          # the digest flags what was left
        self.assertIn("Dentist", digest)                                     # and what it raised before
        tool_results = [m["content"] for m in rounds[1]["messages"] if m["role"] == "tool"]
        self.assertIn("Chat \"CSV export\"", tool_results[0])
        self.assertTrue(tool_results[2].startswith("Not added"))           # the same item twice
        names = [t["function"]["name"] for t in rounds[0]["tools"]]
        self.assertNotIn("browser", names)
        self.assertFalse({"write_file", "run_command", "edit_file"} & set(names))
        self.assertEqual(checkins.unseen(1), 1)


    async def test_items_after_the_budget_and_items_written_as_text(self):
        """Reading uses up the budget, but adding items doesn't, and stays on offer; items the model writes out as
        text instead of calling are still saved, and taken out of its message. The user's instructions reach it."""
        checkins.update(1, {"instructions": "Watch VaultLedger closely."})
        rounds = []
        reads = [[("search_chats", {"query": f"q{n}"})] for n in range(checkins.TOOL_BUDGET)]
        replies = reads + [[("add_item", {"title": "Called after the budget", "detail": "d", "kind": "fyi"})],
                           "Two things.\n\n<add_item>\n  <title>VaultLedger analytics still showing $0.00</title>\n"
                           "  <detail>Revenue reads zero.</detail>\n  <kind>follow_up</kind>\n</add_item>\n\nThat's all."]
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def lease(connection, **kwargs):
            yield
        with patch.object(agent.providers, "stream", scripted(replies, rounds)), patch.object(checkins.providers, "model_lease", lease):
            cid = checkins.start(1, "manual")
            await checkins._running[1]
        self.assertIn("Watch VaultLedger closely.", rounds[0]["messages"][0]["content"])
        after = rounds[checkins.TOOL_BUDGET]
        self.assertEqual({t["function"]["name"] for t in after["tools"]}, {"add_item", "update_item"})
        titles = [i["title"] for i in db.all("SELECT title FROM checkin_items ORDER BY id")]
        self.assertEqual(titles, ["Called after the budget", "VaultLedger analytics still showing $0.00"])
        self.assertEqual(db.one("SELECT summary FROM checkins WHERE id=?", cid)["summary"], "Two things.\n\nThat's all.")

    async def test_finish_notifies_even_with_no_items(self):
        """The agent pings the phone on every finish, even when it raises nothing."""
        rounds = []
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def lease(connection, **kwargs):
            yield

        config = {"enabled": True, "topic": "t", "include_preview": False, "base_url": ""}
        with patch.object(agent.providers, "stream", scripted(["Nothing to report."], rounds)), \
             patch.object(checkins.providers, "model_lease", lease), \
             patch.object(checkins.notifications, "device_config", return_value=config), \
             patch.object(checkins.notifications, "send_devices", AsyncMock()) as send:
            checkins.start(1, "manual")
            await checkins._running[1]
        send.assert_awaited_once()
        self.assertEqual(send.call_args.args[1], "Agent: all clear")
        self.assertEqual(send.call_args.args[2], "Nothing new.")

    async def test_finish_notifies_with_the_raised_items(self):
        """When the agent raises items, the notification lists them (unchanged behavior)."""
        rounds = []
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def lease(connection, **kwargs):
            yield

        replies = [[("add_item", {"title": "Call the bank", "detail": "About the charge", "kind": "follow_up"})],
                   "One thing: call the bank."]
        config = {"enabled": True, "topic": "t", "include_preview": False, "base_url": ""}
        with patch.object(agent.providers, "stream", scripted(replies, rounds)), \
             patch.object(checkins.providers, "model_lease", lease), \
             patch.object(checkins.notifications, "device_config", return_value=config), \
             patch.object(checkins.notifications, "send_devices", AsyncMock()) as send:
            checkins.start(1, "manual")
            await checkins._running[1]
        send.assert_awaited_once()
        self.assertEqual(send.call_args.args[1], "Agent: 1 thing for you")
        self.assertEqual(send.call_args.args[2], "• Call the bank")



class FakeImap:
    """Just enough of an IMAP server: two messages, and a record of how the folder was opened."""
    opened = []
    RAW = {b"7": (b"From: Sam <sam@example.com>\r\nSubject: Payment provider?\r\nDate: Fri, 18 Dec 2026 10:00:00 +0000\r\n"
                  b"Content-Type: text/html\r\n\r\n<p>Can you pick one by <b>Friday</b>?</p><script>x</script>"),
           b"9": (b"From: Shop <noreply@example.com>\r\nSubject: Your order shipped\r\nDate: Sat, 19 Dec 2026 08:00:00 +0000\r\n\r\nTracking 123")}

    def __init__(self, host, port, ssl_context=None, timeout=None):
        pass

    def login(self, user, password):
        if password != "right":
            import imaplib
            raise imaplib.IMAP4.error("bad login")

    def select(self, folder, readonly=False):
        FakeImap.opened.append((folder, readonly))
        return "OK", [b"2"]

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [b"7 9"]
        if "BODY.PEEK[]" in args[1]:
            return "OK", [(b"7 (UID 7 BODY[] {100}", self.RAW[args[0].encode()]), b")"]
        out = []
        for uid in args[0].split(","):
            head = self.RAW[uid.encode()].split(b"\r\n\r\n")[0]
            out += [(f"1 (UID {uid} FLAGS ({'' if uid == '9' else chr(92) + 'Seen'}) BODY[HEADER] {{50}}".encode(), head), b")"]
        return "OK", out

    def logout(self):
        pass


class MailboxTest(unittest.IsolatedAsyncioTestCase):
    async def test_lists_and_reads_without_marking_anything(self):
        from backend import mailbox
        cfg = {"host": "imap.example.com", "username": "me", "password": "right"}
        with patch.object(mailbox.imaplib, "IMAP4_SSL", FakeImap):
            listed = await mailbox.list_messages(cfg, days=3)
            text = await mailbox.read_message(cfg, "7")
            with self.assertRaises(ValueError):
                await mailbox.list_messages({**cfg, "password": "wrong"})
        self.assertEqual([(m["id"], m["subject"], m["unread"]) for m in listed], [("9", "Your order shipped", True), ("7", "Payment provider?", False)])
        self.assertIn("Subject: Payment provider?", text)
        self.assertIn("Can you pick one by Friday ?", text)        # the HTML made readable, the script dropped
        self.assertNotIn("<", text.split("\n\n", 1)[1])
        self.assertTrue(all(readonly for _, readonly in FakeImap.opened))
        with self.assertRaises(ValueError):
            await mailbox.read_message(cfg, "7 OR 1")             # ids only, nothing else in the command


class ScheduleTest(_Db):
    async def test_due_check_ins_start_and_move_on(self):
        checkins.update(1, {"enabled": True, "times": ["09:00"]})
        db.run("UPDATE checkin_config SET next_run=? WHERE user_id=1", time.time() - 5)
        started = []
        with patch.object(checkins, "start", lambda uid, trigger: started.append((uid, trigger))), \
                patch.object(checkins.asyncio, "sleep", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await checkins.scheduler()
        self.assertEqual(started, [(1, "schedule")])
        self.assertGreater(db.one("SELECT next_run FROM checkin_config WHERE user_id=1")["next_run"], time.time())


if __name__ == "__main__":
    unittest.main()
