"""Tests for cloud_bye.py: in-memory database, fake mail server, fake Claude. Nothing is sent, no network."""
import smtplib
import unittest

import cloud_bye as B
import cloud_read as R
from cloud_store import MemoryStore, claim_goodbye

BOX, LEAD = "me@a.com", "bob@x.com"
OPT = "Not for you? Just reply \"remove\" and I won't email again."
CFG = {"on": True, "exported_at": 0, "ours": [OPT],
       "texts": {"text": "Hi {{first_name|there}},\n\nRemoving you.\n\nAll the best.", "soft_text": "Hi {{first_name|there}},\n\nNo problem.\n\nAll the best.",
                 "default": "d", "website": "https://site.example", "website_line": "More: https://site.example", "not_a_name": []},
       "accounts": {BOX: {"name": "Me", "signature": "Me", "smtp_host": "smtp.gmail.com", "smtp_port": 465}},
       "leads": {LEAD: {"id": "L1", "box": BOX, "name": "Bob", "subject": "hello", "queued": False, "done": False, "seen": []}}, "never": []}


class Mail:
    """A fake SMTP server and a fake IMAP one that only has a Sent folder."""

    def __init__(self):
        self.sent, self.fail, self.written, self.m = [], None, False, self

    def __call__(self, host, port=None):
        return self

    def login(self, *a):
        return "OK", []

    def send_message(self, msg):
        if self.fail:
            raise self.fail
        self.sent.append(msg)

    def quit(self):
        pass

    def logout(self):
        pass

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\Sent) "/" "[Gmail]/Sent Mail"']

    def select(self, folder, readonly=False):
        assert readonly
        return "OK", []

    def uid(self, cmd, *a):
        assert cmd == "search"
        return "OK", [b"5" if self.written else b""]


class T(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.s = MemoryStore(clock=lambda: self.now)
        self.mail = Mail()
        self.answer = "soft_no"
        B.RJ.AI = lambda text: self.answer
        self.s.kv_put("bye", {**CFG, "exported_at": self.now})

    def put(self, text="no thanks", frm=LEAD, mid="<r1@x>", extra=""):
        raw = f"From: {frm}\r\nSubject: Re: hello\r\nMessage-ID: {mid}\r\nIn-Reply-To: <our@a.com>\r\n{extra}\r\n{text}\r\n".encode()
        self.s.kv_put("in:" + mid, R.saved(BOX, raw, False))

    def step(self, later=700):
        self.now += later
        bye = B.Goodbyes(self.s, [{"email": BOX, "password": "p"}], domains=("@a.com",), smtp=self.mail, connect=self.mail, clock=lambda: self.now)
        return bye.step()

    def rows(self):
        return self.s.ledger_since(0)

    def test_a_no_gets_one_goodbye(self):
        self.put()
        self.assertEqual(self.step()["sent"], 1)
        m = self.mail.sent[0]
        self.assertEqual((m["To"], m["Subject"], m["In-Reply-To"]), (LEAD, "Re: hello", "<r1@x>"))
        self.assertIn("No problem.", m.get_content())
        self.assertIn("More: https://site.example", m.get_content())
        self.assertEqual([(r["step"], r["state"], r["who"]) for r in self.rows()], [(-1, "sent", "cloud")])
        self.put("no thanks again", mid="<r2@x>")
        self.assertEqual(self.step()["sent"], 0)
        self.assertEqual(len(self.mail.sent), 1)

    def test_it_waits_ten_minutes(self):
        self.put()
        self.assertEqual(self.step(later=60), {"sent": 0, "failed": 0, "waiting": 1})
        self.assertEqual(self.step()["sent"], 1)

    def test_laptop_on_means_nothing_happens(self):
        self.put()
        self.now += 700
        self.s.lease_beat("laptop", {})
        self.assertEqual(self.step(later=0)["sent"], 0)
        self.assertEqual(self.rows(), [])

    def test_nothing_for_these(self):
        for name, kw, answer in (("a yes", {"text": "sure, send it"}, "yes"), ("a question", {"text": "who is this"}, "other"),
                                 ("away", {"extra": "Auto-Submitted: auto-replied\r\n"}, "soft_no"), ("written by a machine", {}, "auto"),
                                 ("a stranger", {"frm": "eve@y.com"}, "soft_no"),
                                 ("our own quoted opt-out line", {"text": "sounds good\r\n\r\n" + OPT}, "yes")):
            self.setUp()
            self.answer = answer
            self.put(**kw)
            self.assertEqual(self.step()["sent"], 0, name)
            self.assertEqual(self.mail.sent, [], name)

    def test_outbox_already_dealt_with_it(self):
        for change in ({"done": True}, {"seen": ["<r1@x>"]}, {"box": "other@a.com"}):
            self.setUp()
            self.s.kv_put("bye", {**CFG, "exported_at": self.now, "leads": {LEAD: {**CFG["leads"][LEAD], **change}}})
            self.put()
            self.assertEqual(self.step()["sent"], 0, change)

    def test_queued_in_outbox_but_the_laptop_closed(self):
        self.s.kv_put("bye", {**CFG, "exported_at": self.now, "leads": {LEAD: {**CFG["leads"][LEAD], "queued": True, "seen": ["<r1@x>"]}}})
        self.put()
        self.assertEqual(self.step()["sent"], 1)

    def test_already_answered_from_the_mailbox(self):
        self.mail.written = True
        self.put()
        self.assertEqual(self.step()["sent"], 0)
        self.assertEqual(self.rows(), [])

    def test_the_laptop_holds_the_lock(self):
        self.put()
        claim_goodbye(self.s, {"lead_id": "L1", "to_email": LEAD, "state": "claimed", "who": "laptop", "claimed_at": self.now, "test": False}, self.now)
        self.assertEqual(self.step()["sent"], 0)

    def test_claude_down_waits_but_remove_me_still_counts(self):
        self.answer = None
        self.put()
        self.assertEqual(self.step()["waiting"], 1)
        self.put("remove me", mid="<r2@x>")
        self.assertEqual(self.step()["sent"], 1)
        self.assertIn("Removing you.", self.mail.sent[0].get_content())

    def test_only_their_newest_word_counts(self):
        self.put("no thanks")
        self.now += 60
        self.answer = "yes"
        self.put("actually, send it", mid="<r2@x>")
        self.assertEqual(self.step()["sent"], 0)

    def test_refused_is_tried_again_and_doubt_is_not(self):
        self.put()
        self.mail.fail = smtplib.SMTPDataError(550, b"no")
        self.assertEqual(self.step()["failed"], 1)
        self.assertEqual(self.rows(), [])
        self.mail.fail = None
        self.assertEqual(self.step()["sent"], 1)
        self.setUp()
        self.put()
        self.mail.fail = OSError("cut off")
        self.step()
        self.mail.fail = None
        self.assertEqual(self.step()["sent"], 0)
        self.assertEqual([r["state"] for r in self.rows()], ["sent" if self.mail.written else "claimed"] if self.rows() else [])

    def test_a_doubtful_send_is_settled_by_the_sent_folder(self):
        self.put()
        self.mail.fail = OSError("cut off")
        self.step()
        self.mail.written = True
        self.step(later=1300)
        self.assertEqual([r["state"] for r in self.rows()], ["sent"])

    def test_only_our_domains(self):
        self.put()
        self.now += 700
        bye = B.Goodbyes(self.s, [{"email": BOX, "password": "p"}], domains=("@other.com",), smtp=self.mail, connect=self.mail, clock=lambda: self.now)
        self.assertEqual(bye.step()["sent"], 0)


if __name__ == "__main__":
    unittest.main()
