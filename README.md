# mail-watch

Small scheduled jobs. Settings and logins live in repository secrets, never in this repo.

- `reply_watch.py`: emails an alert on each real reply.
- `cloud_send.py`: sends the approved emails while the laptop is silent. See CLOUD_SEND.md.
- `cloud_read.py`: copies new mail to the private database, where the laptop files it. Read-only on the mailboxes. Switch: repository variable `CLOUD_READ` (`gh variable set CLOUD_READ --body off` stops it).
- `cloud_bye.py` (part of the read job): sends the goodbye to a clear "no" while the laptop is off. Off until the repo variable `CLOUD_BYE` is `on`; needs the secret `CLAUDE_CODE_OAUTH_TOKEN`. `rules/` is made by Outbox's `make_cloud_rules.py`.
