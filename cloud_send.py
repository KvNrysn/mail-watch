"""Cloud sender: sends the approved Outbox emails from GitHub Actions while the laptop is off, under the laptop's own rules.

Public repo, so nothing private is in this file or in its logs (counts only; error CLASS names, never messages, since a mail error can
carry an address). Mailbox logins come from the ACCOUNTS_JSON secret. Leads, the queue and the lock live in private Supabase tables
(cloud_setup.sql). The laptop's Outbox writes the queue and a heartbeat (cloud_guard.py there); this file only reads them.

Who may send is decided by two things, never by one:
  1. the lease  : the cloud sends only while the laptop's heartbeat is older than LAPTOP_STALE_MIN and the laptop was last seen running
                  the guarded app. The laptop's next heartbeat hands sending back within a minute, and always before the next send.
  2. the ledger : before ANY mail leaves, either side INSERTs the row (lead, step, address). The database's unique index lets exactly
                  one inserter win. A side that loses sends nothing. This still holds if both wake at the same second.

Rules copied from outreach_app.py (same names): in_window, ramp_day/cap_today, pick_account, due follow-ups, STALE_DAYS, compose/sign/
footer, build_message, unfinished, NotSent vs unclear sends. Test: test_cloud_send.py checks them against the real app when it is there.
"""
from __future__ import annotations

import hashlib
import imaplib
import json
import os
import random
import re
import smtplib
import sys
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr

DAY = 86400.0
LAPTOP_STALE_MIN = float(os.environ.get("LAPTOP_STALE_MIN") or 10)     # an unset repository variable arrives as ""
EXPORT_MAX_AGE = 7 * DAY          # a laptop export older than this is not trusted
STALE_DAYS = 30                   # a follow-up this far overdue is not sent (outreach_app STALE_DAYS)
SETTLE_S = 1200                   # an unclear send: after this long the Sent folder may say "not there"
QUIET_S = 60                      # with nothing to send, the database is asked again after at most this long
HOLD_RECHECK = 3600               # a lead held back is looked at again after this long
MAX_HOLDS_PER_CYCLE = 4           # at most this many held leads are examined per campaign per cycle (each costs mailbox lookups)
OPT_OUT_LINE = "Not for you? Just reply \"remove\" and I won't email again."

VAR_RE = re.compile(r"\{\{\s*([a-zA-Z_][\w]*)\s*(?:\|([^}]*))?\}\}")
ONE_BRACE_RE = re.compile(r"(?<!\{)\{\s*(first_name|name|email|company|role|link|sender_name|sender_first_name|observed_issue|issue_cause|channel_issue|fallback_issue)"
                          r"\s*(\|[^{}]*)?\}(?!\})")
SENDER_VARS = ("sender_name", "sender_first_name")
SAFE_ADDR = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$")
QUOTA_WORDS = re.compile(r"5\.4\.5|quota|limit|too many|rate|try again later", re.I)


# ------------------------------------------------------------------ time (the timezone Outbox uses, from the laptop's export)
def get_tz(cfg: dict):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(cfg.get("tz") or "Asia/Shanghai")
    except Exception:  # noqa: BLE001  (no tz database: the fixed offset the laptop exported)
        return timezone(timedelta(minutes=int(cfg.get("utc_offset_min", 480))))


def at(epoch: float, tz) -> datetime:
    return datetime.fromtimestamp(epoch, tz)


def day_of(epoch: float, tz) -> str:
    return at(epoch, tz).strftime("%Y-%m-%d")


def send_day(c: dict, epoch: float, tz) -> str:
    """outreach_app.send_day: the day a send counts under for the campaign's limit. A window past midnight is one night."""
    d = at(epoch, tz)
    s, e = c.get("window_start") or "", c.get("window_end") or ""
    if s > e and d.strftime("%H:%M") <= e:
        d -= timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def wants_followups(cfg: dict, c: dict) -> bool:
    """The campaign's own switch; an export from before it existed has only the one for all."""
    return bool(c.get("followups_first", cfg.get("followups_first")))


def in_window(c: dict, now: datetime) -> bool:
    """outreach_app.in_window, same rule: a window that runs past midnight (20:00-01:00) belongs to the day it starts on."""
    s, e, hm = c["window_start"], c["window_end"], now.strftime("%H:%M")
    if s > e:
        if hm >= s:
            day = now
        elif hm <= e:
            day = now - timedelta(days=1)
        else:
            return False
        return not (c["weekdays_only"] and day.weekday() >= 5)
    if c["weekdays_only"] and now.weekday() >= 5:
        return False
    return s <= hm <= e


def ramp_day(a: dict, today: str) -> int:
    start = a.get("ramp_start") or ""
    now = datetime.strptime(today, "%Y-%m-%d").date()
    days = sorted(d for d, n in (a.get("sent") or {}).items() if n and d >= start and d < today)
    count, last = 0, now
    for d in reversed(days):
        when = datetime.strptime(d, "%Y-%m-%d").date()
        if (last - when).days > 30:
            break
        count, last = count + 1, when
    return count


def cap_today(a: dict, today: str) -> int:
    if not a.get("ramp"):
        return int(a["daily_cap"])
    plan, day = a.get("ramp_plan") or [], ramp_day(a, today)
    if plan:
        return int(plan[day]) if day < len(plan) else int(a["daily_cap"])
    return min(int(a["daily_cap"]), 5 + 2 * day)


# ------------------------------------------------------------------ the text (outreach_app.compose and friends)
def two_braces(text: str) -> str:
    return ONE_BRACE_RE.sub(lambda m: "{{" + m.group(1) + (m.group(2) or "") + "}}", text or "")


def render(text: str, vars_: dict) -> str:
    def sub(m):
        val = (vars_.get(m.group(1)) or "").strip()
        if val:
            return val
        return m.group(2).strip() if m.group(2) is not None else ""
    return VAR_RE.sub(sub, two_braces(text))


def sign(a: dict, text: str) -> str:
    mine = {"sender_name": a.get("name", ""), "sender_first_name": (a.get("name", "").split() or [""])[0]}
    return VAR_RE.sub(lambda m: render(m.group(0), mine) if m.group(1) in SENDER_VARS else m.group(0), two_braces(text))


def footer(c: dict) -> list[str]:
    return [x for x in ((c.get("opt_out") or "").strip() or OPT_OUT_LINE, (c.get("address") or "").strip()) if x]


def compose(c: dict, a: dict, body: str) -> str:
    parts = [sign(a, body).strip()]
    first = (str(a.get("name") or "").split() or [""])[0]
    if (a.get("signature") or "").strip():
        parts.append(a["signature"].strip())
    elif first and not re.search(rf"(?mi)^[ \t]*[-–—][ \t]*{re.escape(first)}\b", parts[0]):
        parts.append(f"- {first}")
    return "\n\n".join(parts + footer(c))


def unfinished(text: str) -> str:
    got = re.search(r"\{+[^{}\n]{0,40}\}*|\}+", text or "")
    return "unfinished" if got else ""


def build_message(c: dict, a: dict, row: dict, first_mid: str, prev_mid: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = f"{a['name']} <{a['email']}>" if a.get("name") else a["email"]
    msg["To"] = row["to_email"]
    msg["Subject"] = row["first_subject"] if row["step"] == 0 else "Re: " + row["first_subject"]
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=a["email"].split("@")[-1] or "localhost")
    if row["step"] > 0:
        before = prev_mid or first_mid
        if before:
            msg["In-Reply-To"] = before
        if first_mid or before:
            msg["References"] = first_mid or before
    msg.set_content(compose(c, a, row["body"]))
    return msg


class NotSent(Exception):
    """The message certainly did not leave: no connection, or the server refused it."""

    def __init__(self, cause: Exception):
        super().__init__(type(cause).__name__)
        self.cause = cause


class Held(Exception):
    def __init__(self, why: str, kind: str = "block"):
        super().__init__(why)
        self.kind = kind          # block | cannot | unfinished | repeat | scan


# ------------------------------------------------------------------ mailbox lookups (read-only)
class Scanner:
    """A read-only look inside one Gmail mailbox: has this person written to it, did a mail to them bounce, is a reply in the thread."""

    def __init__(self, acct: dict, own: set, connect=None):
        self.acct, self.own = acct, own
        self.connect = connect or (lambda host: imaplib.IMAP4_SSL(host, 993, timeout=60))
        self.m = None
        self.all_mail = self.spam = self.sent = None

    def open(self) -> None:
        self.m = self.connect(self.acct.get("imap_host") or "imap.gmail.com")
        self.m.login(self.acct["email"], self.acct["password"])
        typ, data = self.m.list()
        for raw in data or []:
            line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            mt = re.search(r'"([^"]+)"\s*$', line) or re.search(r"\s(\S+)\s*$", line)
            name = mt.group(1) if mt else None
            if "\\All" in line:
                self.all_mail = name
            elif "\\Junk" in line:
                self.spam = name
            elif "\\Sent" in line:
                self.sent = name

    def close(self) -> None:
        try:
            if self.m is not None:
                self.m.logout()
        except Exception:  # noqa: BLE001
            pass
        self.m = None

    def _select(self, folder: str | None) -> bool:
        if not folder:
            return False
        typ, _ = self.m.select('"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"', readonly=True)
        return typ == "OK"

    def _search(self, query: str) -> list[int]:
        typ, data = self.m.uid("search", None, "X-GM-RAW", '"' + query.replace('"', "") + '"')
        if typ != "OK":
            raise RuntimeError("search")
        return [int(x) for x in (data[0] or b"").split()]

    def _froms(self, uids: list[int]) -> list[str]:
        out = []
        for i in range(0, len(uids), 30):
            typ, d = self.m.uid("fetch", ",".join(str(u) for u in uids[i:i + 30]), "(BODY.PEEK[HEADER.FIELDS (FROM)])")
            if typ != "OK":
                raise RuntimeError("fetch")
            for part in d or []:
                if isinstance(part, tuple):
                    mt = re.search(rb"(?i)^from:(.*)$", part[1].strip(), re.M)
                    out.append(parseaddr(mt.group(1).decode("utf-8", "replace"))[1].lower() if mt else "")
        return out

    def scan(self, to_email: str, mids: list[str]) -> str:
        """"clear", "reply" or "bounce". Raises on any trouble: the caller sends nothing then."""
        addr = to_email.strip().lower()
        if not SAFE_ADDR.match(addr):
            raise RuntimeError("address")
        if self.m is None:
            self.open()
        if not (self._select(self.all_mail)):
            raise RuntimeError("folder")
        if self._search(f"from:{addr}"):
            return "reply"                                    # anything they ever wrote to this mailbox: no more emails
        if self._search(f"{addr} (from:mailer-daemon OR from:postmaster)"):
            return "bounce"
        for mid in mids:
            hits = self._search("rfc822msgid:" + mid.strip().strip("<>"))
            if not hits:
                continue
            typ, d = self.m.uid("fetch", str(hits[0]), "(X-GM-THRID)")
            mt = re.search(rb"X-GM-THRID (\d+)", b" ".join(x if isinstance(x, bytes) else x[0] for x in d or []))
            if not mt:
                continue
            thread = self._thread(mt.group(1).decode())
            if any(f and f not in self.own for f in self._froms(thread)):
                return "reply"                                # somebody else wrote in our thread (a forward, an assistant)
        if self.spam and self._select(self.spam) and self._search(f"from:{addr}"):
            return "reply"                                    # an answer that landed in spam
        return "clear"

    def _thread(self, thrid: str) -> list[int]:
        typ, data = self.m.uid("search", None, "X-GM-THRID", thrid)
        if typ != "OK":
            raise RuntimeError("thread")
        return [int(x) for x in (data[0] or b"").split()]

    def in_sent(self, mid: str) -> str:
        """"sent", "absent" or raises. Gmail files every mail it sends in Sent Mail, so "not there" means "not sent"."""
        if self.m is None:
            self.open()
        if not self._select(self.sent):
            raise RuntimeError("folder")
        return "sent" if self._search("rfc822msgid:" + mid.strip().strip("<>")) else "absent"


# ------------------------------------------------------------------ the sender
class Cloud:
    def __init__(self, store, secrets: dict, *, clock=None, rng=None, smtp=None, scanner=None, alert=None, env=None, test_to: str = "",
                 dry: bool = False):
        self.store = store
        self.secrets = {k.lower(): v for k, v in secrets.items()}            # email -> {email, password, smtp_host?, ...}
        self.clock = clock
        self.rng = rng or random.Random()
        self.smtp_factory = smtp or (lambda host, port: smtplib.SMTP_SSL(host, int(port), timeout=45))
        self.scanner_factory = scanner or (lambda acct, own: Scanner(acct, own))
        self.alert = alert or (lambda title, text: None)
        env = env if env is not None else os.environ
        self.test_to = test_to.strip().lower()
        self.test = bool(self.test_to)
        self.dry = dry
        # HARD RULE: only the assigned domain mailboxes may send. The domains are a secret (SENDER_DOMAINS), so no name of them sits in this public
        # repo. Nothing set = nothing allowed.
        self.domains = tuple("@" + d.strip().lower().lstrip("@") for d in (env.get("SENDER_DOMAINS", "") or "").split(",") if d.strip())
        self.max_per_day = int(env.get("CLOUD_MAX_PER_DAY", "0") or 0)       # 0 = the campaigns' own limits only
        self.only_lead = (env.get("CLOUD_ONLY_LEAD", "") or "").strip()
        self.only_accounts = {x.strip().lower() for x in (env.get("CLOUD_ACCOUNTS", "") or "").split(",") if x.strip()}
        self.smtp_conns: dict = {}
        self.scanners: dict = {}
        self.held_until: dict = {}
        self.res = {"sent": 0, "held": 0, "checked": 0, "skipped": 0, "failed": 0}
        self.notes: list[str] = []
        self.owner_epoch = 0
        self._queue = self._ledger = self._qstamp = None
        self._ledger_at = 0.0
        self._quiet_until = 0.0              # nothing can go before this moment: the database is not asked

    # ---- helpers
    def now(self) -> float:
        return self.clock() if self.clock else self.store.now()

    def note(self, why: str) -> None:
        if why not in self.notes:
            self.notes.append(why)

    def close(self) -> None:
        for s in self.smtp_conns.values():
            try:
                s.quit()
            except Exception:  # noqa: BLE001
                pass
        for sc in self.scanners.values():
            sc.close()
        self.smtp_conns, self.scanners = {}, {}

    def allowed(self, email: str) -> bool:
        e = email.strip().lower()
        ok = bool(self.domains) and e.endswith(self.domains) and e in self.secrets
        return ok and (not self.only_accounts or e in self.only_accounts)

    # ---- the lease: may the cloud send right now?
    def lease_step(self, cfg: dict, now: float) -> bool:
        if self.test:
            return True
        laptop, owner = self.store.lease_get("laptop"), self.store.lease_get("owner")
        if owner is None:
            self.note("no lease row: run cloud_setup.sql")
            return False
        info = (laptop or {}).get("info") or {}
        stale_s = LAPTOP_STALE_MIN * 60
        degraded_for = (now - info["degraded_since"]) if info.get("degraded_since") else 0
        # the laptop says "all email is yours" (cloud_only): its heartbeat then proves the guarded app is there, but it never keeps the lease
        alive = laptop is not None and laptop["age_s"] < stale_s and degraded_for < stale_s and not info.get("cloud_only")
        self.owner_epoch = owner["epoch"]
        if alive:
            if owner["holder"] == "cloud" and not self.dry:
                if self.store.lease_cas_owner(owner["epoch"], "laptop", {"from": "cloud", "sent": self.res["sent"]}):
                    self.alert("Laptop is back: cloud sender stopped", f"The laptop's heartbeat returned, so sending went back to it. Cloud sent {self.res['sent']} email(s) this run.")
            self.note("laptop is alive: cloud stays idle")
            return False
        if not info.get("guard"):
            self.note("laptop was never seen running the guarded app: cloud will not send")
            return False
        if owner["holder"] != "cloud":
            if self.dry:
                self.note("dry run: would take over (laptop silent)")
                return True
            if not self.store.lease_cas_owner(owner["epoch"], "cloud", {"since": now, "laptop_silent_s": round(laptop["age_s"]) if laptop else None}):
                self.note("lost the race for the lease")
                return False
            self.owner_epoch = owner["epoch"] + 1
            self.alert("Cloud sender took over", f"The laptop has been silent for {round(laptop['age_s'] / 60) if laptop else '?'} min. Cloud is sending the due emails under the same rules.")
        if not self.dry:
            self.store.lease_beat("cloud", {"epoch": self.owner_epoch, "sent_run": self.res["sent"], "at": now})
        return True

    # ---- one cycle
    def cycle(self) -> dict:
        now = self.now()
        if now < self._quiet_until and not self.test:
            return self.res
        before = tuple(self.res.values())
        self._wait: list = []
        self._cycle(now)
        # Every campaign is waiting for its next turn (or has nothing due): look again then, at the latest in a minute. After a send, a hold or
        # any trouble the next cycle asks everything again as always.
        if tuple(self.res.values()) == before:
            self._quiet_until = min([now + QUIET_S, *self._wait])
        return self.res

    def _cycle(self, now: float) -> dict:
        cfg = self.store.kv_get("main")
        if not cfg:
            self.note("no export from the laptop yet")
            return self.res
        if cfg.get("test_mode") and not self.test:
            self.note("laptop's Outbox is in test mode")
            return self.res
        if now - float(cfg.get("exported_at") or 0) > EXPORT_MAX_AGE and not self.test:
            self.note("the laptop's export is too old")
            return self.res
        tz = get_tz(cfg)
        today = day_of(now, tz)
        camps = [c for c in cfg.get("campaigns", []) if c.get("status") == "active" and (self.test or in_window(c, at(now, tz)))]
        if not camps:
            self.note("outside every sending window")
            return self.res
        if not self.lease_step(cfg, now):
            return self.res
        ids = sorted(c["id"] for c in camps)
        stamp = (cfg.get("queue_rev") or cfg.get("exported_at"), ids)

        def queue() -> list:                 # read only when a campaign may really send now, and again only when it changed
            if self._queue is None or self._qstamp != stamp:
                self._queue, self._qstamp = self.store.queue_all(light=True, campaigns=ids), stamp
            return self._queue
        if self._ledger is None or now - self._ledger_at > 300:        # the cloud's own changes are applied in place; others' are re-read every 5 min
            self._ledger = [r for r in self.store.ledger_since(now - 60 * DAY) if bool(r.get("test")) == self.test and r["step"] >= 0]   # below 0: goodbyes
            self._ledger_at = now
        ledger = self._ledger
        if not self.test and not self.dry:
            self.settle_open(ledger, cfg, now)
        for c in camps:
            self.tick_campaign(c, cfg, queue, ledger, now, tz, today)
        return self.res

    # ---- counts the laptop's rules need
    def counts(self, cfg: dict, ledger: list, now: float, tz, today: str) -> dict:
        exp = float(cfg.get("exported_at") or 0)
        snap = cfg.get("sent_today") or {}
        same = snap.get("day") == today
        camps = {c["id"]: c for c in cfg.get("campaigns", [])}
        night = {i: send_day(c, now, tz) for i, c in camps.items()}
        exported = snap.get("night") or {i: snap.get("day") for i in camps}
        camp = {i: n for i, n in (snap.get("campaign") or {}).items() if exported.get(i) == night.get(i)}
        acct = dict(snap.get("account") or {}) if same else {}
        last = {a["id"]: float(a.get("last_sent_at") or 0) for a in cfg.get("accounts", [])}
        cloud_today = 0
        for r in ledger:
            if r["state"] != "sent" or not r.get("sent_at"):
                continue
            if day_of(r["sent_at"], tz) == today and r["who"] == "cloud":
                cloud_today += 1
            if r["sent_at"] > exp:
                k = r.get("campaign_id")
                if k in camps and send_day(camps[k], r["sent_at"], tz) == night[k]:
                    camp[k] = camp.get(k, 0) + 1
                if day_of(r["sent_at"], tz) == today:
                    if r.get("account_id"):
                        acct[r["account_id"]] = acct.get(r["account_id"], 0) + 1
                if r.get("account_id"):
                    last[r["account_id"]] = max(last.get(r["account_id"], 0), r["sent_at"])
        return {"campaign": camp, "account": acct, "last": last, "cloud_today": cloud_today, "gap": float(cfg.get("mailbox_gap_min") or 0) * 60}

    def account_usable(self, a: dict, cnt: dict, today: str, now: float) -> bool:
        if a.get("role") not in (None, "sender") or a.get("paused") or a.get("state") != "connected":
            return False
        if not self.allowed(a["email"]):
            return False
        if not self.test and now - cnt["last"].get(a["id"], 0) < cnt.get("gap", 0):     # one mailbox rests between emails, whatever the campaign
            return False
        sent = dict(a.get("sent") or {})
        sent[today] = cnt["account"].get(a["id"], 0)
        a2 = {**a, "sent": sent}
        if cnt["account"].get(a["id"], 0) >= cap_today(a2, today):
            return False
        rest = cnt.setdefault("rest", {})                   # asked once per pass: this is called for lead after lead
        if a["id"] not in rest:
            rest[a["id"]] = float((self.store.kv_get("acct:" + a["id"]) or {}).get("retry_at") or 0)
        return self.test or now >= rest[a["id"]]

    @staticmethod
    def thread_account(lead_rows: list, ledger: list):
        """The mailbox this thread started from: a follow-up may only go from there."""
        return next((r["account_id"] for r in sorted(ledger, key=lambda r: r["step"], reverse=True)
                     if r["lead_id"] == lead_rows[0]["lead_id"] and r["state"] == "sent" and r.get("account_id")), None) or lead_rows[0].get("thread_account")

    def followups_waiting(self, cfg: dict, queue: list, ledger: list, now: float, tz, only: str = "") -> int:
        """How many follow-ups are due in the campaign `only` (outreach_app.followups_waiting): while there is one, it emails nobody new. A mailbox at its daily limit still counts. One that is paused, not connected or not ours does not, and neither does a
        follow-up a check held back a moment ago, or new emails could stop for good."""
        by_id = {a["id"]: a for a in cfg.get("accounts", [])}
        n = 0
        for c in cfg.get("campaigns", []):
            if (only and c["id"] != only) or c.get("status") != "active" or not in_window(c, at(now, tz)):
                continue
            for rows, row in self.candidates(c, cfg, queue, ledger, now):
                if row["step"] == 0 or self.held_until.get(row["key"], 0) > now:
                    continue
                a = by_id.get(self.thread_account(rows, ledger))
                if a and a.get("role") in (None, "sender") and not a.get("paused") and a.get("state") == "connected" and self.allowed(a["email"]):
                    n += 1
        return n

    def pick_account(self, cfg: dict, c: dict, lead_rows: list, ledger: list, cnt: dict, today: str, now: float):
        by_id = {a["id"]: a for a in cfg.get("accounts", [])}
        keep = self.thread_account(lead_rows, ledger)
        if keep:
            a = by_id.get(keep)
            return a if a and self.account_usable(a, cnt, today, now) else None
        pool = [a for a in (by_id.get(i) for i in c.get("account_ids", [])) if a and self.account_usable(a, cnt, today, now)]
        return min(pool, key=lambda a: (cnt["account"].get(a["id"], 0), cnt["last"].get(a["id"], 0))) if pool else None

    # ---- which email is next, per lead (outreach_app.due_for, with the ledger as the truth about what went)
    def candidates(self, c: dict, cfg: dict, queue: list, ledger: list, now: float):
        sent = {(r["lead_id"], r["step"]): r for r in ledger if r["state"] == "sent"}
        sent_addr = {(r["to_email"], r["step"]) for r in ledger if r["state"] == "sent"}
        open_ = {(r["lead_id"], r["step"]) for r in ledger if r["state"] in ("claimed", "blocked")}
        open_addr = {(r["to_email"], r["step"]) for r in ledger if r["state"] in ("claimed", "blocked")}
        gone = {e.strip().lower() for e in cfg.get("suppressed", [])}
        ready, leads = [], {}
        for r in queue:
            if r["campaign_id"] == c["id"]:
                leads.setdefault(r["lead_id"], []).append(r)
        for lid, rows in sorted(leads.items(), key=lambda kv: kv[1][0].get("ord", 0)):
            rows.sort(key=lambda r: r["step"])
            if self.only_lead and lid != self.only_lead:
                continue
            if rows[0]["to_email"].strip().lower() in gone:
                continue
            row = next((r for r in rows if (lid, r["step"]) not in sent and (r["to_email"], r["step"]) not in sent_addr), None)
            if row is None or (lid, row["step"]) in open_ or (row["to_email"], row["step"]) in open_addr:
                continue
            due = 0.0
            if row["step"] > 0:
                prev = sent.get((lid, row["step"] - 1))
                prev_at = prev["sent_at"] if prev else row.get("prev_sent_at")
                if not prev_at:
                    continue
                due = float(prev_at) + float(row.get("delay_days") or 0) * DAY
                if now < due or now - due > STALE_DAYS * DAY:
                    continue
            ready.append((row["step"] == 0, due, rows, row))
        if wants_followups(cfg, c):                          # every due follow-up, longest waiting first, then new people in the list's order
            ready.sort(key=lambda x: x[:2])
        for _, _, rows, row in ready:
            yield rows, row

    def mids_of(self, lead_rows: list, ledger: list) -> tuple[str, str, list]:
        """(first email's Message-ID, the previous one's, every Message-ID we know of this lead): the laptop's export, then the ledger's."""
        lid = lead_rows[0]["lead_id"]
        got = {r["step"]: r["mid"] for r in ledger if r["lead_id"] == lid and r.get("mid") and r["state"] in ("sent", "claimed")}
        first = got.get(0) or next((r.get("first_mid") for r in lead_rows if r.get("first_mid")), "") or ""
        return first, "", [m for m in dict.fromkeys([first, *got.values(), *[r.get("prev_mid") for r in lead_rows if r.get("prev_mid")]]) if m]

    # ---- one campaign
    def tick_campaign(self, c: dict, cfg: dict, queue, ledger: list, now: float, tz, today: str) -> None:
        cnt = self.counts(cfg, ledger, now, tz, today)
        if cnt["campaign"].get(c["id"], 0) >= int(c["daily_cap"]):
            self.note("daily limit reached")
            return
        if self.max_per_day and cnt["cloud_today"] >= self.max_per_day:
            self.note("CLOUD_MAX_PER_DAY reached")
            return
        pace = self.store.kv_get("pace:" + c["id"]) or {}
        if now < float(pace.get("next_send_at") or 0) and not self.test:
            self.note("waiting between sends")
            self._wait.append(float(pace["next_send_at"]))
            return
        holds = 0
        waiting = None           # follow-ups due, counted once a pass (1 Jan 2027: counted per lead, a pass took over 15 minutes and was cut off)
        no_box_for_new = False   # no mailbox free for one new person = none free for the next one either
        for rows, row in self.candidates(c, cfg, queue(), ledger, now):
            if self.held_until.get(row["key"], 0) > now:
                continue
            new = row["step"] == 0 and not self.thread_account(rows, ledger)
            if new and no_box_for_new:
                continue
            if row["step"] == 0 and wants_followups(cfg, c):
                if waiting is None:
                    waiting = self.followups_waiting(cfg, queue(), ledger, now, tz, only=c["id"])
                if waiting:
                    self.note("follow-ups go first: no new people while one is waiting")
                    return
            a = self.pick_account(cfg, c, rows, ledger, cnt, today, now)
            if not a:
                no_box_for_new = no_box_for_new or new
                gap = float(cfg.get("mailbox_gap_min") or 0) * 60                # a mailbox that is only resting: look again when it has
                self._wait.extend(t for t in (v + gap for v in cnt["last"].values()) if t > now)
                self.res["skipped"] += 1
                continue
            first, _, mids = self.mids_of(rows, ledger)
            prev_mid = next((r["mid"] for r in sorted(ledger, key=lambda r: r["step"]) if r["lead_id"] == row["lead_id"]
                             and r["step"] == row["step"] - 1 and r.get("mid")), "") or row.get("prev_mid") or ""
            try:
                outcome = self.send_one(c, a, row, first, prev_mid, mids, now, tz)
            except Held as why:
                self.held_until[row["key"]] = now + HOLD_RECHECK
                self.res["held"] += 1
                if why.kind == "cannot":
                    self.note("a safety check could not be made: nothing is sent")
                    return
                holds += 1
                if holds >= MAX_HOLDS_PER_CYCLE:
                    return
                continue
            if outcome in ("sent", "unsure", "trouble"):
                gap = 60.0 / max(float(c["per_minute"]), 0.05)
                mult = self.rng.uniform(0.75, 1.25) if outcome == "sent" else 1.0
                if not self.dry:
                    self.store.kv_put("pace:" + c["id"], {"next_send_at": now + gap * mult})
                return

    # ---- the last checks, the claim, the send
    def remote_check(self, row: dict) -> None:
        try:
            why = self.store.remote_block(row.get("lead_key") or "", row["to_email"], row.get("channel_id") or "")
        except Exception as ex:  # noqa: BLE001
            raise Held("lists could not be checked (" + type(ex).__name__ + ")", "cannot") from None
        if why:
            raise Held(why)

    def scanner_for(self, a: dict):
        sc = self.scanners.get(a["email"])
        if sc is None:
            own = {x for x in self.secrets}
            sc = self.scanners[a["email"]] = self.scanner_factory({**self.secrets[a["email"].lower()], "email": a["email"]}, own)
        return sc

    def block_row(self, c: dict, row: dict, why: str) -> None:
        if self.dry or self.test:
            return
        self.store.claim({"lead_id": row["lead_id"], "step": row["step"], "to_email": row["to_email"], "campaign_id": c["id"], "state": "blocked",
                          "who": "cloud", "claimed_at": self.now(), "note": why[:60], "test": False})

    def send_one(self, c: dict, a: dict, row: dict, first: str, prev_mid: str, mids: list, now: float, tz) -> str:
        try:
            row = {**row, **self.store.queue_body(row["key"])}              # the text is fetched only for the one email being sent
        except Exception as ex:  # noqa: BLE001
            raise Held("queue could not be read (" + type(ex).__name__ + ")", "cannot") from None
        msg = build_message(c, a, row, first, prev_mid)
        if self.test and row["to_email"].strip().lower() != self.test_to:
            raise Held("test mode only sends to the test address")
        if unfinished(f"{msg['Subject']}\n{compose(c, a, row['body'])}"):
            raise Held("unfinished", "unfinished")
        self.res["checked"] += 1
        if not self.test:
            self.remote_check(row)
        if self.dry:
            self.res["sent"] += 1
            return "sent"
        try:
            verdict = self.scanner_for(a).scan(row["to_email"], mids)
        except Exception as ex:  # noqa: BLE001
            raise Held("mailbox could not be read (" + type(ex).__name__ + ")", "cannot") from None
        if verdict != "clear" and not self.test:
            self.block_row(c, row, verdict)
            raise Held("a " + verdict + " from them is in the mailbox", "scan")
        mid = str(msg["Message-ID"])
        ok, other = self.store.claim({"lead_id": row["lead_id"], "step": row["step"], "to_email": row["to_email"], "campaign_id": c["id"],
                                      "state": "claimed", "who": "cloud", "account_id": a["id"], "mid": mid, "claimed_at": now, "test": self.test})
        if not ok:
            if other and other.get("state") in ("claimed", "sent", "blocked"):
                self._ledger.append(other) if self._ledger is not None and other not in self._ledger else None
            raise Held("another sender already has this email", "repeat")
        mine = {"lead_id": row["lead_id"], "step": row["step"], "to_email": row["to_email"], "campaign_id": c["id"], "state": "claimed", "who": "cloud",
                "account_id": a["id"], "mid": mid, "claimed_at": now, "sent_at": None, "test": self.test}
        if self._ledger is not None:
            self._ledger.append(mine)
        try:
            self.deliver(a, msg)
        except NotSent as ex:
            self.store.ledger_release(row["lead_id"], row["step"], row["to_email"], self.test)
            if mine in (self._ledger or []):
                self._ledger.remove(mine)
            self.trouble(a, ex.cause, now)
            self.res["failed"] += 1
            return "trouble"
        except Exception as ex:  # noqa: BLE001   (the server may have taken it: the claim stays, the Sent folder decides later)
            self.store.ledger_update(row["lead_id"], row["step"], row["to_email"], self.test, note="unsure:" + type(ex).__name__)
            self.res["failed"] += 1
            self.trouble(a, ex, now)
            return "unsure"
        sent_at = self.now()
        self.store.ledger_update(row["lead_id"], row["step"], row["to_email"], self.test, state="sent", sent_at=sent_at, note=None)
        mine.update(state="sent", sent_at=sent_at)
        self.res["sent"] += 1
        return "sent"

    def deliver(self, a: dict, msg: EmailMessage) -> None:
        if self.test and str(msg["To"]).strip().lower() != self.test_to:
            raise NotSent(RuntimeError("test address only"))
        if not self.allowed(a["email"]):
            raise NotSent(RuntimeError("sender not allowed"))
        sec = self.secrets[a["email"].lower()]
        s = self.smtp_conns.get(a["email"])
        try:
            if s is not None:
                try:
                    s.noop()
                except Exception:  # noqa: BLE001  (an idle connection the server closed: nothing has been sent on it)
                    s = None
            if s is None:
                s = self.smtp_factory(a.get("smtp_host") or sec.get("smtp_host") or "smtp.gmail.com", a.get("smtp_port") or sec.get("smtp_port") or 465)
                s.login(a["email"], sec["password"])
                self.smtp_conns[a["email"]] = s
        except Exception as ex:  # noqa: BLE001
            self.smtp_conns.pop(a["email"], None)
            raise NotSent(ex) from None
        try:
            s.send_message(msg)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError, smtplib.SMTPHeloError, smtplib.SMTPNotSupportedError) as ex:
            raise NotSent(ex) from None

    def trouble(self, a: dict, ex: Exception, now: float) -> None:
        """A send failed: the inbox is rested (longer each time) and Kevin is told once. A refused password stops the inbox for the night."""
        st = self.store.kv_get("acct:" + a["id"]) or {}
        n = int(st.get("fails") or 0) + 1
        if isinstance(ex, smtplib.SMTPAuthenticationError):
            retry = now + 12 * 3600
            self.alert("Cloud sender: a mailbox login was refused", "One mailbox's login was refused from GitHub. Cloud stopped using it for 12 hours. Check Google's security page for it.")
        else:
            quota = bool(QUOTA_WORDS.search(str(ex))) and isinstance(ex, smtplib.SMTPException)
            retry = now + (6 * 3600 if quota else min(300 * 2 ** (n - 1), 6 * 3600))
        self.store.kv_put("acct:" + a["id"], {"fails": n, "retry_at": retry, "error": type(ex).__name__})
        self.smtp_conns.pop(a["email"], None)

    # ---- unclear sends and abandoned claims: the Sent folder decides, never a guess
    def settle_open(self, ledger: list, cfg: dict, now: float) -> None:
        by_id = {a["id"]: a for a in cfg.get("accounts", [])}
        for r in ledger:
            if r["state"] != "claimed" or not r.get("mid") or now - r["claimed_at"] < SETTLE_S:
                continue
            a = by_id.get(r.get("account_id") or "")
            if not a or not self.allowed(a["email"]):
                continue
            try:
                found = self.scanner_for(a).in_sent(r["mid"])
            except Exception:  # noqa: BLE001
                continue
            if found == "sent":
                self.store.ledger_update(r["lead_id"], r["step"], r["to_email"], False, state="sent", sent_at=r["claimed_at"], note="settled")
                r["state"], r["sent_at"] = "sent", r["claimed_at"]
            else:
                self.store.ledger_release(r["lead_id"], r["step"], r["to_email"], False)
                r["state"] = "released"


# ------------------------------------------------------------------ entry
def load_secrets() -> dict:
    raw = os.environ.get("ACCOUNTS_JSON", "")
    out = {}
    for a in json.loads(raw) if raw else []:
        if a.get("email") and a.get("password"):
            out[a["email"].strip().lower()] = a
    return out


def make_alert():
    try:
        import reply_watch as RW
    except Exception:  # noqa: BLE001
        return lambda title, text: None
    return lambda title, text: RW.send_email(title, text)


def write_output(**kv) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            for k, v in kv.items():
                f.write(f"{k}={v}\n")


def synthetic_test(secrets: dict, to: str, account: str, domains: tuple):
    """A one-lead queue that can only go to `to`: two emails (the second a follow-up, to prove threading) through one real mailbox."""
    from cloud_store import MemoryStore
    acct_email = account.strip().lower() or next((e for e in secrets if domains and e.endswith(domains)), "")
    if acct_email not in secrets:
        raise SystemExit("test mailbox is not in ACCOUNTS_JSON")
    s = MemoryStore()
    now = time.time()
    s.kv_put("main", {"exported_at": now, "tz": "UTC", "test_mode": False, "suppressed": [],
                      "campaigns": [{"id": "t", "name": "t", "status": "active", "window_start": "00:00", "window_end": "23:59", "weekdays_only": False,
                                     "daily_cap": 10, "per_minute": 6.0, "account_ids": ["a1"], "opt_out": "", "address": ""}],
                      "accounts": [{"id": "a1", "email": acct_email, "name": "Kevin Royson", "signature": "", "role": "sender", "smtp_host": "smtp.gmail.com",
                                    "smtp_port": 465, "imap_host": "imap.gmail.com", "daily_cap": 20, "ramp": False, "paused": False, "state": "connected", "sent": {}}]})
    base = {"campaign_id": "t", "lead_id": "t1", "ord": 0, "to_email": to, "first_subject": "Cloud sender test", "cleared_at": now, "row_hash": "x",
            "thread_account": None, "prev_sent_at": None, "prev_mid": None, "first_mid": None, "lead_key": "email:" + to, "channel_id": ""}
    s.queue_replace([{**base, "key": "t1:0", "step": 0, "subject": "Cloud sender test", "delay_days": 0,
                      "body": "[TEST] This is the cloud sender's test email, step 1 of 2. No lead received it. Sent from GitHub with the laptop not needed."},
                     {**base, "key": "t1:1", "step": 1, "subject": "", "delay_days": 0,
                      "body": "[TEST] Step 2 of 2: this one should sit in the same thread as the first."}])
    return s


def report_usage(store, now: float | None = None) -> None:
    """Add this run's database use to today's total, for the laptop's meter. The one place this program touches a table that is not its
    own: it reads and writes exactly this one key, and it holds three numbers. Never raises."""
    try:
        now = time.time() if now is None else now
        key = f"usage:{datetime.fromtimestamp(now, timezone.utc):%Y-%m-%d}:mail"
        rows, _ = store._send(f"runtime_state?select=value_json&key=eq.{key}")
        old = (rows[0].get("value_json") or {}) if rows else {}
        store._send("runtime_state?on_conflict=key", "POST", [{"key": key, "value_json": {
            "requests": int(old.get("requests") or 0) + store.usage["requests"] + 1, "bytes": int(old.get("bytes") or 0) + store.usage["bytes"] + 500,
            "at": now}}], "resolution=merge-duplicates,return=minimal")
    except Exception as ex:  # noqa: BLE001
        print("usage not reported:", type(ex).__name__)


def main(argv: list[str]) -> int:
    env = os.environ
    secrets = load_secrets()
    alert = make_alert()
    test_to = env.get("TEST_TO", "").strip() if "--test" in argv else ""
    dry = "--dry" in argv
    if "--test" in argv:
        if not test_to:
            print("TEST_TO is not set")
            return 2
        domains = tuple("@" + d.strip().lower().lstrip("@") for d in env.get("SENDER_DOMAINS", "").split(",") if d.strip())
        test_box = env.get("TEST_ACCOUNT", "").strip() or (env.get("CLOUD_ACCOUNTS", "") or "").split(",")[0].strip()      # the one mailbox that may send
        store = synthetic_test(secrets, test_to, test_box, domains)
        cloud = Cloud(store, secrets, test_to=test_to, alert=lambda *a: None)
        for _ in range(3):
            cloud.cycle()
            time.sleep(2)
        cloud.close()
        print(f"test run: {cloud.res['sent']} sent to the test address, {cloud.res['held']} held, {cloud.res['failed']} failed. {'; '.join(cloud.notes)}")
        return 0 if cloud.res["sent"] >= 1 else 1
    if env.get("CLOUD_SEND", "off").strip().lower() != "on" and not dry:
        print("cloud sending is OFF (repository variable CLOUD_SEND is not 'on'): nothing done")
        write_output(chain="no", delay=0)
        return 0
    from cloud_store import SupaStore
    seconds = int(env.get("RUN_SECONDS", "270"))
    end = time.time() + seconds
    every = 10
    cloud = None
    outside = False
    try:
        cloud = Cloud(SupaStore(), secrets, alert=alert, dry=dry)
        while True:
            try:
                cloud.cycle()
            except Exception as ex:  # noqa: BLE001
                print("cycle failed:", type(ex).__name__)
            outside = "outside every sending window" in cloud.notes
            if time.time() + every >= end or dry or outside:
                break
            time.sleep(every)
        print(f"cloud sender: {cloud.res['sent']} sent, {cloud.res['held']} held, {cloud.res['checked']} checked, {cloud.res['failed']} failed. {'; '.join(cloud.notes[:3])}")
    except Exception as ex:  # noqa: BLE001   (a broken database address or key must not end the chain: the next round tries again)
        print("run failed:", type(ex).__name__)
    finally:
        if cloud is not None:
            cloud.close()
            if not dry:
                report_usage(cloud.store)
        write_output(chain="no" if dry else "yes", delay=240 if outside else 30)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
