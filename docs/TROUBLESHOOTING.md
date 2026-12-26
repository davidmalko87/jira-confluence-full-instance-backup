# Troubleshooting & FAQ

Run `jira-confluence-backup --test-connection` (or menu → **8) Test connections**;
from a clone, `python main.py` takes the same flags) first — it checks Jira,
Confluence, and storage and tells you exactly which one is wrong.

## Jira

| Symptom | Cause | Fix |
|---|---|---|
| `Test connections` → **HTTP 204** | **This is success** — authenticated, just no previous backup task yet | Nothing to do |
| `MISSING required cookie(s)` | The pasted blob lacks `tenant.session.token` / `atlassian.xsrf.token` | Re-grab via **Copy as cURL** (see below) |
| `HTTP 403: ... only accessible from the UI` (Test connections) or `Cookie auth rejected - cookies likely expired` (backup stage) | The same 403 body from Atlassian's UI-only gate: most often the session cookies have expired; otherwise the blob didn't come from a real browser request. Test connections labels it "not a cookie problem", the backup stage "cookies likely expired" | Re-grab a fresh **Copy as cURL** from a logged-in request (Network tab), not a hand-built blob, and refresh the cookies |
| `HTTP 403 - likely expired/invalid cookies` (Test connections) or `403 from runbackup: ...` (backup stage, exit 1) | The `tenant.session.token` JWT expired (~30 days) or is invalid | Refresh the cookie blob (re-do Copy as cURL) |
| `HTTP 200, but a web page instead of a task id` (Test connections) | Atlassian answered with its login page: the session has expired | Refresh the cookies |
| Jenkins Jira stage exits **code 2** (`jira-confluence-backup`: exit 1) | The UI-only gate rejected the cookies (usually expired) | Refresh cookies and re-run |
| `412` / `[COOLDOWN]` | Atlassian's 48-hour throttle between full-instance backups | By default (`JIRA_COOLDOWN_ACTION=download-existing`) the most recent existing backup is downloaded instead. With none to download (or `skip`), the Jenkins Jira stage exits 3 and the default `balanced` policy marks the build UNSTABLE (yellow) — not a failure; `jira-confluence-backup` exits 0. Wait 48h for a fresh backup. If the existing backup is there but its download breaks off, the run fails (exit 1): run it again |
| `Jira export failed: status=Failed` | Atlassian's export itself failed | Check the message, start a backup by hand on the CloudExport page, or try again after the cooldown |

**Getting the cookie blob (the reliable way):** log in, open
`https://<your-site>.atlassian.net/secure/admin/CloudExport.jspa`, press F12 →
**Network**, reload, click the `CloudExport.jspa` request (or any
`/rest/backup/1/export/...` one) → right-click → **Copy → Copy as cURL (bash)**
(the cmd format works too), and paste the whole thing, all lines at once, into
**Configure credentials**. It auto-extracts the cookies. Don't copy `/gateway/` or `/post-office/` requests — they belong to a
different service.

> Note: not all instances use `JSESSIONID` / `AWSALB` / `AWSALBCORS`. Only
> `tenant.session.token` and `atlassian.xsrf.token` are required; the rest are
> forwarded if present.

## Confluence

| Symptom | Cause | Fix |
|---|---|---|
| `Auth rejected (HTTP 401/403)` | Wrong email or API token | Use a **classic** API token from id.atlassian.com → Security → API tokens, with the matching account email |
| `Confluence answers as to an anonymous visitor` / `a web page instead of the user` (Test connections) | The email or token was not accepted, although the answer is HTTP 200 | As above: a valid token with the matching account email |
| `406` on runbackup | Cosmetic — the backup actually starts | Ignore |
| `Confluence did not start a new backup: Backup frequency is limited` | Atlassian's limit on how often Confluence can be backed up | Nothing to do: the most recent existing backup is downloaded. The message says when the next one is possible |

## Storage

| Symptom | Cause | Fix |
|---|---|---|
| `the gcs/s3/azure SDK isn't installed` | Provider SDK missing | `pip install "jira-confluence-full-instance-backup[<provider>]"` (e.g. `[s3]`); from a clone, `pip install -r requirements-<provider>.txt` |
| `AZURE_STORAGE_CONNECTION_STRING is not set` | Azure is a target, but its credential is missing | Set it in `.env` / Configure, or as the Jenkins credential |
| `write failed: 403` | The credential lacks write permission | GCS: grant the SA `roles/storage.objectCreator` on the bucket |
| `write failed: 404` | Bucket/container doesn't exist or wrong name | Create it first; enter just the **name** (no `gs://`, no URL) |
| `Your default credentials were not found` (gcs) | `GOOGLE_APPLICATION_CREDENTIALS` unset or wrong path | Point it at a valid service-account JSON key |

The bucket/container must exist beforehand — this tool uploads into it, it does
not create it. Objects are written to `<dest>/YYYY/MM/` by default (configurable
via `STORAGE_LAYOUT`).

## Notifications (email / Slack / webhook)

| Symptom | Cause | Fix |
|---|---|---|
| Email: `WinError 10060` / `Connection timed out` / `getaddrinfo failed` | `SMTP_HOST` is wrong, or the SMTP port is blocked outbound | Use your provider's **real** SMTP host — `smtp.gmail.com` (not `smtp.google.com`), `smtp.office365.com`, `email-smtp.<region>.amazonaws.com`. Confirm the host:port is reachable from the machine/agent (firewall / egress). |
| Email: `SMTPAuthenticationError` / `Username and Password not accepted` | Using the normal account password where an app-specific one is required | Gmail and MFA-enabled Microsoft 365 need an **App Password**, not your login password — generate one and put it in `SMTP_PASSWORD`. |
| Email: `the certificate of ... is not trusted` | The mail server's certificate is self-signed, or issued by a CA this machine does not know. Versions up to 1.3.3 did not check it | Use the host name the certificate was issued for, or add the CA to the system store. For an internal relay you trust: `SMTP_TLS_VERIFY=false` |
| Email: `SSLError` / `wrong version number`, or it hangs on send | Port ↔ encryption mismatch | **465 = implicit SSL** (auto-selected when `SMTP_PORT=465`); **587 = STARTTLS** (`SMTP_STARTTLS=true`). Match the port to the mode. |
| Chat / Slack / Teams / Discord: nothing arrives, build stays green | A notification failure is logged but never fails the build (by design) | Look for `notify failed (non-fatal)` in the log; verify `NOTIFY_WEBHOOK_URL` and that the channel is in `NOTIFY_CHANNELS`. |
| Webhook configured but no message | The channel isn't listed in `NOTIFY_CHANNELS` | The URL fires only for channels you list — add e.g. `google-chat` or `webhook` to `NOTIFY_CHANNELS`. |

**Common SMTP settings**

| Provider | Host | Port | Notes |
|---|---|---|---|
| Gmail / Google Workspace | `smtp.gmail.com` | 465 (SSL) or 587 (STARTTLS) | **App Password** required (Account → Security → App passwords) |
| Microsoft 365 / Outlook | `smtp.office365.com` | 587 (STARTTLS) | App Password if MFA is enabled |
| Amazon SES | `email-smtp.<region>.amazonaws.com` | 587 (STARTTLS) | Use SES **SMTP** credentials, not your AWS keys |

In Jenkins these come from the `smtp-host/from/to/user/password` credentials and the
global env vars `SMTP_PORT`, `SMTP_STARTTLS` and `SMTP_TLS_VERIFY` (all set by the
export); locally they're the `SMTP_*` vars in `.env`. A send failure never fails the
build — the pipeline only logs it. Webhooks that are busy (429 / 5xx) or unreachable
get up to three tries.

## Archive / environment

| Symptom | Cause | Fix |
|---|---|---|
| `ModuleNotFoundError: py7zr` | Core deps not installed (archiving is pure-Python — no 7-Zip binary needed) | `pip install jira-confluence-full-instance-backup` (clone: `pip install -r requirements.txt`) |
| `ModuleNotFoundError: requests` | Dependencies not installed | `pip install jira-confluence-full-instance-backup` (clone: `pip install -r requirements.txt`) |
| `N file(s) in out are not valid exports and were not archived` | A `.zip` in `./out` is cut off or is no ZIP at all, e.g. left by a failed download of version 1.3.3 or older. The other exports are archived | Delete the file (or download it again), then `jira-confluence-backup --archive --upload` |
| `... is there already and can be the backup of the other product` | `PRODUCT_NAME_TEMPLATE` has no `{product}`, so Jira and Confluence get the same file name. Versions up to 1.3.3 failed with a corrupt file | Add `{product}` to the template, e.g. `{product}-{site}-{date}` |
| `Not uploaded: ... is unfinished (failed run)` | A run was killed while it packed this `.7z`. The finished archives are uploaded | `jira-confluence-backup --archive --upload` packs and ships the exports in `./out`, then `jira-confluence-backup --cleanup` removes the file. Keep this order, because `--cleanup` also empties `./out` |
| `unfinished archive: ...` (`--validate`, exit 1) | A run was stopped while it packed this archive, or a run is still packing it | Let a running backup end. After a stopped one run `jira-confluence-backup --archive --upload` to pack and ship the exports in `./out`, then `jira-confluence-backup --cleanup` to remove the file. Keep this order, because `--cleanup` also empties `./out` |
| `... cannot be combined - run them one after the other` (exit 2) | Only one of these actions would run; older versions silently dropped the others | Chain them: `jira-confluence-backup --all && jira-confluence-backup --cleanup --keep-days 28` |
| `... cannot be used in the menu - add an action flag` (exit 2) | A modifier such as `--dry-run` was given without an action. Older versions opened the menu, which ignored it | Add the action, e.g. `jira-confluence-backup --all --dry-run` |
| No colors in the menu | `rich` not installed (plain ASCII fallback) | Optional: `pip install "jira-confluence-full-instance-backup[ui]"` (clone: `pip install -r requirements-ui.txt`) |

## Jenkins

| Symptom | Cause | Fix |
|---|---|---|
| `Cannot run program "sh"` on Windows | Old Linux-only Jenkinsfile | Use v0.2.0+ (cross-platform Jenkinsfile) |
| `Could not find credentials entry '...'` | Credential missing or wrong ID | Run **Export Jenkins setup** (option 15) → Script Console, or add the credential with the exact ID |
| Job uses placeholder site/bucket | Non-secret config not set | Re-run the export (it sets Jenkins global env vars), or set them in *Manage Jenkins → System* |

Full setup: [JENKINS_SETUP.md](JENKINS_SETUP.md).

## FAQ

- **Where do backups land?** `<provider>:<dest>/YYYY/MM/` (configurable via `STORAGE_LAYOUT`) — per-product `.7z` files (`jira-<date>.7z`, `confluence-<date>.7z`) each with a `<stem>.manifest.json`.
- **How do I verify a backup?** `jira-confluence-backup --validate` re-checksums the archive against its manifest.
- **What are `.zip.part` and `.zip.invalid` files in `./out`?** An interrupted download (continued by the next run if it is the same export) and a download that turned out not to be a valid export. Neither is ever archived or uploaded; `--cleanup` removes both.
- **How do I preview without running a real backup?** `jira-confluence-backup --all --dry-run` (no API calls, no cooldown used).
- **Can I back up to more than one cloud?** Yes — set comma lists, e.g. `STORAGE_PROVIDER=gcs,s3` + `STORAGE_DEST=bucketA,bucketB`.
- **How often can Jira be backed up?** Atlassian enforces a 48-hour cooldown per instance.
- **Exit codes:** the backup modules the Jenkinsfile runs return `0` success, `1` generic failure, `2` human action needed (refresh cookies / fix credentials), and (Jira only) `3` cooldown / nothing downloaded. The `jira-confluence-backup` console script returns `0` success (a cooldown skip included), `1` failure — expired cookies included — or `2` for a usage error.
