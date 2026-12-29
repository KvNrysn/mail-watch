"""The goodbye to a "no", sent from the cloud while the laptop is off. Part of the read job (cloud_read.py), switch: CLOUD_BYE.

While Outbox is running it does all of this itself (with its Cancel button), so nothing happens here. Once its heartbeat is older than
LAPTOP_STALE_MIN, each new reply from a lead is sorted with the same rules Outbox uses (rules/, Claude through the same prompt), and a clear
no gets the same goodbye after the same ten minute wait. Outbox books it when it is back on.

What keeps it safe:
  * a goodbye is locked in the ledger before it is sent (cloud_store.claim_goodbye): laptop and cloud can never both send one;
  * only a lead's own address, only the mailbox that wrote to them, only our own domains (SENDER_DOMAINS);
  * nothing when Claude cannot be asked (a fixed "remove me" still counts), when the message is automatic, when they wrote again since,
    when Outbox already dealt with it, or when that mailbox has already written to them since;
  * any doubt or error means nothing is sent: Outbox deals with it when it is back.
Nothing private lives in this file, and the log only ever shows counts.
"""
from __future__ import annotations

import base64
import email
import gzip
import json
import os
import re
import smtplib
import sys
import tempfile
import time
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from pathlib import Path

import cloud_store as CS
import reply_watch as W

sys.path.insert(0, str(Path(__file__).resolve().parent / "rules"))
import autoreply as AR  # noqa: E402
import reading as RD  # noqa: E402
import rejections as RJ  # noqa: E402
import reply_ai  # noqa: E402

STALE_S = float(os.environ.get("LAPTOP_STALE_MIN") or 10) * 60
WAIT_S = 600                      # the same ten minutes Outbox waits after a "no"
LOOK_BACK_S = 2 * 86400           # older than this is left for Outbox
EXPORT_MAX_AGE = 7 * 86400
SETTLE_S = 1200                   # a send of unknown fate: after this long the Sent folder may say "not there"
TRIES = 3


def decode(v) -> str:
    try:
        return str(make_header(decode_header(str(v or "")))).strip()
    except Exception:  # noqa: BLE001
        return str(v or "").strip()


class Sent:
    """A read-only look into one mailbox's Sent folder."""

    def __init__(self, acct: dict, connect=None):
        self.box = W.Box(acct, connect)

    def _find(self, query: str) -> bool:
        if self.box.m is None:
            self.box.open()
            self.folder = None
            for raw in self.box.m.list()[1] or []:
                line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
                if "\\Sent" in line:
                    got = re.search(r'"([^"]+)"\s*$', line) or re.search(r"\s(\S+)\s*$", line)
                    self.folder = got.group(1) if got else None
        if not self.folder or self.box.m.select('"' + self.folder + '"', readonly=True)[0] != "OK":
            raise RuntimeError("folder")
        typ, data = self.box.m.uid("search", None, "X-GM-RAW", '"' + query.replace('"', "") + '"')
        if typ != "OK":
            raise RuntimeError("search")
        return bool((data[0] or b"").split())

    def wrote_since(self, addr: str, since: float) -> bool:
        return self._find(f"to:{addr} after:{int(since)}")

    def has(self, mid: str) -> bool:
        return self._find("rfc822msgid:" + mid.strip().strip("<>"))

    def close(self) -> None:
        if self.box.m is not None:
            self.box.close()


def laptop_silent(store) -> bool:
    beat = store.lease_get("laptop")
    return beat is None or beat["age_s"] >= STALE_S


class Goodbyes:
    def __init__(self, store, secrets: dict, *, domains: tuple, smtp=None, connect=None, alert=None, clock=time.time):
        self.store, self.domains, self.clock = store, domains, clock
        self.secrets = {a["email"].strip().lower(): a for a in secrets}
        self.smtp = smtp or (lambda host, port: smtplib.SMTP_SSL(host, int(port), timeout=45))
        self.connect = connect
        self.alert = alert or (lambda title, text: None)
        self.seen: dict = {}          # id -> (when it was saved, the saved value): each message is downloaded once per run
        self.res = {"sent": 0, "failed": 0, "waiting": 0}
        self.done = self.cfg = None   # asked from the database once per run, only when there is something to look at
        self.settled = False

    # ---- one pass
    def step(self) -> dict:
        now = self.clock()
        if not laptop_silent(self.store):
            return self.res                                  # Outbox is on: it does this itself
        if not self.settled:
            self.settle(now)
            self.settled = True
        listed = self.store.kv_list("in:", CS._epoch_to_iso(now - LOOK_BACK_S), values=False)
        if not listed:
            return self.res
        if self.done is None:
            here = {r["id"] for r in listed}
            self.done = [x for x in self.store.kv_get("bye:done") or [] if x in here]      # older ones are never looked at again
        todo = [r for r in listed if r["id"] not in set(self.done)]
        if not todo:
            return self.res
        if self.cfg is None:
            self.cfg = self.store.kv_get("bye")
        cfg = self.cfg
        if not cfg or not cfg.get("on") or now - float(cfg.get("exported_at") or 0) > EXPORT_MAX_AGE:
            return self.res
        self._fill(cfg)
        fresh = [r["id"] for r in todo if r["id"] not in self.seen][:100]
        if fresh:
            for r in self.store.kv_many(fresh):
                self.seen[r["id"]] = (CS._iso_to_epoch(r["updated_at"]), r["value"])
        by_sender: dict = {}
        finished: list = []
        for r in todo:
            if r["id"] not in self.seen:
                continue
            at, v = self.seen[r["id"]]
            try:
                m = email.message_from_bytes(gzip.decompress(base64.b64decode(v["raw"])))
                frm = parseaddr(str(m.get("From", "")))[1].lower()
                text = RD.strip_quote(RD.body_text(m), tuple(cfg.get("ours") or ()))       # our own opt-out line, quoted, is not their "remove"
                auto = AR.classify(m, decode(m.get("Subject")), text, frm)["auto"]
            except Exception:  # noqa: BLE001
                finished.append(r["id"])
                continue
            if auto or frm not in cfg.get("leads", {}):
                finished.append(r["id"])
                continue
            by_sender.setdefault(frm, []).append((at, r["id"], v, m, text))
        for frm, msgs in by_sender.items():
            msgs.sort(key=lambda x: x[0])
            finished += [x[1] for x in msgs[:-1]]            # only their newest word counts
            at, rid, v, m, text = msgs[-1]
            try:
                if self.answer(cfg, frm, at, v, m, text, now):
                    finished.append(rid)
                else:
                    self.res["waiting"] += 1
            except Exception as ex:  # noqa: BLE001     (not finished: tried again, and Outbox has it too)
                self.res["waiting"] += 1
                print("goodbye check failed:", type(ex).__name__)
        if finished:
            self.done = (self.done + finished)[-1000:]
            self.store.kv_put("bye:done", self.done)
        return self.res

    def _fill(self, cfg: dict) -> None:
        texts = cfg.get("texts") or {}
        RJ.SOFT_TEXT, RJ.DEFAULT_TEXT = texts.get("soft_text", ""), texts.get("default", "")
        RJ.WEBSITE, RJ.WEBSITE_LINE = texts.get("website", ""), texts.get("website_line", "")
        RJ._NOT_A_NAME.update(texts.get("not_a_name") or [])

    def answer(self, cfg: dict, frm: str, at: float, v: dict, m, text: str, now: float) -> bool:
        """One lead's newest message. True: nothing more to do with it, ever. False: look again later."""
        lead = cfg["leads"][frm]
        box = v["box"].strip().lower()
        mid = str(m.get("Message-ID", "") or "").strip()
        acct = (cfg.get("accounts") or {}).get(box)
        if lead.get("done") or frm in (cfg.get("never") or []) or (mid in (lead.get("seen") or []) and not lead.get("queued")):
            return True
        if not acct or box not in self.secrets or not box.endswith(self.domains) or (lead.get("box") and lead["box"] != box):
            return True
        said = RD.words_of(text, decode(m.get("Subject")))
        if not said.strip():
            return True
        opted = RJ.is_opt_out(said)
        if not opted:
            if RJ.ai_says(said) is None:
                return False                                  # Claude cannot be asked: no guessing
            if RJ.machine_wrote(said):
                return True
        if RJ.reply_kind(said) != "negative":
            return True                                       # a yes or anything else waits for a person
        if now - at < WAIT_S:
            return False
        sent = Sent(self.secrets[box], self.connect)
        try:
            if sent.wrote_since(frm, at - 120):
                return True                                   # already answered from this mailbox
        finally:
            sent.close()
        kind = RJ.no_kind(said)
        template = cfg["texts"]["soft_text"] if kind == "soft" else cfg["texts"]["text"]
        body = RJ.goodbye(template, lead.get("name", ""), said)
        if "{" in body or not body.strip():
            return True
        msg = EmailMessage()
        msg["From"] = f"{acct['name']} <{box}>" if acct.get("name") else box
        msg["To"] = frm
        first = lead.get("subject") or decode(m.get("Subject")) or "Re:"
        msg["Subject"] = first if first.lower().startswith("re:") else "Re: " + first
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=box.split("@")[-1])
        if mid:
            msg["In-Reply-To"] = mid
            msg["References"] = " ".join(dict.fromkeys(re.findall(r"<[^<>\s]+>", str(m.get("References", ""))) + [mid]))
        sig = str(acct.get("signature") or "").strip()
        msg.set_content(body + ("\n\n" + sig if sig else ""))
        if not laptop_silent(self.store):
            return False                                      # Outbox just came back: it is theirs
        note = json.dumps({"kind": kind, "subject": str(msg["Subject"]), "body": body, "reply": said[:400]})
        ok, row = CS.claim_goodbye(self.store, {"lead_id": lead["id"], "to_email": frm, "campaign_id": None, "state": "claimed", "who": "cloud",
                                                 "account_id": None, "mid": str(msg["Message-ID"]), "claimed_at": now, "note": note, "test": False}, now)
        if not ok:
            return True
        where = (lead["id"], row["step"], frm, False)
        try:
            server = self.smtp(acct.get("smtp_host") or "smtp.gmail.com", acct.get("smtp_port") or 465)
            server.login(box, self.secrets[box]["password"])
        except Exception:  # noqa: BLE001     (nothing left)
            return self._not_sent(where, frm)
        try:
            server.send_message(msg)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError, smtplib.SMTPHeloError, smtplib.SMTPNotSupportedError):
            return self._not_sent(where, frm)
        except Exception:  # noqa: BLE001     (it may have left: the claim stays, the Sent folder decides later)
            self.res["failed"] += 1
            return True
        finally:
            try:
                server.quit()
            except Exception:  # noqa: BLE001
                pass
        self.store.ledger_update(*where, state="sent", sent_at=self.clock())
        self.res["sent"] += 1
        self.alert("Goodbye sent", f"The cloud sent your goodbye to {frm}.\n\nThey wrote: {said[:300]}")
        return True

    def _not_sent(self, where: tuple, frm: str) -> bool:
        self.store.ledger_release(*where)
        self.res["failed"] += 1
        tries = self.store.kv_get("bye:tries") or {}
        key = f"{where[0]}:{where[1]}"
        tries[key] = tries.get(key, 0) + 1
        self.store.kv_put("bye:tries", tries)
        if tries[key] >= TRIES:
            self.alert("Goodbye not sent", f"The cloud could not send the goodbye to {frm}. Outbox will try when it is on.")
            return True
        return False

    def settle(self, now: float) -> None:
        """A goodbye whose send ended in doubt: the mailbox's Sent folder says whether it left."""
        for r in self.store.goodbye_claims(now - 3 * 86400):
            if r.get("test") or now - r["claimed_at"] < SETTLE_S:
                continue
            box = str(r.get("mid") or "").strip("<>").split("@")[-1]
            found = None
            for addr, secret in self.secrets.items():
                if addr.endswith("@" + box) and found is not True:
                    sent = Sent(secret, self.connect)
                    try:
                        found = sent.has(r["mid"])
                    except Exception:  # noqa: BLE001
                        found = None
                        break
                    finally:
                        sent.close()
            if found is True:
                self.store.ledger_update(r["lead_id"], r["step"], r["to_email"], False, state="sent", sent_at=r["claimed_at"])
            elif found is False:
                self.store.ledger_release(r["lead_id"], r["step"], r["to_email"], False)


def switch_on_claude(folder: str | None = None) -> None:
    reply_ai.switch_on("claude", Path(folder or tempfile.mkdtemp()))


def check_claude() -> bool:
    """One made-up reply, to prove the key works. Sends nothing."""
    switch_on_claude()
    return RJ.ai_says("no thanks, we are not looking for this") in ("soft_no", "hard_no")


def make(store, accounts: list) -> Goodbyes:
    switch_on_claude()
    domains = tuple("@" + d.strip().lower().lstrip("@") for d in os.environ.get("SENDER_DOMAINS", "").split(",") if d.strip())
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    return Goodbyes(store, accounts, domains=domains or ("@nothing.invalid",), alert=lambda t, x: W.push(topic, t, x, priority=3))
