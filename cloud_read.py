"""Reply reader: copies every new message of the sender mailboxes into the private database, where Outbox picks it up and files it.

Runs on GitHub Actions (see .github/workflows/read.yml), laptop or no laptop, about once a minute. Nothing private lives in this file, and
the log only ever shows counts.

The mailboxes are only LOOKED AT: folders are opened read-only and messages are fetched with PEEK, so nothing is marked read, labelled,
moved or deleted. How far it has read is kept per folder in the database ("cur:" rows) and only moves on after a message is safely saved.
Outbox does the answering. The one exception is the goodbye to a "no" while the laptop is off (cloud_bye.py, switch CLOUD_BYE). Phone /
email alerts are reply_watch.py's job.
"""
from __future__ import annotations

import base64
import email
import gzip
import hashlib
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr

import reply_watch as W

MAX_BYTES = 100_000          # enough for the words of any reply or bounce notice; attachments beyond it are cut off
KEEP_DAYS = 14               # saved copies older than this are removed
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "285"))
EVERY = int(os.environ.get("EVERY", "60"))


def key_of(*parts: str) -> str:
    return hashlib.sha1("\n".join(parts).encode("utf-8", "replace")).hexdigest()[:32]


def wanted(msg, own: set) -> bool:
    """Could this be from a person, or a bounce? Our own mail, newsletters and system notices are not copied."""
    frm = parseaddr(str(msg.get("From", "")))[1].lower()
    if not frm or frm in own or not str(msg.get("Message-ID", "") or "").strip():
        return False
    if "mailer-daemon" in frm or "postmaster" in frm:
        return True
    return not (W.BAD_FROM.search(frm) or msg.get("List-Id") or msg.get("List-Unsubscribe"))


def saved(box: str, raw: bytes, spam: bool) -> dict:
    return {"box": box, "spam": spam, "raw": base64.b64encode(gzip.compress(raw)).decode()}


class Box(W.Box):
    place = None             # how far it has read: asked from the database once per run, not once a minute

    def look(self, folder: str) -> tuple[int, int]:
        """(the folder's validity number, the number the next message will get)."""
        typ, data = self.m.status(W.quoted(folder), "(UIDNEXT UIDVALIDITY)")
        text = b" ".join(x for x in data or [] if isinstance(x, bytes))
        nxt, val = re.search(rb"UIDNEXT (\d+)", text), re.search(rb"UIDVALIDITY (\d+)", text)
        if typ != "OK" or not (nxt and val):
            raise RuntimeError("status")
        return int(val.group(1)), int(nxt.group(1))


def read_folder(box: Box, store, folder: str, place: dict, name: str, own: set) -> int:
    """Save what is new in one folder. place[name] = [validity, last uid read]; it is moved on only as far as things were saved."""
    validity, nxt = box.look(folder)
    had = place.get(name)
    if not had or had[0] != validity:                       # the first look: start from here (Outbox has read everything older)
        place[name] = [validity, nxt - 1]
        return 0
    last = had[1]
    if nxt - 1 <= last:
        return 0
    typ, _ = box.m.select(W.quoted(folder), readonly=True)
    if typ != "OK":
        raise RuntimeError("folder")
    typ, data = box.m.uid("search", None, f"UID {last + 1}:*")
    if typ != "OK":
        raise RuntimeError("search")
    n = 0
    for uid in sorted(u for u in (int(x) for x in (data[0] or b"").split()) if u > last):
        typ, d = box.m.uid("fetch", str(uid), f"(BODY.PEEK[]<0.{MAX_BYTES}>)")
        raw = next((x[1] for x in d or [] if isinstance(x, tuple)), None) if typ == "OK" else None
        if not raw:
            raise RuntimeError("fetch")                     # not moved on: tried again in a minute
        msg = email.message_from_bytes(raw)
        if wanted(msg, own):
            store.kv_put("in:" + key_of(box.email, str(msg.get("Message-ID", "")).strip()), saved(box.email, raw, name == "spam"))
            n += 1
        place[name] = [validity, uid]
    return n


def check_box(box: Box, store, own: set, dry: bool = False) -> int:
    key = "cur:" + key_of(box.email)
    if box.place is None:
        box.place = store.kv_get(key) or {}
    place = box.place
    before = json.dumps(place, sort_keys=True)
    n = 0
    try:
        for name, folder in (("inbox", "INBOX"), ("spam", box.spam)):
            if not folder:
                continue
            if dry:
                box.look(folder)
            else:
                n += read_folder(box, store, folder, place, name, own)
    finally:
        if not dry and json.dumps(place, sort_keys=True) != before:
            store.kv_put(key, place)
    return n


def run(accounts: list, store, connect=None, dry: bool = False, seconds: int = RUN_SECONDS, every: int = EVERY, after=None) -> dict:
    own = {a["email"].strip().lower() for a in accounts} | set((store.kv_get("read:own") or {}).get("own") or [])
    boxes = [Box(a, connect) for a in accounts]
    total = {"saved": 0, "failed": 0}
    failed: set = set()
    end = time.time() + seconds

    def guarded(i: int):
        box = boxes[i]
        try:
            if box.m is None:
                box.open()
            return i, check_box(box, store, own, dry), None
        except Exception as e:  # noqa: BLE001
            box.close()
            return i, 0, type(e).__name__

    while True:
        with ThreadPoolExecutor(max_workers=6) as ex:
            outs = list(ex.map(guarded, range(len(boxes))))
        for i, n, err in outs:
            total["saved"] += n
            if err:
                failed.add(i)
                print(f"mailbox {i + 1}: {err}")
            else:
                failed.discard(i)
        if after and not dry:
            try:
                after()                                       # the goodbyes, when they are switched on (cloud_bye.py)
            except Exception as e:  # noqa: BLE001
                print(f"goodbye step: {type(e).__name__}")
        if dry or time.time() + every >= end:
            break
        time.sleep(every)
    for b in boxes:
        if b.m is not None:
            b.close()
    total["failed"] = len(failed)
    return total


def report_usage(store) -> None:
    """Add this run's database use to today's total, for the laptop's meter (the same three numbers cloud_send.py keeps). Never raises."""
    try:
        now = time.time()
        key = f"usage:{datetime.fromtimestamp(now, timezone.utc):%Y-%m-%d}:read"
        rows, _ = store._send(f"runtime_state?select=value_json&key=eq.{key}")
        old = (rows[0].get("value_json") or {}) if rows else {}
        store._send("runtime_state?on_conflict=key", "POST", [{"key": key, "value_json": {
            "requests": int(old.get("requests") or 0) + store.usage["requests"] + 1, "bytes": int(old.get("bytes") or 0) + store.usage["bytes"] + 500,
            "at": now}}], "resolution=merge-duplicates,return=minimal")
    except Exception as ex:  # noqa: BLE001
        print("usage not reported:", type(ex).__name__)


def write_output(**kv) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.writelines(f"{k}={v}\n" for k, v in kv.items())


def main(argv: list) -> int:
    dry = "--dry" in argv
    if os.environ.get("CLOUD_READ", "off").strip().lower() != "on" and not dry:
        print("cloud reading is OFF (repository variable CLOUD_READ is not 'on'): nothing done")
        write_output(chain="no")
        return 0
    raw = os.environ.get("ACCOUNTS_JSON", "")
    if not raw:
        print("missing ACCOUNTS_JSON")
        return 2
    from cloud_store import SupaStore
    accounts = json.loads(raw)
    try:
        store = SupaStore()
        bye = None
        if os.environ.get("CLOUD_BYE", "off").strip().lower() == "on":
            import cloud_bye
            bye = cloud_bye.make(store, accounts)
        total = run(accounts, store, dry=dry, after=bye.step if bye else None)
        if bye:
            print(f"goodbyes: {bye.res['sent']} sent, {bye.res['failed']} failed, {bye.res['waiting']} waiting")
        if dry and os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
            import cloud_bye
            print("Claude: works" if cloud_bye.check_claude() else "Claude: could NOT be asked")
        print(f"{'looked at' if dry else 'read'} {len(accounts)} mailboxes: {total['saved']} saved, {total['failed']} failed")
        first_of_hour = datetime.now(timezone.utc).minute < 5
        if not dry:
            store.kv_put("read:status", {"at": time.time(), **total})
            if first_of_hour:
                store.kv_drop_before("in:", (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).isoformat())
                if total["failed"]:
                    W.push(os.environ.get("NTFY_TOPIC", "").strip(), "Mailbox problem",
                           f"The cloud reader could not read {total['failed']} mailbox(es).", priority=3, tags="warning")
            report_usage(store)
    except Exception as ex:  # noqa: BLE001   (a broken database address or key must not end the chain: the next round tries again)
        print("run failed:", type(ex).__name__)
        time.sleep(0 if dry else 60)
    write_output(chain="no" if dry else "yes")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
