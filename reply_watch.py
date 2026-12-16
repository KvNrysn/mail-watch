"""Reply watcher: checks the sender mailboxes about once a minute and pushes new replies to a phone through ntfy.

Runs on GitHub Actions (see .github/workflows/watch.yml). Nothing private lives in this file: the mailbox logins come from the
ACCOUNTS_JSON secret and the phone topic from NTFY_TOPIC. Logs stay silent on purpose (this repo is public): only counts are printed.

State is kept in Gmail itself: every message looked at gets the label `ob-notified`, so nothing is told twice and no file is needed.
The first time a mailbox is seen (no such label yet) everything recent is labelled without a push, so old mail never floods the phone.
"""
from __future__ import annotations

import email
import imaplib
import json
import os
import re
import sys
import time
import smtplib
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.message import EmailMessage
from email.header import decode_header, make_header
from email.utils import parseaddr

LABEL = "ob-notified"
READY = "ob-ready"                             # exists once a mailbox has finished its quiet first pass
LOOK_BACK = "newer_than:3d"
FETCH_BYTES = 30000
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "285"))
EVERY = int(os.environ.get("EVERY", "60"))

SUBJECT_AUTO = re.compile(r"^\s*(automatic reply|auto[- ]?reply|autoreply|out of (the )?office|undeliver|delivery (status|failure)|"
                          r"mail delivery|returned mail|failure notice|delivery has failed)", re.I)
BAD_FROM = re.compile(r"(mailer-daemon|postmaster|no[-_.]?reply|do[-_.]?not[-_.]?reply|notifications?@)", re.I)


def decode(v) -> str:
    try:
        return str(make_header(decode_header(str(v or "")))).strip()
    except Exception:  # noqa: BLE001
        return str(v or "").strip()


def body_text(msg) -> str:
    parts = msg.walk() if msg.is_multipart() else [msg]
    for p in parts:
        if p.get_content_type() == "text/plain" and "attachment" not in str(p.get("Content-Disposition", "")).lower():
            try:
                return p.get_payload(decode=True).decode(p.get_content_charset() or "utf-8", "replace")
            except Exception:  # noqa: BLE001
                continue
    for p in parts:
        if p.get_content_type() == "text/html":
            try:
                h = p.get_payload(decode=True).decode(p.get_content_charset() or "utf-8", "replace")
                return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h))
            except Exception:  # noqa: BLE001
                continue
    return ""


def fresh_text(text: str) -> str:
    """Only what the person just wrote: no quoted older mail, no signature trail."""
    out = []
    for line in text.replace("\r", "").split("\n"):
        s = line.strip()
        if s.startswith(">") or re.match(r"^on .{5,120} wrote:?$", s, re.I) or re.match(r"^-{2,}\s*(original message|forwarded)", s, re.I):
            break
        if re.match(r"^(from|sent): ", s, re.I) and out:
            break
        out.append(s)
    return re.sub(r"\s+", " ", " ".join(out)).strip()


def judge(msg, own: set[str]) -> tuple[bool, str]:
    """(is_a_real_reply, why_not). Cheap header rules only: a reply carries In-Reply-To; machines are dropped."""
    frm = parseaddr(str(msg.get("From", "")))[1].lower()
    subj = decode(msg.get("Subject"))
    if not frm:
        return False, "nosender"
    if frm in own:
        return False, "ours"                    # warm-up mail between our own inboxes
    if BAD_FROM.search(frm):
        return False, "system"
    auto = str(msg.get("Auto-Submitted", "")).strip().lower()
    if auto and auto != "no":
        return False, "auto"
    if any(msg.get(h) for h in ("X-Autoreply", "X-Autorespond", "X-Auto-Reply", "X-Autoresponder", "X-Vacation", "List-Id", "List-Unsubscribe")):
        return False, "auto"
    if str(msg.get("Precedence", "")).strip().lower() in ("bulk", "junk", "list", "auto_reply", "auto-reply"):
        return False, "auto"
    ctype = str(msg.get("Content-Type", "")).lower()
    if "multipart/report" in ctype or "delivery-status" in ctype:
        return False, "bounce"
    if SUBJECT_AUTO.search(subj):
        return False, "auto"
    if not (msg.get("In-Reply-To") or msg.get("References")):
        return False, "notreply"
    return True, ""


def send_email(title: str, message: str) -> bool:
    """The alert as an email to ALERT_TO, sent from one spare mailbox (ALERT_SMTP: {"email","password","host","port"})."""
    to, raw = os.environ.get("ALERT_TO", "").strip(), os.environ.get("ALERT_SMTP", "")
    if not to or not raw:
        return False
    try:
        cfg = json.loads(raw)
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = cfg["email"], to, title[:150]
        msg.set_content(message)
        with smtplib.SMTP_SSL(cfg.get("host") or "smtp.gmail.com", int(cfg.get("port") or 465), timeout=30) as s:
            s.login(cfg["email"], cfg["password"])
            s.send_message(msg)
        return True
    except Exception:  # noqa: BLE001
        return False


def send_ntfy(topic: str, title: str, message: str, priority: int, tags: str) -> bool:
    data = json.dumps({"topic": topic, "title": title[:120], "message": message[:400], "priority": priority, "tags": [tags]}).encode()
    req = urllib.request.Request("https://ntfy.sh/", data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return 200 <= r.status < 300
    except Exception:  # noqa: BLE001
        return False


def push(topic: str, title: str, message: str, priority: int = 4, tags: str = "email") -> bool:
    """True when at least one channel (email, phone app) took it. Only the channels that are set up are tried."""
    ok = []
    if os.environ.get("ALERT_TO") and os.environ.get("ALERT_SMTP"):
        ok.append(send_email(title, message))
    if topic:
        ok.append(send_ntfy(topic, title, message, priority, tags))
    return any(ok)


def spam_folder(m) -> str | None:
    typ, data = m.list()
    for raw in data or []:
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        if "\\Junk" in line:
            mt = re.search(r'"([^"]+)"\s*$', line) or re.search(r'\s(\S+)\s*$', line)
            return mt.group(1).strip('"') if mt else None
    return None


def quoted(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


class Box:
    """One mailbox kept open between checks (a login a minute would look like an attack to Google)."""

    def __init__(self, acct: dict, connect=None):
        self.email = acct["email"].strip().lower()
        self.host = acct.get("imap_host") or "imap.gmail.com"
        self.password = acct["password"]
        self.connect = connect or (lambda host: imaplib.IMAP4_SSL(host, 993, timeout=60))
        self.m = None
        self.folder = ""
        self.first = None                      # True while this mailbox has no label yet
        self.spam = None

    def open(self) -> None:
        self.m = self.connect(self.host)
        self.m.login(self.email, self.password)
        typ, data = self.m.list()
        names = b" ".join(x for x in data or [] if isinstance(x, bytes))
        self.first = READY.encode() not in names
        self.spam = spam_folder(self.m)

    def close(self) -> None:
        try:
            self.m.logout()
        except Exception:  # noqa: BLE001
            pass
        self.m = None

    def select(self, folder: str) -> None:
        typ, _ = self.m.select(quoted(folder) if " " in folder or "[" in folder else folder)
        if typ != "OK":
            raise RuntimeError("folder")
        self.folder = folder

    def new_uids(self) -> list[int]:
        self.m.noop()
        typ, data = self.m.uid("search", None, "X-GM-RAW", f'"{LOOK_BACK} -label:{LABEL}"')
        if typ != "OK":
            raise RuntimeError("search")
        return sorted(int(x) for x in (data[0] or b"").split())

    def fetch(self, uid: int):
        typ, d = self.m.uid("fetch", str(uid), f"(BODY.PEEK[]<0.{FETCH_BYTES}>)")
        raw = next((x[1] for x in d or [] if isinstance(x, tuple)), None) if typ == "OK" else None
        return email.message_from_bytes(raw) if raw else None

    def label(self, uids: list[int]) -> None:
        for i in range(0, len(uids), 50):
            chunk = ",".join(str(u) for u in uids[i:i + 50])
            self.m.uid("store", chunk, "+X-GM-LABELS", f"({LABEL})")


def check_box(box: Box, own: set[str], topic: str, idx: int, dry: bool = False, include_spam: bool = False) -> dict:
    """One pass over one mailbox: returns counts only."""
    res = {"alerts": 0, "seen": 0, "silent": 0}
    folders = ["INBOX"] + ([box.spam] if include_spam and box.spam else [])
    for folder in folders:
        box.select(folder)
        uids = box.new_uids()
        res["seen"] += len(uids)
        if not uids:
            continue
        done: list[int] = []
        for uid in uids:
            msg = box.fetch(uid)
            if msg is None:
                continue                       # not labelled: tried again next minute
            done.append(uid)
            ok, _why = judge(msg, own)
            if box.first or not ok:
                res["silent"] += 1
                continue
            name = decode(parseaddr(str(msg.get("From", "")))[0]) or parseaddr(str(msg.get("From", "")))[1]
            text = fresh_text(body_text(msg))
            subj = decode(msg.get("Subject"))
            where = "  (in SPAM)" if folder != "INBOX" else ""
            if not dry:
                if not push(topic, f"Reply from {name}{where}", f"{subj}\n{text[:240]}", priority=4 if folder == "INBOX" else 3):
                    done.remove(uid)           # not told: not labelled, tried again next minute
                    continue
            res["alerts"] += 1
        if done and not dry:
            box.label(done)
    if not dry and box.first:
        try:
            box.m.create(READY)                # only now: a pass that broke half way is repeated quietly
        except Exception:  # noqa: BLE001
            pass
        box.first = False                      # the quiet first pass is over
    return res


def run(accounts: list[dict], topic: str, connect=None, dry: bool = False, seconds: int = RUN_SECONDS, every: int = EVERY) -> dict:
    own = {a["email"].strip().lower() for a in accounts} | {e.strip().lower() for e in os.environ.get("OWN_EXTRA", "").split(",") if e.strip()}
    boxes = [Box(a, connect) for a in accounts]
    total = {"alerts": 0, "seen": 0, "silent": 0, "failed": 0}
    first_cycle = True
    hour_start = datetime.now(timezone.utc).minute < 5
    end = time.time() + seconds
    failed_idx: set[int] = set()

    def guarded(i: int, box: Box, spam: bool):
        try:
            if box.m is None:
                box.open()
            return i, check_box(box, own, topic, i, dry, include_spam=spam), None
        except Exception as e:  # noqa: BLE001
            try:
                box.close()
            except Exception:  # noqa: BLE001
                pass
            return i, None, type(e).__name__

    while True:
        with ThreadPoolExecutor(max_workers=6) as ex:
            outs = list(ex.map(lambda t: guarded(t[0], t[1], first_cycle), enumerate(boxes)))
        for i, r, err in outs:
            if r:
                for k in ("alerts", "seen", "silent"):
                    total[k] += r[k]
                failed_idx.discard(i)
            else:
                failed_idx.add(i)
                print(f"mailbox {i + 1}: {err}")
        first_cycle = False
        if time.time() + every >= end:
            break
        time.sleep(every)
    total["failed"] = len(failed_idx)
    if failed_idx and hour_start and not dry:       # once an hour at most (the job restarts every 5 minutes)
        push(topic, "Mailbox problem", f"{len(failed_idx)} mailbox(es) could not be checked: #{', #'.join(str(i + 1) for i in sorted(failed_idx))}", priority=3, tags="warning")
    for b in boxes:
        if b.m is not None:
            b.close()
    return total


def main() -> int:
    raw, topic = os.environ.get("ACCOUNTS_JSON", ""), os.environ.get("NTFY_TOPIC", "").strip()
    emailing = bool(os.environ.get("ALERT_TO") and os.environ.get("ALERT_SMTP"))
    if "--test" in sys.argv:
        ok = push(topic, "Test alert from mail-watch", "If you can read this, reply alerts reach you.\nSent from GitHub, laptop not needed.")
        print("test alert sent" if ok else "test alert FAILED")
        return 0 if ok else 1
    if not raw or not (topic or emailing):
        print("missing ACCOUNTS_JSON or an alert channel")
        return 2
    accounts = json.loads(raw)
    dry = "--dry" in sys.argv
    t = run(accounts, topic, dry=dry)
    print(f"checked {len(accounts)} mailboxes: {t['alerts']} alerts, {t['silent']} skipped, {t['failed']} failed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
