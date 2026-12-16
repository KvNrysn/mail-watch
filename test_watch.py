import email, unittest
import reply_watch as W

OWN = {"me@a.com", "p@b.com"}

def mk(**h):
    m = email.message.Message()
    for k, v in h.items():
        m[k.replace("_", "-")] = v
    m.set_payload("hi")
    return m

class T(unittest.TestCase):
    def test_real_reply(self):
        self.assertEqual(W.judge(mk(From="Bob <bob@x.com>", Subject="Re: hi", In_Reply_To="<1@a>"), OWN), (True, ""))
    def test_ours(self):
        self.assertFalse(W.judge(mk(From="p@b.com", Subject="Re: hi", In_Reply_To="<1@a>"), OWN)[0])
    def test_bounce_and_auto(self):
        self.assertFalse(W.judge(mk(From="MAILER-DAEMON@x.com", Subject="Undelivered", In_Reply_To="<1>"), OWN)[0])
        self.assertFalse(W.judge(mk(From="bob@x.com", Subject="Automatic reply: hi", In_Reply_To="<1>"), OWN)[0])
        self.assertFalse(W.judge(mk(From="bob@x.com", Subject="Re: hi", In_Reply_To="<1>", Auto_Submitted="auto-replied"), OWN)[0])
        self.assertFalse(W.judge(mk(From="bob@x.com", Subject="Re: hi", In_Reply_To="<1>", List_Unsubscribe="<x>"), OWN)[0])
    def test_not_a_reply(self):
        self.assertEqual(W.judge(mk(From="bob@x.com", Subject="Hello"), OWN)[1], "notreply")
    def test_fresh_text(self):
        self.assertEqual(W.fresh_text("Sure, send it.\n\nOn Mon, Dec 1, 2026 at 3:00 PM Kevin <k@a.com> wrote:\n> old"), "Sure, send it.")

if __name__ == "__main__":
    unittest.main()
