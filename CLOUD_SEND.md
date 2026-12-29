# Cloud sending: how it works, and how to switch it off

**What it does.** When the laptop is off or asleep, a GitHub job sends the same approved emails under the same rules. When the laptop is on, only the laptop sends. No logins, leads or message text are in this public repo or its logs (logs show counts only).

## Where things live
| Thing | Place |
|---|---|
| Code | this public repo (unlimited free Actions minutes) |
| Mailbox logins (the 10 sender mailboxes only) | GitHub secret `ACCOUNTS_JSON` |
| Which domains may send | secret `SENDER_DOMAINS` (nothing set = nobody may send) |
| Leads, queue, ledger, heartbeat | private Supabase tables (`cloud_setup.sql`), Supabase service key in secrets |
| Alerts to you | secret `ALERT_SMTP` / `ALERT_TO` (alerts only, never outreach) |

Why Supabase: the laptop already talks to it; its unique index gives an atomic "claim" per email; a private repo would only get 2,000 free minutes a month and the window alone needs about 6,500 (5 h x 5 nights x 4.3 weeks).

## Who sends (two locks, not one)
1. **Lease.** The laptop's Outbox beats every 2 minutes. The cloud may send only if that beat is older than 10 minutes, inside a sending window, and the laptop was last seen running the guarded app. The moment the laptop beats again, the cloud stops (checked every 10 s) and hands back. The laptop waits while a fresh cloud beat says the cloud is mid-send.
2. **Ledger (the real safety).** Before any SMTP, either side INSERTs a row for (lead, step, address). The database lets one inserter win. A conflict, or a database that cannot be reached, means nothing is sent. So even if both wake in the same second, one email leaves.

An email that may or may not have left (a timeout after DATA) keeps its claim and is never re-sent on a guess. After 20 minutes the Sent folder decides: found = booked as sent, absent = released.

## What moves between them
- Laptop writes (every 2 min): the emails still to send with their text, mailbox and campaign settings, the suppression list, today's counts. Replied / marked / stopped / held leads are dropped from the queue, so the cloud never sees them. Nothing with a password.
- Cloud writes: ledger rows (claimed, sent, blocked), pacing, its heartbeat.
- Laptop pulls (every 2 min): cloud sends are booked into `state.json` with the app's own `book_sent` (message id, counters, status). Cloud "found a reply or bounce" marks hold the lead.
- Replies are never lost: they stay in the mailbox, and the laptop reads them by its own cursor when it is back.

## Rules the cloud follows (copied, and tested against the real app)
Window 20:00-01:00 weekdays in Outbox's timezone (exported from the laptop), 100/day per campaign and the mailbox limit and ramp (counted by calendar date, exactly like the app), per-send gap of 60 s x 0.75-1.25, a thread keeps its mailbox, follow-ups first (nobody new is emailed while one is due in any campaign; the switch is in Outbox, campaign settings, Sending speed), follow-up only after its delay and not when more than 30 days overdue, unfinished text is never sent.
**Before every send:** the mailbox is searched (Gmail) for anything from that person, a bounce about them, any reply in the thread, and the spam folder; the never-contact and other-platform lists are asked live. Any doubt or error = no send.

## Google risk, and how it is kept small
- Mail from Google SMTP does not carry the sender's IP, so the GitHub address does not touch deliverability. The risk is account security: a login from a new datacenter address for mailboxes that normally log in from your VPN.
- The reply watcher already logs into the same 10 mailboxes (IMAP) from GitHub without a problem. SMTP is the new part.
- One login per mailbox per 5-minute run, the connection is reused; same pacing and limits as the laptop; no bursts.
- Start small: `CLOUD_ACCOUNTS` (one mailbox), `CLOUD_MAX_PER_DAY` (e.g. 10), `CLOUD_ONLY_LEAD` (one lead). Raise over several nights while watching Google's security alerts for those mailboxes.
- The proxy/VPN in `mailnet.py` is needed on the laptop only (this network blocks mail ports). The runner connects directly.

## Switch it on
Needs your yes first (the Outbox patch is staged, not applied). Then: paste `cloud_setup.sql` in Supabase; add secrets `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `SENDER_DOMAINS`, `TEST_TO`; apply the staged Outbox patch and restart Outbox once; create `outbox/data/cloud_guard.json` with `{"on": true}`; set variable `CLOUD_SEND=on`; run the `send` workflow once (it chains itself).

## Switch it off (any one is enough)
1. `gh variable set CLOUD_SEND --body off --repo KvNrysn/mail-watch`: the chain ends within one run.
2. `gh workflow disable send.yml --repo KvNrysn/mail-watch`.
3. Remove the secret `SENDER_DOMAINS`: nobody is allowed to send (the reply watcher keeps working).
4. On the laptop: set `"on": false` in `data/cloud_guard.json`: the app stops claiming, beating and exporting. After that the cloud sees a silent laptop but the guard flag is old, so lower risk: use 1 or 2 as well.

If a lead is held by mistake: `python cloud_guard.py unblock LEAD_ID` on the laptop.

## Not covered
Instagram and LinkedIn (need your logged-in browser). Warm-up mail. The goodbye replies to "no" answers (the laptop sends them when it is back). Time zones with daylight saving are exported as a name, not tested here.
