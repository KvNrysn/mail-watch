"""Tests for cloud_read.py: a fake mailbox and the in-memory store. No network."""
import base64
import gzip
import unittest

import cloud_read as R
from cloud_store import MemoryStore, StoreError


def raw(frm, mid="<1@x>", extra=""):
    return f"From: {frm}\r\nSubject: Re: hi\r\nMessage-ID: {mid}\r\n{extra}\r\nsure, send it\r\n".encode()


class Fake:
    """The parts of an IMAP connection the reader uses. folders = {name: {uid: bytes}}."""

    def __init__(self, folders):
        self.folders, self.selected, self.validity, self.calls = folders, "", 7, []

    def login(self, *a):
        return "OK", []

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\Junk) "/" "[Gmail]/Spam"']

    def status(self, folder, what):
        f = self.folders[folder.strip('"')]
        return "OK", [f"x (UIDNEXT {max(f, default=0) + 1} UIDVALIDITY {self.validity})".encode()]

    def select(self, folder, readonly=False):
        self.calls.append(("select", readonly))
        self.selected = folder.strip('"')
        return "OK", []

    def uid(self, cmd, *a):
        f = self.folders[self.selected]
        self.calls.append((cmd, a[-1]))
        if cmd == "search":
            lo = int(a[-1].split()[1].split(":")[0])
            return "OK", [" ".join(str(u) for u in f if u >= lo or u == max(f)).encode()]     # like IMAP: "n:*" always gives the last one
        if cmd == "fetch":
            return "OK", [(b"", f[int(a[0])])]
        raise AssertionError("the reader must only look: " + cmd)

    def logout(self):
        return "OK", []


ACCT = {"email": "me@a.com", "password": "x"}


class T(unittest.TestCase):
    def setUp(self):
        self.s = MemoryStore()
        self.fake = Fake({"INBOX": {5: raw("old@x.com", "<old@x>")}, "[Gmail]/Spam": {}})

    def go(self):
        return R.run([ACCT], self.s, connect=lambda h: self.fake, seconds=0, every=1)

    def saved(self):
        return [(r["value"]["spam"], gzip.decompress(base64.b64decode(r["value"]["raw"]))) for r in self.s.kv_list("in:")]

    def test_first_look_takes_no_old_mail(self):
        self.assertEqual(self.go(), {"saved": 0, "failed": 0})
        self.assertEqual(self.saved(), [])

    def test_new_mail_and_spam_are_saved_once_and_only_looked_at(self):
        self.go()
        self.fake.folders["INBOX"][6] = raw("bob@x.com", "<2@x>")
        self.fake.folders["[Gmail]/Spam"][1] = raw("ann@x.com", "<3@x>")
        self.assertEqual(self.go()["saved"], 2)
        self.assertEqual(sorted(s for s, _ in self.saved()), [False, True])
        self.assertEqual(self.go()["saved"], 0)
        self.assertTrue(all(c[1] is True for c in self.fake.calls if c[0] == "select"))
        self.assertTrue(all("PEEK" in c[1] for c in self.fake.calls if c[0] == "fetch"))

    def test_what_is_not_copied(self):
        own = {"me@a.com", "partner@g.com"}
        import email
        for head in ("me@a.com", "partner@g.com", "no-reply@accounts.google.com"):
            self.assertFalse(R.wanted(email.message_from_bytes(raw(head)), own), head)
        self.assertFalse(R.wanted(email.message_from_bytes(raw("n@x.com", extra="List-Unsubscribe: <u>\r\n")), own))
        self.assertTrue(R.wanted(email.message_from_bytes(raw("mailer-daemon@googlemail.com")), own))
        self.assertTrue(R.wanted(email.message_from_bytes(raw("bob@x.com", extra="Auto-Submitted: auto-replied\r\n")), own))

    def test_the_laptops_list_of_own_addresses_is_used(self):
        self.go()
        self.s.kv_put("read:own", {"own": ["partner@g.com"]})
        self.fake.folders["INBOX"][6] = raw("partner@g.com", "<w@x>")
        self.assertEqual(self.go()["saved"], 0)

    def test_nothing_is_stepped_over_when_saving_fails(self):
        self.go()
        self.fake.folders["INBOX"][6] = raw("bob@x.com", "<2@x>")
        put = self.s.kv_put

        def broken(k, v):
            if k.startswith("in:"):
                raise StoreError("down")
            put(k, v)
        self.s.kv_put = broken
        self.assertEqual(self.go(), {"saved": 0, "failed": 1})
        self.s.kv_put = put
        self.assertEqual(self.go()["saved"], 1)

    def test_dry_saves_nothing(self):
        R.run([ACCT], self.s, connect=lambda h: self.fake, dry=True, seconds=0)
        self.assertEqual(self.s.kv_list(""), [])

    def test_old_copies_are_removed(self):
        self.s.kv_put("in:a", {})
        self.s.kv_put("main", {})
        self.s.kv_drop_before("in:", "2100-01-01T00:00:00+00:00")
        self.assertEqual([r["id"] for r in self.s.kv_list("")], ["main"])


if __name__ == "__main__":
    unittest.main()
