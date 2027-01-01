"""Unit tests for the cloud sender. No network, no mailbox: a memory store, a fake SMTP and a fake mailbox scanner."""
import io
import contextlib
import random
import smtplib
import threading
import unittest
from datetime import datetime, timezone, timedelta

import cloud_send as S
from cloud_store import MemoryStore, StoreError

TZ = timezone(timedelta(hours=8))
DAY = 86400.0


def ts(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=TZ).timestamp()


# Tue 15 Dec 2026 20:30 China time: inside the 20:00-01:00 weekday window
NIGHT = ts(2026, 12, 15, 20, 30)
EMAILS = [f"s{i}@box-a.test" for i in range(3)] + [f"s{i}@box-b.test" for i in range(2)]


class Clock:
    def __init__(self, t): self.t = t
    def __call__(self): return self.t


class FakeSMTP:
    sent: list = []
    logins: list = []
    fail_with = None

    def __init__(self, host=None, port=None):
        pass

    def login(self, user, pw):
        FakeSMTP.logins.append(user)

    def noop(self):
        return (250, b"ok")

    def send_message(self, msg):
        if FakeSMTP.fail_with:
            raise FakeSMTP.fail_with
        FakeSMTP.sent.append(msg)

    def quit(self):
        pass


class FakeScanner:
    verdicts: dict = {}
    in_sent_answer = "absent"
    boom = False

    def __init__(self, acct, own):
        pass

    def scan(self, to, mids):
        if FakeScanner.boom:
            raise RuntimeError("imap")
        return FakeScanner.verdicts.get(to, "clear")

    def in_sent(self, mid):
        return FakeScanner.in_sent_answer

    def close(self):
        pass


def secrets():
    return {e: {"email": e, "password": "pw"} for e in EMAILS + ["outsider@box-c.test"]}


def accounts(n=5, **kw):
    return [{"id": f"a{i}", "email": EMAILS[i], "name": "Kevin Royson", "signature": "", "role": "sender", "smtp_host": "smtp.gmail.com", "smtp_port": 465,
             "imap_host": "imap.gmail.com", "daily_cap": 20, "ramp": False, "ramp_plan": [], "ramp_start": "", "paused": False, "state": "connected",
             "last_sent_at": 0, "sent": {}, **kw} for i in range(n)]


def campaign(**kw):
    return {"id": "c1", "name": "x", "status": "active", "window_start": "20:00", "window_end": "01:00", "weekdays_only": True, "daily_cap": 100,
            "per_minute": 1.0, "account_ids": [f"a{i}" for i in range(5)], "opt_out": "", "address": "", **kw}


def qrow(lead, step, to=None, **kw):
    to = to or f"lead{lead}@example.com"
    r = {"key": f"L{lead}:{step}", "campaign_id": "c1", "lead_id": f"L{lead}", "step": step, "ord": lead, "to_email": to, "subject": "s" if step else "Hello there",
         "first_subject": "Hello there", "body": "Hi Sam,\n\nA short note.\n\nThanks,\n{{sender_first_name}}", "delay_days": 0 if step == 0 else 3,
         "thread_account": None, "lead_key": f"email:{to}", "channel_id": "", "prev_sent_at": None, "prev_mid": None, "first_mid": None, "cleared_at": NIGHT, "row_hash": f"{lead}{step}"}
    r.update(kw)
    return r


def world(leads=3, steps=2, now=NIGHT, **cfgkw):
    clock = Clock(now)
    st = MemoryStore(clock)
    cfg = {"exported_at": now - 600, "tz": "Asia/Shanghai", "utc_offset_min": 480, "test_mode": False, "guard": 1, "suppressed": [],
           "campaigns": [campaign()], "accounts": accounts(), "sent_today": {"day": "2026-12-15", "campaign": {}, "account": {}}, **cfgkw}
    st.kv_put("main", cfg)
    st.queue_replace([qrow(i, s) for i in range(leads) for s in range(steps)])
    st.lease["laptop"] = {"id": "laptop", "holder": None, "epoch": 0, "info": {"guard": 1}, "beat": now - 3600}      # silent for an hour
    return st, clock


def cloud(st, clock, **kw):
    FakeSMTP.sent, FakeSMTP.logins, FakeSMTP.fail_with = [], [], None
    FakeScanner.verdicts, FakeScanner.in_sent_answer, FakeScanner.boom = {}, "absent", False
    alerts = []
    c = S.Cloud(st, secrets(), clock=clock, rng=random.Random(1), smtp=lambda h, p: FakeSMTP(h, p), scanner=lambda a, o: FakeScanner(a, o),
                alert=lambda t, x: alerts.append(t), env={"SENDER_DOMAINS": "box-a.test, box-b.test", **kw.pop("env", {})}, **kw)
    c.alerts = alerts
    return c


class Rules(unittest.TestCase):
    def test_window(self):
        c = campaign()
        ok = lambda y, m, d, h, mi: S.in_window(c, datetime(y, m, d, h, mi, tzinfo=TZ))
        self.assertTrue(ok(2026, 12, 15, 20, 0))        # Tuesday evening
        self.assertTrue(ok(2026, 12, 16, 0, 59))        # Wednesday 00:59 belongs to Tuesday's window
        self.assertFalse(ok(2026, 12, 16, 1, 1))
        self.assertFalse(ok(2026, 12, 15, 19, 59))
        self.assertTrue(ok(2026, 12, 19, 0, 30))        # Saturday 00:30 = Friday's window
        self.assertFalse(ok(2026, 12, 19, 21, 0))       # Saturday evening
        self.assertFalse(ok(2026, 12, 21, 0, 30))       # Monday 00:30 = Sunday's window

    def test_ramp(self):
        a = accounts(1)[0]
        self.assertEqual(S.cap_today(a, "2026-12-15"), 20)
        a.update(ramp=True, ramp_plan=[5, 8, 10], ramp_start="2026-12-01", sent={"2026-12-12": 5, "2026-12-14": 8})
        self.assertEqual(S.ramp_day(a, "2026-12-15"), 2)
        self.assertEqual(S.cap_today(a, "2026-12-15"), 10)
        a["sent"] = {}
        self.assertEqual(S.cap_today(a, "2026-12-15"), 5)

    def test_compose_and_unfinished(self):
        a = accounts(1)[0]
        text = S.compose(campaign(), a, "Hi Sam,\n\nHello.\n\n{{sender_first_name}}")
        self.assertEqual(text, "Hi Sam,\n\nHello.\n\nKevin\n\n- Kevin\n\n" + S.OPT_OUT_LINE)
        signed = "Hi Sam,\n\nHello.\n\n- Kevin\nhttps://example.com"          # already signed: nothing more goes under it
        self.assertEqual(S.compose(campaign(), a, signed), signed + "\n\n" + S.OPT_OUT_LINE)
        self.assertTrue(S.unfinished("Hi {{first_name"))
        self.assertFalse(S.unfinished(text))


class Lease(unittest.TestCase):
    def test_laptop_alive_cloud_idle(self):
        st, clock = world()
        st.lease["laptop"]["beat"] = NIGHT - 60
        c = cloud(st, clock)
        c.cycle()
        self.assertEqual(FakeSMTP.sent, [])
        self.assertIn("laptop is alive", " ".join(c.notes))

    def test_takes_over_when_silent_and_sends(self):
        st, clock = world()
        c = cloud(st, clock)
        c.cycle()
        self.assertEqual(len(FakeSMTP.sent), 1)
        self.assertEqual(st.lease["owner"]["holder"], "cloud")
        self.assertEqual(c.alerts, ["Cloud sender took over"])

    def test_cloud_only_laptop_does_not_keep_the_lease(self):
        st, clock = world()
        st.lease["laptop"].update(beat=NIGHT - 5, info={"guard": 1, "cloud_only": True})      # a fresh beat that says: all email is the cloud's
        c = cloud(st, clock)
        c.cycle()
        self.assertEqual(len(FakeSMTP.sent), 1)
        self.assertEqual(st.lease["owner"]["holder"], "cloud")
        c2 = cloud(st, clock)
        st.lease["laptop"].update(beat=NIGHT - 1)
        c2.cycle()
        self.assertEqual(st.lease["owner"]["holder"], "cloud")      # still the cloud's after another beat: no hand-back

    def test_no_takeover_if_guard_never_seen(self):
        st, clock = world()
        st.lease["laptop"]["info"] = {}
        c = cloud(st, clock)
        c.cycle()
        self.assertEqual(FakeSMTP.sent, [])
        self.assertEqual(st.lease["owner"]["holder"], "laptop")

    def test_hands_back_when_laptop_returns(self):
        st, clock = world()
        c = cloud(st, clock)
        c.cycle()
        st.lease["laptop"]["beat"] = clock.t            # the laptop wakes up
        c2 = cloud(st, clock)
        c2.cycle()
        self.assertEqual(st.lease["owner"]["holder"], "laptop")
        self.assertEqual(FakeSMTP.sent, [])

    def test_degraded_laptop_loses_the_lease_only_after_n_minutes(self):
        st, clock = world()
        st.lease["laptop"].update(beat=NIGHT - 5, info={"guard": 1, "degraded_since": NIGHT - 120})
        c = cloud(st, clock); c.cycle()
        self.assertEqual(FakeSMTP.sent, [])
        st.lease["laptop"].update(beat=NIGHT - 5, info={"guard": 1, "degraded_since": NIGHT - 700})
        c = cloud(st, clock); c.cycle()
        self.assertEqual(len(FakeSMTP.sent), 1)

    def test_only_one_of_two_takes_the_lease(self):
        st, clock = world()
        a, b = cloud(st, clock), cloud(st, clock)
        ra = a.store.lease_get("owner")
        self.assertTrue(st.lease_cas_owner(ra["epoch"], "cloud"))
        self.assertFalse(st.lease_cas_owner(ra["epoch"], "cloud"))

    def test_outside_window_nothing(self):
        st, clock = world(now=ts(2026, 12, 15, 14, 0))
        st.lease["laptop"]["beat"] = clock.t - 3600
        c = cloud(st, clock); c.cycle()
        self.assertEqual(FakeSMTP.sent, [])
        self.assertIn("outside every sending window", c.notes)
        self.assertEqual(st.lease["owner"]["holder"], "laptop")        # it did not even take the lease

    def test_stale_export_or_laptop_test_mode(self):
        st, clock = world(exported_at=NIGHT - 8 * DAY)
        c = cloud(st, clock); c.cycle()
        self.assertEqual(FakeSMTP.sent, [])
        st, clock = world(test_mode=True)
        c = cloud(st, clock); c.cycle()
        self.assertEqual(FakeSMTP.sent, [])


class NoDoubleSend(unittest.TestCase):
    def test_laptop_claim_first_blocks_cloud(self):
        st, clock = world(leads=1, steps=1)
        ok, _ = st.claim({"lead_id": "L0", "step": 0, "to_email": "lead0@example.com", "state": "claimed", "who": "laptop", "claimed_at": NIGHT, "test": False})
        self.assertTrue(ok)
        c = cloud(st, clock); c.cycle()
        self.assertEqual(FakeSMTP.sent, [])

    def test_cloud_sent_blocks_laptop_claim(self):
        st, clock = world(leads=1, steps=1)
        c = cloud(st, clock); c.cycle()
        self.assertEqual(len(FakeSMTP.sent), 1)
        ok, other = st.claim({"lead_id": "L0", "step": 0, "to_email": "lead0@example.com", "state": "claimed", "who": "laptop", "claimed_at": NIGHT + 5, "test": False})
        self.assertFalse(ok)
        self.assertEqual(other["state"], "sent")

    def test_same_address_in_two_leads_gets_step_once(self):
        st, clock = world(leads=2, steps=1)
        st.queue_replace([qrow(0, 0, "same@example.com"), qrow(1, 0, "same@example.com")])
        c = cloud(st, clock); c.cycle()
        clock.t += 120; st.kv_put("pace:c1", {"next_send_at": 0})
        c.cycle()
        self.assertEqual(len(FakeSMTP.sent), 1)

    def test_both_wake_at_once_exactly_one_wins(self):
        for round_ in range(30):
            st = MemoryStore(Clock(NIGHT))
            row = {"lead_id": "L0", "step": 0, "to_email": "x@example.com", "state": "claimed", "claimed_at": NIGHT, "test": False}
            wins, gate = [], threading.Barrier(2)

            def go(who):
                gate.wait()
                ok, _ = st.claim({**row, "who": who})
                wins.append((who, ok))
            ts_ = [threading.Thread(target=go, args=(w,)) for w in ("laptop", "cloud")]
            [t.start() for t in ts_]; [t.join() for t in ts_]
            self.assertEqual(sum(1 for _, ok in wins if ok), 1)

    def test_store_down_at_claim_sends_nothing(self):
        st, clock = world(leads=1, steps=1)
        real = st.claim
        def down(row):
            st.down = True
            return real(row)
        st.claim = down
        c = cloud(st, clock)
        with self.assertRaises(StoreError):
            c.cycle()
        self.assertEqual(FakeSMTP.sent, [])

    def test_not_sent_releases_claim_unsure_keeps_it(self):
        st, clock = world(leads=1, steps=1)
        c = cloud(st, clock)
        FakeSMTP.fail_with = smtplib.SMTPRecipientsRefused({"x": (550, b"no such user")})
        c.cycle()
        self.assertEqual(st.ledger, [])                                  # certainly not sent: the claim is gone
        st, clock = world(leads=1, steps=1)
        c = cloud(st, clock)
        FakeSMTP.fail_with = TimeoutError("died after DATA")
        c.cycle()
        self.assertEqual(st.ledger[0]["state"], "claimed")               # unclear: stays; never resent on a guess
        self.assertTrue(st.ledger[0]["note"].startswith("unsure"))
        FakeSMTP.fail_with = None
        clock.t += 400; st.kv_put("pace:c1", {"next_send_at": 0}); st.kv_put("acct:a0", {}); [st.kv_put(f"acct:a{i}", {}) for i in range(5)]
        c.cycle()
        self.assertEqual(FakeSMTP.sent, [])

    def test_settle_unsure_with_sent_folder(self):
        st, clock = world(leads=1, steps=1)
        c = cloud(st, clock)
        FakeSMTP.fail_with = TimeoutError()
        c.cycle()
        clock.t += S.SETTLE_S + 10
        FakeScanner.in_sent_answer = "sent"
        c2 = cloud(st, clock); FakeScanner.in_sent_answer = "sent"
        c2.cycle()
        self.assertEqual(st.ledger[0]["state"], "sent")
        self.assertEqual(FakeSMTP.sent, [])
        # and the other answer: the Sent folder does not have it, so it is released and may go again
        st, clock = world(leads=1, steps=1)
        c = cloud(st, clock); FakeSMTP.fail_with = TimeoutError(); c.cycle()
        clock.t += S.SETTLE_S + 10
        c2 = cloud(st, clock); FakeScanner.in_sent_answer = "absent"; c2.cycle()
        self.assertEqual(len(FakeSMTP.sent), 1)


class Safety(unittest.TestCase):
    def test_reply_in_mailbox_blocks_and_marks(self):
        st, clock = world(leads=1, steps=1)
        c = cloud(st, clock)
        FakeScanner.verdicts = {"lead0@example.com": "reply"}
        c.cycle()
        self.assertEqual(FakeSMTP.sent, [])
        self.assertEqual([r["state"] for r in st.ledger], ["blocked"])

    def test_bounce_blocks(self):
        st, clock = world(leads=1, steps=1)
        c = cloud(st, clock); FakeScanner.verdicts = {"lead0@example.com": "bounce"}
        c.cycle()
        self.assertEqual(FakeSMTP.sent, [])
        self.assertEqual(st.ledger[0]["note"], "bounce")

    def test_mailbox_unreadable_sends_nothing_and_marks_nothing(self):
        st, clock = world(leads=2, steps=1)
        c = cloud(st, clock); FakeScanner.boom = True
        c.cycle()
        self.assertEqual(FakeSMTP.sent, [])
        self.assertEqual(st.ledger, [])

    def test_never_contact_list_and_unreachable_list(self):
        st, clock = world(leads=1, steps=1)
        st.blocked["email:lead0@example.com"] = "on the never-contact list"
        c = cloud(st, clock); c.cycle()
        self.assertEqual(FakeSMTP.sent, [])
        st, clock = world(leads=1, steps=1)
        st.remote_block = lambda *a: (_ for _ in ()).throw(StoreError("down"))
        c = cloud(st, clock); c.cycle()
        self.assertEqual(FakeSMTP.sent, [])

    def test_suppressed_and_unfinished(self):
        st, clock = world(leads=1, steps=1, suppressed=["lead0@example.com"])
        c = cloud(st, clock); c.cycle()
        self.assertEqual(FakeSMTP.sent, [])
        st, clock = world(leads=1, steps=1)
        st.queue_replace([qrow(0, 0, body="Hi {{first_name")])
        c = cloud(st, clock); c.cycle()
        self.assertEqual(FakeSMTP.sent, [])

    def test_only_the_assigned_mailboxes_send(self):
        st, clock = world(leads=1, steps=1)
        accs = accounts(5)
        accs[0]["email"] = "outsider@box-c.test"                  # in the secrets, but not one of the 10 domain mailboxes
        accs[1]["email"] = "unknown@box-a.test"         # right domain, not in the secrets
        cfg = st.kv_get("main"); cfg["accounts"] = accs; st.kv_put("main", cfg)
        for _ in range(8):
            c = cloud(st, clock); c.cycle()
            clock.t += 120; st.kv_put("pace:c1", {"next_send_at": 0})
        senders = {str(m["From"]).split("<")[-1].strip(">") for m in FakeSMTP.sent}
        self.assertTrue(senders <= set(EMAILS[2:5]))

    def test_cloud_accounts_filter(self):
        st, clock = world(leads=1, steps=1)
        c = cloud(st, clock, env={"CLOUD_ACCOUNTS": EMAILS[3]}); c.cycle()
        self.assertEqual(str(FakeSMTP.sent[0]["From"]).split("<")[-1].strip(">"), EMAILS[3])

    def test_only_lead_and_max_per_day(self):
        st, clock = world(leads=3, steps=1)
        c = cloud(st, clock, env={"CLOUD_ONLY_LEAD": "L2", "CLOUD_MAX_PER_DAY": "1"}); c.cycle()
        self.assertEqual([m["To"] for m in FakeSMTP.sent], ["lead2@example.com"])
        clock.t += 200; st.kv_put("pace:c1", {"next_send_at": 0})
        c.cycle()
        self.assertEqual(len(FakeSMTP.sent), 1)


class Pacing(unittest.TestCase):
    def test_one_send_per_gap_and_gap_is_randomised(self):
        st, clock = world(leads=5, steps=1)
        c = cloud(st, clock)
        c.cycle(); c.cycle(); c.cycle()                                   # three cycles at the same second
        self.assertEqual(len(FakeSMTP.sent), 1)
        nxt = st.kv_get("pace:c1")["next_send_at"]
        self.assertTrue(NIGHT + 45 <= nxt <= NIGHT + 75)
        clock.t = nxt + 1
        c.cycle()
        self.assertEqual(len(FakeSMTP.sent), 2)

    def test_campaign_daily_cap(self):
        st, clock = world(leads=3, steps=1, sent_today={"day": "2026-12-15", "campaign": {"c1": 100}, "account": {}})
        c = cloud(st, clock); c.cycle()
        self.assertEqual(FakeSMTP.sent, [])

    def test_sends_after_the_export_count_against_the_cap(self):
        st, clock = world(leads=3, steps=1, sent_today={"day": "2026-12-15", "campaign": {"c1": 99}, "account": {}})
        c = cloud(st, clock); c.cycle()
        self.assertEqual(len(FakeSMTP.sent), 1)
        clock.t += 200
        c.cycle()
        self.assertEqual(len(FakeSMTP.sent), 1)                           # the 100th was ours: the cap holds

    def test_account_cap_and_balance(self):
        st, clock = world(leads=6, steps=1)
        cfg = st.kv_get("main"); cfg["accounts"] = accounts(5, daily_cap=1); st.kv_put("main", cfg)
        for _ in range(8):
            c = cloud(st, clock); c.cycle()
            clock.t += 120; st.kv_put("pace:c1", {"next_send_at": 0})
        by = {}
        for m in FakeSMTP.sent:
            by[str(m["From"])] = by.get(str(m["From"]), 0) + 1
        self.assertTrue(all(n == 1 for n in by.values()))                 # a cap of 1 per mailbox: never two from one

    def _late(self, lead, camp="c1", days=5, box="a0", **kw):
        """A lead whose first email went `days` ago: its follow-up (3 days) is due."""
        return qrow(lead, 1, campaign_id=camp, thread_account=box, prev_sent_at=NIGHT - days * DAY, prev_mid="<p@x>", first_mid="<p@x>", **kw)

    def _followups_world(self, rows, on=True, **cfgkw):
        st, clock = world(leads=0, campaigns=[campaign(), campaign(id="c2")], followups_first=on, **cfgkw)
        st.queue_replace(rows)
        return st, clock

    def _order(self, st, clock, rounds=8, step=80):
        c = cloud(st, clock)
        for _ in range(rounds):
            c.cycle(); clock.t += step
        return [str(m["To"]).split("@")[0].replace("lead", "") for m in FakeSMTP.sent], c

    def test_followups_go_first_inside_each_campaign(self):
        rows = [qrow(0, 0), self._late(1, days=4), qrow(2, 0, campaign_id="c2"), self._late(3, days=9), self._late(4, days=6)]
        st, clock = self._followups_world(rows)
        got = self._order(st, clock)[0]
        self.assertEqual([x for x in got if x != "2"], ["3", "4", "1", "0"])     # longest waiting first, then new people
        self.assertLess(got.index("2"), 2)                                       # the other campaign is not held up
        st, clock = self._followups_world(rows, on=False)
        self.assertEqual(self._order(st, clock)[0][:2], ["0", "2"])                     # switched off: the list's order, as before

    def test_another_campaigns_followup_holds_nobody_back(self):
        st, clock = self._followups_world([qrow(0, 0), self._late(1, camp="c2")])
        got, _ = self._order(st, clock, rounds=1)
        self.assertEqual(got, ["0", "1"])

    def test_one_mailbox_rests_between_campaigns(self):
        acc = accounts()[:1]
        st, clock = world(leads=0, accounts=acc, mailbox_gap_min=2,
                          campaigns=[campaign(account_ids=["a0"]), campaign(id="c2", account_ids=["a0"])])
        st.queue_replace([qrow(0, 0), qrow(1, 0, campaign_id="c2")])
        c = cloud(st, clock)
        c.cycle()
        self.assertEqual(len(FakeSMTP.sent), 1)
        clock.t += 90; c.cycle()
        self.assertEqual(len(FakeSMTP.sent), 1)
        clock.t += 40; c.cycle()
        self.assertEqual(len(FakeSMTP.sent), 2)

    def test_a_full_mailbox_still_holds_new_people_back(self):
        sent = {"day": "2026-12-15", "campaign": {}, "account": {"a0": 20}}
        st, clock = self._followups_world([qrow(0, 0), self._late(1)], sent_today=sent)
        self.assertEqual(self._order(st, clock)[0], [])

    def test_a_dead_mailbox_does_not_stop_new_people(self):
        for bad in ({"paused": True}, {"state": "error"}):
            acc = accounts(); acc[0].update(bad)
            st, clock = self._followups_world([qrow(0, 0), self._late(1)], accounts=acc)
            self.assertEqual(self._order(st, clock)[0], ["0"])

    def test_a_followup_too_old_or_not_due_does_not_count(self):
        st, clock = self._followups_world([qrow(0, 0), self._late(1, days=40), self._late(2, days=1)])
        self.assertEqual(self._order(st, clock)[0], ["0"])

    def test_followup_waits_for_its_delay_and_keeps_thread(self):
        st, clock = world(leads=1, steps=2)
        c = cloud(st, clock); c.cycle()
        first_mid = FakeSMTP.sent[0]["Message-ID"]
        clock.t += 120
        c.cycle()
        self.assertEqual(len(FakeSMTP.sent), 1)                           # step 2 is due 3 days later
        clock.t = NIGHT + 3 * DAY + 60                                    # Fri 18 Dec 20:31
        st.lease["laptop"]["beat"] = clock.t - 3600
        c.cycle()
        self.assertEqual(len(FakeSMTP.sent), 2)
        m = FakeSMTP.sent[1]
        self.assertEqual(m["In-Reply-To"], first_mid)
        self.assertEqual(m["Subject"], "Re: Hello there")
        self.assertEqual(m["From"], FakeSMTP.sent[0]["From"])             # a thread keeps the mailbox it started from

    def test_followup_overdue_is_dropped(self):
        st, clock = world(leads=1, steps=2, now=NIGHT)
        st.queue_replace([qrow(0, 1, prev_sent_at=NIGHT - 40 * DAY)])
        c = cloud(st, clock); c.cycle()
        self.assertEqual(FakeSMTP.sent, [])


class Test_mode(unittest.TestCase):
    def test_test_mode_only_goes_to_the_test_address(self):
        st, clock = world(leads=1, steps=1)
        st.queue_replace([qrow(0, 0, "real.person@example.com")])
        c = cloud(st, clock, test_to="me@example.org"); c.cycle()
        self.assertEqual(FakeSMTP.sent, [])
        st.queue_replace([qrow(0, 0, "me@example.org")])
        c = cloud(st, clock, test_to="me@example.org"); c.cycle()
        self.assertEqual([m["To"] for m in FakeSMTP.sent], ["me@example.org"])
        self.assertTrue(st.ledger[0]["test"])

    def test_dry_run_sends_and_writes_nothing(self):
        st, clock = world(leads=3, steps=1)
        c = cloud(st, clock, dry=True); c.cycle()
        self.assertEqual(FakeSMTP.sent, [])
        self.assertEqual(st.ledger, [])
        self.assertEqual(st.lease["owner"]["holder"], "laptop")
        self.assertGreaterEqual(c.res["sent"], 1)                          # "would send"


class Domains(unittest.TestCase):
    def test_no_domains_set_means_nobody_may_send(self):
        st, clock = world(leads=1, steps=1)
        FakeSMTP.sent, FakeSMTP.fail_with = [], None
        c = S.Cloud(st, secrets(), clock=clock, rng=random.Random(1), smtp=lambda h, p: FakeSMTP(h, p), scanner=lambda a, o: FakeScanner(a, o), env={})
        c.cycle()
        self.assertEqual(FakeSMTP.sent, [])


class FewQuestions(unittest.TestCase):
    """26 Dec 2026: the database is asked only when something may really go."""

    def counted(self, st):
        asked = []
        for name in ("kv_get", "queue_all", "ledger_since", "lease_get", "lease_beat"):
            def wrap(real=getattr(st, name), name=name):
                def f(*a, **k):
                    asked.append(name)
                    return real(*a, **k)
                return f
            setattr(st, name, wrap())
        return asked

    def test_waiting_between_sends_asks_nothing(self):
        st, clock = world(leads=3, steps=1)
        c = cloud(st, clock); c.cycle()
        self.assertEqual(c.res["sent"], 1)
        nxt = st.kv_get("pace:c1")["next_send_at"]
        asked = self.counted(st)
        c.cycle()                                                         # learns when the next turn is
        self.assertNotIn("queue_all", asked)
        asked.clear()
        while clock.t + 10 < nxt:
            clock.t += 10
            c.cycle()
        self.assertLessEqual(asked.count("kv_get"), 2)
        clock.t = nxt + 1
        c.cycle()
        self.assertEqual(c.res["sent"], 2)                                 # and it goes at its turn, not later

    def test_the_queue_is_read_only_when_it_changed_and_a_send_is_possible(self):
        st, clock = world(leads=3, steps=1)
        cfg = st.kv_get("main"); cfg["queue_rev"] = "r1"; st.kv_put("main", cfg)
        asked = self.counted(st)
        c = cloud(st, clock); c.cycle()
        self.assertEqual(asked.count("queue_all"), 1)
        cfg["exported_at"] = clock.t; st.kv_put("main", cfg)                # a new export time, the same queue
        clock.t += 200; c.cycle()
        self.assertEqual((asked.count("queue_all"), c.res["sent"]), (1, 2))
        cfg["queue_rev"] = "r2"; st.kv_put("main", cfg)
        clock.t += 200; c.cycle()
        self.assertEqual((asked.count("queue_all"), c.res["sent"]), (2, 3))

    def test_at_the_daily_limit_the_queue_is_never_read(self):
        st, clock = world(leads=3, steps=1, campaigns=[campaign(daily_cap=0)])
        asked = self.counted(st)
        c = cloud(st, clock); c.cycle()
        self.assertNotIn("queue_all", asked)

    def test_resting_mailboxes_do_not_mean_a_question_per_waiting_lead(self):
        st, clock = world(leads=300, steps=1, mailbox_gap_min=30, accounts=accounts(last_sent_at=NIGHT))
        asked = self.counted(st)
        c = cloud(st, clock); c.cycle()
        self.assertEqual(c.res["sent"], 0)
        self.assertLessEqual(asked.count("kv_get"), 10)
        self.assertEqual(c.res["skipped"], 1)

    def test_an_error_is_tried_again_at_once(self):
        st, clock = world(leads=1, steps=1)
        c = cloud(st, clock)
        st.down = True
        with self.assertRaises(StoreError):
            c.cycle()
        st.down = False
        clock.t += 10; c.cycle()
        self.assertEqual(c.res["sent"], 1)


class Privacy(unittest.TestCase):
    def test_a_whole_run_prints_no_address_or_text(self):
        st, clock = world(leads=3, steps=2)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            c = cloud(st, clock)
            FakeSMTP.fail_with = smtplib.SMTPRecipientsRefused({"lead0@example.com": (550, b"no such user lead0@example.com")})
            c.cycle()
            print(f"cloud sender: {c.res['sent']} sent, {c.res['held']} held, {c.res['checked']} checked, {c.res['failed']} failed. {'; '.join(c.notes[:3])}")
        out = buf.getvalue()
        self.assertNotIn("@", out)
        self.assertNotIn("Hello", out)


if __name__ == "__main__":
    unittest.main()


class DataSafety(unittest.TestCase):
    """The database key can reach every lead table. This code must never: every request is checked against two short lists."""

    def store(self):
        from cloud_store import SupaStore
        s = SupaStore("http://127.0.0.1:9", "k", timeout=1)
        s.sent = []
        return s

    def test_cannot_write_or_delete_any_other_table(self):
        from cloud_store import StoreError
        s = self.store()
        for table in ("leads_3_ai_pass", "leads_4_contacted", "sent_history", "do_not_contact", "lead_channels", "runtime_state", "youtube_api_keys", "cloud_other"):
            for method in ("POST", "PATCH", "DELETE", "PUT"):
                with self.assertRaises(StoreError) as cm:
                    s._req(f"{table}?id=eq.1", method, {"x": 1})
                self.assertIn("refused", str(cm.exception))

    def test_cannot_read_other_tables(self):
        from cloud_store import StoreError
        s = self.store()
        for table in ("leads_3_ai_pass", "leads_4_contacted", "out_company", "all_channels_seen"):
            with self.assertRaises(StoreError) as cm:
                s._req(f"{table}?select=*")
            self.assertIn("refused", str(cm.exception))

    def test_the_source_names_no_other_table(self):
        import re as _re, pathlib
        src = pathlib.Path(__file__).with_name("cloud_store.py").read_text(encoding="utf-8")
        used = set(_re.findall(r'["\']((?:cloud_|do_not_contact|lead_channels|leads_|sent_history|out_|retry_|all_channels|runtime_state|youtube)[a-z_0-9]*)', src))
        self.assertTrue(used <= {"cloud_config", "cloud_queue", "cloud_ledger", "cloud_lease", "do_not_contact", "lead_channels"}, used)

    def test_the_sql_only_creates_its_own_things(self):
        import re as _re, pathlib
        sql = pathlib.Path(__file__).with_name("cloud_setup.sql").read_text(encoding="utf-8").lower()
        sql = _re.sub(r"--[^\n]*", "", sql)
        for stmt in _re.findall(r"\b(?:create table if not exists|alter table|create unique index if not exists|create index if not exists|insert into|drop trigger if exists|create trigger)\s+(?:public\.)?(\w+)", sql):
            self.assertTrue(stmt.startswith("cloud_"), stmt)
        self.assertNotIn("drop table", sql)
        self.assertNotIn("delete from", sql)
        self.assertNotIn("truncate", sql)
