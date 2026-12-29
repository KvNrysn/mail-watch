"""Where the cloud sender keeps its private state: Supabase (tables in cloud_setup.sql), or memory for tests.

Nothing in this file is private: addresses and keys come from the environment (SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY).
Both stores answer the same calls, so the sender and the laptop's guard run unchanged against either.

The one call that matters for safety is claim(): it INSERTs the ledger row for "this email, to this address, this step". The database's
unique indexes let exactly one inserter win, whoever it is (laptop or cloud, even at the same instant). Whoever loses sends nothing.
"""
from __future__ import annotations

import gzip
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime

PAGE = 1000
WRITABLE = ("cloud_config", "cloud_queue", "cloud_ledger", "cloud_lease")      # the only tables this code ever changes
READABLE = ("do_not_contact", "lead_channels")                                 # the only other tables it ever reads (never changes)


class StoreError(Exception):
    pass


def q(v) -> str:
    return urllib.parse.quote(str(v), safe="")


def _iso_to_epoch(s: str) -> float:
    from datetime import datetime, timezone
    s = str(s or "").strip().replace("Z", "+00:00")
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return 0.0
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


GOODBYE_AGAIN_S = 80 * 86400       # after this long the same address may get another goodbye (a soft no can be written to again in 3 months)


def claim_goodbye(store, row: dict, now: float) -> tuple[bool, dict | None]:
    """The lock for a goodbye, used by the laptop and the cloud alike. Goodbyes live in the ledger under steps -1, -2, ... so one address
    gets one goodbye, whoever sends it. (True, the row we now hold) or (False, the row that is in the way)."""
    for k in range(1, 6):
        mine = {**row, "step": -k}
        ok, other = store.claim(mine)
        if ok:
            return True, mine
        if not other or other.get("state") != "sent" or now - float(other.get("sent_at") or now) < GOODBYE_AGAIN_S:
            return False, other
    return False, None


def _epoch_to_iso(t: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


class SupaStore:
    """Supabase over plain REST. Standard library only."""

    def __init__(self, url: str | None = None, key: str | None = None, timeout: float = 30, meter=None):
        self.url = (url or os.environ.get("SUPABASE_URL", "")).strip().rstrip("/")
        self.key = (key or os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")).strip()
        self.timeout = timeout
        self.meter = meter                    # called with the bytes of every answer (the laptop counts them in its own file)
        self.usage = {"requests": 0, "bytes": 0}
        self.skew = 0.0                       # server clock minus ours, learnt from every answer's Date header
        if not (self.url and self.key):
            raise StoreError("no Supabase address or key")

    def _req(self, path: str, method: str = "GET", body=None, prefer: str = ""):
        table = re.split(r"[?/]", path, 1)[0]
        if method != "GET" and table not in WRITABLE:
            raise StoreError("refused: this client may only write its own cloud_* tables")       # the service key can do more; this code never will
        if method == "GET" and table not in WRITABLE and table not in READABLE:
            raise StoreError("refused: this client may only read its own tables and the two never-contact lists")
        return self._send(path, method, body, prefer)

    def _count(self, raw: bytes, headers) -> bytes:
        """Count one answer (the bytes that came over the line, + 500 for its headers) and unpack it."""
        self.usage["requests"] += 1
        self.usage["bytes"] += len(raw) + 500
        if self.meter:
            self.meter(len(raw))
        return gzip.decompress(raw) if raw and str((headers or {}).get("Content-Encoding") or "").lower() == "gzip" else raw

    def _send(self, path: str, method: str = "GET", body=None, prefer: str = ""):
        h = {"apikey": self.key, "Authorization": "Bearer " + self.key, "Accept-Encoding": "gzip"}
        if body is not None:
            h["Content-Type"] = "application/json"
        if prefer:
            h["Prefer"] = prefer
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{self.url}/rest/v1/{path}", data=data, method=method, headers=h)
        last = None
        for attempt in (1, 2, 3):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    raw = self._count(r.read(), r.headers)
                    try:
                        self.skew = parsedate_to_datetime(r.headers["Date"]).timestamp() - time.time()
                    except Exception:  # noqa: BLE001
                        pass
                    return (json.loads(raw) if raw else None), r.status
            except urllib.error.HTTPError as e:
                text = self._count(e.read(), e.headers).decode("utf-8", "replace")
                if e.code == 409:
                    return None, 409          # a unique index said no: somebody else already has it
                if e.code >= 500 and method == "GET" and attempt < 3:
                    last = StoreError(f"Supabase said {e.code}")
                    time.sleep(attempt)
                    continue
                raise StoreError(f"Supabase said {e.code}: {text[:160]}") from None
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                last = StoreError(f"could not reach Supabase ({type(e).__name__})")
                if method == "GET" and attempt < 3:      # a read is safe to repeat; a write is not
                    time.sleep(attempt)
                    continue
                raise last from None
        raise last or StoreError("Supabase failed")

    def _all(self, path: str) -> list:
        out, off = [], 0
        sep = "&" if "?" in path else "?"
        while True:
            part, _ = self._req(f"{path}{sep}limit={PAGE}&offset={off}")
            part = part or []
            out += part
            if len(part) < PAGE:
                return out
            off += PAGE

    # ---- time
    def now(self) -> float:
        return time.time() + self.skew

    # ---- key/value (config the laptop exported, pacing)
    def kv_get(self, key: str):
        rows, _ = self._req(f"cloud_config?id=eq.{q(key)}&select=value")
        return rows[0]["value"] if rows else None

    def kv_put(self, key: str, value) -> None:
        self._req("cloud_config", "POST", {"id": key, "value": value}, "resolution=merge-duplicates,return=minimal")

    # ---- many rows of one kind: "in:..." is mail the cloud reader saved, "cur:..." is how far it has read
    def kv_list(self, prefix: str, since: str = "", values: bool = True, limit: int = 1000) -> list:
        path = f"cloud_config?id=like.{q(prefix)}*&select=id,updated_at{',value' if values else ''}&order=updated_at.asc,id.asc&limit={int(limit)}"
        rows, _ = self._req(path + (f"&updated_at=gte.{q(since)}" if since else ""))
        return rows or []

    def kv_many(self, keys: list) -> list:
        enc = urllib.parse.quote(",".join('"' + k.replace('"', "") + '"' for k in keys), safe=',"')
        rows, _ = self._req(f"cloud_config?id=in.({enc})&select=id,updated_at,value&order=updated_at.asc,id.asc")
        return rows or []

    def kv_drop_before(self, prefix: str, iso: str) -> None:
        self._req(f"cloud_config?id=like.{q(prefix)}*&updated_at=lt.{q(iso)}", "DELETE", prefer="return=minimal")

    # ---- queue
    LIGHT = ("key,campaign_id,lead_id,step,ord,to_email,first_subject,delay_days,thread_account,prev_sent_at,prev_mid,first_mid,"
             "lead_key,channel_id")

    def queue_all(self, light: bool = False, campaigns=None) -> list:
        """light: without the text. campaigns: only these campaigns' rows (None = all)."""
        only = "" if campaigns is None else "&campaign_id=in.(" + ",".join('"' + q(str(c).replace('"', "")) + '"' for c in campaigns) + ")"
        return self._all(f"cloud_queue?select={self.LIGHT if light else '*'}{only}&order=ord.asc,step.asc,key.asc")

    def queue_body(self, key: str) -> dict:
        rows, _ = self._req(f"cloud_queue?key=eq.{q(key)}&select=body,subject")
        if not rows:
            raise StoreError("queue row gone")
        return rows[0]

    def remote_block(self, lead_key: str, email: str, channel_id: str = "") -> str:
        """The lists the laptop asks right before a send (channels.check): never-contact, an answer, another platform holding the lead.
        "" = free. Raises when it cannot be asked (the caller then sends nothing)."""
        pairs = [("email", email.strip().lower())] + ([("channel_id", channel_id)] if re.match(r"^UC[\w-]{22}$", channel_id or "") else [])
        for kind, value in pairs:
            rows, _ = self._req(f"do_not_contact?kind=eq.{kind}&value=eq.{q(value)}&select=id&limit=1")
            if rows:
                return "on the never-contact list"
        keys = [k for k in dict.fromkeys([lead_key, channel_id, "email:" + email.strip().lower()]) if k]
        for k in keys:
            rows, _ = self._req(f"lead_channels?lead_key=eq.{q(k)}&select=channel,status")
            for r in rows or []:
                if r.get("status") == "replied":
                    return "they already answered, or were stopped"
                if r.get("status") == "active" and r.get("channel") != "email":
                    return f"{r.get('channel')} has them now"
        return ""

    def queue_replace(self, rows: list) -> dict:
        """Make the table equal to `rows`: new or changed rows are written, rows no longer wanted are deleted. Returns counts."""
        have = {r["key"]: r.get("row_hash", "") for r in self._all("cloud_queue?select=key,row_hash")}
        want = {r["key"]: r for r in rows}
        changed = [r for k, r in want.items() if have.get(k) != r["row_hash"]]
        out = self.queue_change(changed, [k for k in have if k not in want])
        return {**out, "kept": len(want) - len(changed)}

    def queue_change(self, changed: list, gone: list) -> dict:
        """Write these rows, delete these keys; nothing is read."""
        for i in range(0, len(changed), 200):
            self._req("cloud_queue", "POST", changed[i:i + 200], "resolution=merge-duplicates,return=minimal")
        for i in range(0, len(gone), 40):
            keys = ",".join('"' + k.replace('"', "") + '"' for k in gone[i:i + 40])
            enc = urllib.parse.quote(keys, safe=',"')
            self._req(f"cloud_queue?key=in.({enc})", "DELETE", prefer="return=minimal")
        return {"written": len(changed), "deleted": len(gone)}

    # ---- ledger
    def own_claims(self, t: float) -> list:
        """The laptop's claims since t that nobody settled yet."""
        return self._all(f"cloud_ledger?select=*&who=eq.laptop&state=eq.claimed&claimed_at=gte.{t}&order=id.asc")

    def goodbye_claims(self, t: float) -> list:
        """The cloud's own goodbyes whose fate is still open."""
        return self._all(f"cloud_ledger?select=*&who=eq.cloud&state=eq.claimed&step=lt.0&claimed_at=gte.{t}&order=id.asc")

    def ledger_since(self, t: float) -> list:
        return self._all(f"cloud_ledger?select=*&claimed_at=gte.{t}&order=id.asc")

    def ledger_after(self, seq: int) -> list:
        return self._all(f"cloud_ledger?select=*&id=gt.{int(seq)}&order=id.asc")

    def claim(self, row: dict) -> tuple[bool, dict | None]:
        """INSERT the row. (True, None) when it is ours; (False, the row that was there) when somebody already has this email."""
        got, status = self._req("cloud_ledger", "POST", row, "return=representation")
        if status == 409:
            found = self.ledger_find(row["lead_id"], row["step"], row["to_email"], row.get("test", False)) \
                or self.ledger_addr(row["to_email"], row["step"])
            return False, found or {"state": "claimed", "who": "unknown"}
        return True, (got or [None])[0]

    def ledger_find(self, lead_id: str, step: int, to_email: str, test: bool = False) -> dict | None:
        rows, _ = self._req(f"cloud_ledger?lead_id=eq.{q(lead_id)}&step=eq.{int(step)}&to_email=eq.{q(to_email)}&test=eq.{str(bool(test)).lower()}&select=*")
        return rows[0] if rows else None

    def ledger_addr(self, to_email: str, step: int) -> dict | None:
        rows, _ = self._req(f"cloud_ledger?to_email=eq.{q(to_email)}&step=eq.{int(step)}&test=eq.false&select=*")
        return rows[0] if rows else None

    def ledger_update(self, lead_id: str, step: int, to_email: str, test: bool, **fields) -> None:
        self._req(f"cloud_ledger?lead_id=eq.{q(lead_id)}&step=eq.{int(step)}&to_email=eq.{q(to_email)}&test=eq.{str(bool(test)).lower()}",
                  "PATCH", fields, "return=minimal")

    def ledger_release(self, lead_id: str, step: int, to_email: str, test: bool) -> None:
        """Take back a claim that certainly sent nothing. Only a row still in state 'claimed' can be removed."""
        self._req(f"cloud_ledger?lead_id=eq.{q(lead_id)}&step=eq.{int(step)}&to_email=eq.{q(to_email)}&test=eq.{str(bool(test)).lower()}&state=eq.claimed",
                  "DELETE", prefer="return=minimal")

    # ---- lease
    def lease_get(self, who: str) -> dict | None:
        rows, _ = self._req(f"cloud_lease?id=eq.{q(who)}&select=*")
        if not rows:
            return None
        r = rows[0]
        r["age_s"] = max(0.0, self.now() - _iso_to_epoch(r["beat_at"]))
        return r

    def lease_beat(self, who: str, info: dict) -> None:
        self._req("cloud_lease", "POST", {"id": who, "info": info}, "resolution=merge-duplicates,return=minimal")

    def lease_cas_owner(self, expect_epoch: int, holder: str, info: dict | None = None) -> bool:
        body = {"holder": holder, "epoch": int(expect_epoch) + 1}
        if info is not None:
            body["info"] = info
        got, _ = self._req(f"cloud_lease?id=eq.owner&epoch=eq.{int(expect_epoch)}", "PATCH", body, "return=representation")
        return bool(got)


class MemoryStore:
    """The same calls, in memory, with a clock the test sets. Behaves like the database: the unique indexes are enforced."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.cfg: dict = {}
        self.stamps: dict = {}
        self.queue: dict = {}
        self.ledger: list = []
        self.lease: dict = {"owner": {"id": "owner", "holder": "laptop", "epoch": 0, "info": {}, "beat": self.clock()}}
        self._seq = 0
        self.lock = threading.Lock()
        self.blocked: dict = {}           # {lead_key / email: reason} the never-contact lists, for tests
        self.down = False                 # a test sets this to simulate Supabase being unreachable

    def _check(self):
        if self.down:
            raise StoreError("could not reach Supabase (test)")

    def now(self) -> float:
        return self.clock()

    def kv_get(self, key):
        self._check()
        return json.loads(json.dumps(self.cfg[key])) if key in self.cfg else None

    def kv_put(self, key, value):
        self._check()
        self.cfg[key] = json.loads(json.dumps(value))
        self.stamps.setdefault(key, _epoch_to_iso(self.clock()))      # like the database: the date a row was first written

    def kv_list(self, prefix, since="", values=True, limit=1000):
        self._check()
        rows = sorted(({"id": k, "updated_at": self.stamps.get(k, ""), **({"value": self.kv_get(k)} if values else {})}
                       for k in self.cfg if k.startswith(prefix) and (not since or _iso_to_epoch(self.stamps.get(k, "")) >= _iso_to_epoch(since))),
                      key=lambda r: (r["updated_at"], r["id"]))
        return rows[:limit]

    def kv_many(self, keys):
        return [r for r in self.kv_list("") if r["id"] in set(keys)]

    def kv_drop_before(self, prefix, iso):
        self._check()
        for r in self.kv_list(prefix, values=False, limit=10 ** 9):
            if _iso_to_epoch(r["updated_at"]) < _iso_to_epoch(iso):
                self.cfg.pop(r["id"], None)
                self.stamps.pop(r["id"], None)

    def queue_all(self, light: bool = False, campaigns=None):
        self._check()
        rows = sorted((dict(r) for r in self.queue.values() if campaigns is None or r["campaign_id"] in campaigns), key=lambda r: (r.get("ord", 0), r["step"]))
        if light:
            for r in rows:
                r.pop("body", None); r.pop("subject", None)
        return rows

    def queue_body(self, key):
        self._check()
        r = self.queue.get(key)
        if not r:
            raise StoreError("queue row gone")
        return {"body": r.get("body", ""), "subject": r.get("subject", "")}

    def remote_block(self, lead_key, email, channel_id=""):
        self._check()
        for k in (lead_key, "email:" + email.strip().lower(), email.strip().lower(), channel_id):
            if k and k in self.blocked:
                return self.blocked[k]
        return ""

    def queue_replace(self, rows):
        self._check()
        have = {k: r.get("row_hash", "") for k, r in self.queue.items()}
        want = {r["key"]: dict(r) for r in rows}
        changed = [k for k, r in want.items() if have.get(k) != r["row_hash"]]
        gone = [k for k in have if k not in want]
        self.queue = want
        return {"written": len(changed), "deleted": len(gone), "kept": len(want) - len(changed)}

    def queue_change(self, changed, gone):
        self._check()
        for r in changed:
            self.queue[r["key"]] = dict(r)
        for k in gone:
            self.queue.pop(k, None)
        return {"written": len(changed), "deleted": len(gone)}

    def own_claims(self, t):
        return [r for r in self.ledger_since(t) if r["who"] == "laptop" and r["state"] == "claimed"]

    def goodbye_claims(self, t):
        return [r for r in self.ledger_since(t) if r["who"] == "cloud" and r["state"] == "claimed" and r["step"] < 0]

    def ledger_since(self, t):
        self._check()
        return [dict(r) for r in self.ledger if r["claimed_at"] >= t]

    def ledger_after(self, seq):
        self._check()
        return [dict(r) for r in self.ledger if r["id"] > seq]

    def _clash(self, row):
        for r in self.ledger:
            if r["lead_id"] == row["lead_id"] and r["step"] == row["step"] and r["to_email"] == row["to_email"] and bool(r["test"]) == bool(row.get("test")):
                return r
            if not row.get("test") and not r["test"] and r["to_email"] == row["to_email"] and r["step"] == row["step"]:
                return r
        return None

    def claim(self, row):
        self._check()
        with self.lock:                                   # the database's unique index, in one lock
            hit = self._clash(row)
            if hit:
                return False, dict(hit)
            self._seq += 1
            full = {"id": self._seq, "test": False, "sent_at": None, "mid": None, "account_id": None, "note": None, "campaign_id": None, **row}
            self.ledger.append(full)
            return True, dict(full)

    def ledger_find(self, lead_id, step, to_email, test=False):
        self._check()
        return next((dict(r) for r in self.ledger if r["lead_id"] == lead_id and r["step"] == step and r["to_email"] == to_email and bool(r["test"]) == bool(test)), None)

    def ledger_addr(self, to_email, step):
        self._check()
        return next((dict(r) for r in self.ledger if r["to_email"] == to_email and r["step"] == step and not r["test"]), None)

    def ledger_update(self, lead_id, step, to_email, test, **fields):
        self._check()
        for r in self.ledger:
            if r["lead_id"] == lead_id and r["step"] == step and r["to_email"] == to_email and bool(r["test"]) == bool(test):
                r.update(fields)

    def ledger_release(self, lead_id, step, to_email, test):
        self._check()
        self.ledger = [r for r in self.ledger if not (r["lead_id"] == lead_id and r["step"] == step and r["to_email"] == to_email
                                                      and bool(r["test"]) == bool(test) and r["state"] == "claimed")]

    def lease_get(self, who):
        self._check()
        r = self.lease.get(who)
        if not r:
            return None
        out = dict(r)
        out["age_s"] = max(0.0, self.clock() - r["beat"])
        return out

    def lease_beat(self, who, info):
        self._check()
        cur = self.lease.get(who) or {"id": who, "holder": None, "epoch": 0}
        self.lease[who] = {**cur, "info": dict(info), "beat": self.clock()}

    def lease_cas_owner(self, expect_epoch, holder, info=None):
        self._check()
        with self.lock:
            cur = self.lease["owner"]
            if cur["epoch"] != expect_epoch:
                return False
            self.lease["owner"] = {**cur, "holder": holder, "epoch": expect_epoch + 1, "beat": self.clock(), **({"info": dict(info)} if info is not None else {})}
            return True
