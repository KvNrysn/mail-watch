# mail-watch

Small scheduled jobs. Settings and logins live in repository secrets, never in this repo.

- `reply_watch.py`: emails an alert on each real reply.
- `cloud_send.py`: sends the approved emails while the laptop is silent. See CLOUD_SEND.md.
- `cloud_read.py`: copies new mail to the private database, where the laptop files it. Read-only on the mailboxes. Switch: repository variable `CLOUD_READ` (`gh variable set CLOUD_READ --body off` stops it).
