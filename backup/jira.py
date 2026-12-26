"""
Jira full-instance backup via cookie-authenticated UI session.

Auth model: replays browser session cookies + UI headers (X-Requested-With, Referer, Origin).
API token + Basic auth does NOT work — Atlassian gates this endpoint to UI sessions only.

Cookies expire roughly every 30 days (tenant.session.token JWT). When that happens,
this script returns exit code 2 — Jenkins flags the build, you refresh cookies in
Jenkins Credentials, next run succeeds.

48-hour cooldown is handled gracefully: the most recent existing export is
downloaded instead, or (nothing to download) exit 3 with a marker file.

Author: David Malko. Version: see backup.__version__ (history: CHANGELOG.md).
"""
import argparse
import base64
import binascii
import json
import os
import re
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import NoReturn
from urllib.parse import urlsplit

import requests

from . import config, manifest, naming, transfer, ui


# Cookies the backup endpoint actually needs. Only the auth + XSRF cookies are
# universally required. JSESSIONID / AWSALB / AWSALBCORS are servlet / load-balancer
# cookies that SOME instances set and others don't — they are forwarded if present
# but not required (an instance that truly needs them will 403 at request time,
# which is handled). Everything else in the blob (ajs_*, intercom-*, theme prefs,
# consent tokens) is noise but harmless — all cookies are sent through as-is.
REQUIRED_COOKIES = [
    "tenant.session.token",   # JWT auth — the critical one, ~30 day lifetime
    "atlassian.xsrf.token",   # XSRF protection
]
# Forwarded automatically when present; not all instances use them.
OPTIONAL_COOKIES = ["JSESSIONID", "AWSALB", "AWSALBCORS"]

COOLDOWN_ACTIONS = ("download-existing", "skip")
COOLDOWN_MARKER = "jira_cooldown.txt"
MAX_USELESS_POLLS = 6         # non-JSON or "Success" without a file, in a row (~3 min)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)


def cookies_from_blob(blob: str) -> dict:
    """Parse 'name=value; name2=value2; ...' into a dict (no validation)."""
    cookies = {}
    for part in blob.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, _, value = part.partition("=")
        cookies[name.strip()] = value.strip()
    return cookies


def missing_cookies(cookies: dict) -> list[str]:
    return [c for c in REQUIRED_COOKIES if c not in cookies]


# Pull the cookie string out of a pasted "Copy as cURL" command or a raw
# "Cookie:" request header, so the user can paste the whole thing. A cURL option
# is quoted as '...' or $'...' (bash) or "..." (cmd, once its carets are gone).
_CURL_OPTION_RE = re.compile(
    r"""(?:^|\s)(?P<opt>-b|--cookie|-H|--header)\s+(?:
        \$'(?P<ansi>(?:[^'\\]|\\.)*)' | '(?P<single>[^']*)' | "(?P<double>(?:[^"\\]|\\.|"")*)"
    )""", re.DOTALL | re.VERBOSE)
_CMD_CURL_RE = re.compile(r'curl(?:\.exe)?\s+(?:-\S+\s+)*\^"')
_HEADER_COOKIE_RE = re.compile(r"^\s*cookie:[ \t]*(?P<v>[^\r\n]+)", re.IGNORECASE | re.MULTILINE)
_ANSI_C_RE = re.compile(r"\\(u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)", re.DOTALL)

# Export file UUID, used to build the download servlet URL (?fileId=<uuid>).
_UUID_RE = re.compile(
    r"[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}")


def _option_value(m: re.Match[str]) -> str:
    """The text a cURL option carries, without the quoting of its shell."""
    if m["ansi"] is not None:
        return _ANSI_C_RE.sub(
            lambda e: chr(int(e[1][1:], 16)) if len(e[1]) > 1
            else {"n": "\n", "r": "\r", "t": "\t"}.get(e[1], e[1]), m["ansi"])
    if m["double"] is not None:
        return re.sub(r'\\(["\\])|"(")', lambda e: e[1] or e[2], m["double"])
    return m["single"]


def extract_cookie_blob(text: str) -> str:
    """Accept a full cURL command (bash or cmd, any number of lines), a 'Cookie:'
    header, or an already-clean blob, and return the bare 'name=value; ...' cookie
    string."""
    t = (text or "").strip()
    curl = re.sub(r"[\\^][ \t]*\r?\n\s*", " ", t)        # one option per line -> one line
    if _CMD_CURL_RE.match(curl):
        curl = re.sub(r"\^(.)", r"\1", curl)              # cmd.exe escapes with a caret
    for m in _CURL_OPTION_RE.finditer(curl):
        value = _option_value(m)
        if m["opt"] in ("-b", "--cookie"):
            return value.strip()
        header = _HEADER_COOKIE_RE.match(value)
        if header:
            return header["v"].strip().rstrip(";").strip()
    m = _HEADER_COOKIE_RE.search(t)
    if m:
        return m["v"].strip().rstrip(";").strip()
    return "".join(line.strip() for line in t.splitlines())


def parse_cookie_blob(blob: str) -> dict:
    """Parse and validate the cookie blob; exit 2 if required cookies are absent."""
    cookies = cookies_from_blob(blob)
    missing = missing_cookies(cookies)
    if missing:
        print(f"[ERROR] Required cookies missing from JIRA_COOKIES: {missing}",
              file=sys.stderr)
        print("[HINT] Refresh cookies - see README cookie-refresh procedure",
              file=sys.stderr)
        sys.exit(2)
    return cookies


def session_token_days_left(cookies: dict) -> float | None:
    """Decode the tenant.session.token JWT 'exp' (no signature check) → days left."""
    token = cookies.get("tenant.session.token", "")
    parts = token.split(".")
    if len(parts) < 2:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload))
    except (binascii.Error, ValueError):
        return None
    exp = data.get("exp") if isinstance(data, dict) else None
    if not isinstance(exp, (int, float)):
        return None
    return (exp - time.time()) / 86400


def ui_headers(site: str, *, for_get: bool = False) -> dict:
    """
    Headers that make the request look browser-originated to Atlassian's UI-only
    gate. POST (runbackup) sends Origin + Content-Type; GET requests (a browser
    XHR) send neither — sending them on a GET can trip the gate.
    """
    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "en-US,en;q=0.9",
        "Content-Type": "application/json",
        "Origin": site,
        "Referer": f"{site}/secure/admin/CloudExport.jspa",
        "X-Requested-With": "XMLHttpRequest",
        "X-Atlassian-Token": "no-check",
        "User-Agent": USER_AGENT,
        "sec-ch-ua": '"Chromium";v="148", "Google Chrome";v="148", "Not/A)Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
    }
    if for_get:
        headers.pop("Content-Type", None)
        headers.pop("Origin", None)
    return headers


class NoExportFile(RuntimeError):
    """Jira calls the export finished but offers no file (any more)."""


def _session_rejected(resp: requests.Response, site: str) -> bool:
    """True when Jira answered the way it answers a visitor who is not logged in.

    That is not always a 401/403: a redirect to the login page ends in HTTP 200 on
    another host, or in HTML where the REST API sends JSON or a number.
    """
    if resp.status_code in (401, 403):
        return True
    return resp.ok and (urlsplit(resp.url).hostname != urlsplit(site).hostname
                        or resp.text.lstrip().startswith("<"))


def _exit_session_rejected() -> NoReturn:
    print("[ERROR] Cookie auth rejected - cookies likely expired.", file=sys.stderr)
    print("[HINT] Refresh JIRA_COOKIES (--refresh-cookies, or in Jenkins Credentials).",
          file=sys.stderr)
    sys.exit(2)


def trigger_backup(site: str, cookies: dict) -> dict | None:
    """
    POST /rest/backup/1/export/runbackup
    Returns parsed response dict ({} when it is no JSON object), or None if cooldown
    active (412). Raises on other errors.
    """
    url = f"{site}/rest/backup/1/export/runbackup"
    # Body shape that matches the browser UI exactly (strings, no "what" field).
    # Confirmed empirically via captured cURL — booleans + "what":"all" returns
    # "Invalid request payload" on current Atlassian schema.
    body = {"cbAttachments": "true", "exportToCloud": "true"}

    # Only a 429 is repeated: after any other error the export may already be running.
    resp = transfer.request_with_retry(
        "post", url, attempts=4, wait=30, statuses=(429,), on_connection_error=False,
        headers=ui_headers(site), cookies=transfer.site_cookies(site, cookies),
        json=body, timeout=60)

    if resp.status_code == 412:
        print(f"[COOLDOWN] {ui.redact(resp.text)}")
        return None

    if resp.status_code == 403 and "only accessible from the UI" not in resp.text:
        print(f"[ERROR] 403 from runbackup: {ui.redact(resp.text)}", file=sys.stderr)
        sys.exit(1)
    if _session_rejected(resp, site):
        _exit_session_rejected()

    resp.raise_for_status()

    # Print raw response on first runs to verify shape — task ID extraction
    # depends on it. Field name varies by endpoint version.
    print(f"[DEBUG] runbackup response: {ui.redact(resp.text)}")
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _ask_last_task(site: str, cookies: dict, attempts: int) -> requests.Response:
    return transfer.request_with_retry(
        "get", f"{site}/rest/backup/1/export/lastTaskId", attempts=attempts, wait=15,
        headers=ui_headers(site, for_get=True), cookies=transfer.site_cookies(site, cookies),
        timeout=30)


def get_last_task_id(site: str, cookies: dict) -> str | None:
    """Id of the most recent export task, or None when there has not been one (HTTP 204)."""
    resp = _ask_last_task(site, cookies, attempts=4)
    if _session_rejected(resp, site):
        _exit_session_rejected()
    if resp.status_code >= 400:
        raise RuntimeError(f"Jira lastTaskId answered HTTP {resp.status_code}")
    return resp.text.strip().strip('"') or None


def _task_before(site: str, cookies: dict) -> str | None:
    """Last task id before we trigger: "" = there is none, None = Jira does not say.

    It tells our export from an older one when runbackup returns no task id. Best
    effort: nothing that goes wrong here may stop the backup.
    """
    try:
        resp = _ask_last_task(site, cookies, attempts=2)
    except requests.RequestException:
        return None
    if resp.status_code not in (200, 204) or _session_rejected(resp, site):
        return None
    return resp.text.strip().strip('"')


def _new_task_id(site: str, cookies: dict, before: str | None) -> str | None:
    """Wait up to a minute for a task other than `before`; None when none shows up."""
    for attempt in range(6):
        if attempt:
            time.sleep(10)
        task_id = get_last_task_id(site, cookies)
        if task_id and task_id != before:
            return task_id
    return None


def poll_progress(site: str, cookies: dict, task_id: str,
                  timeout_sec: int = 21600, interval_sec: int = 30) -> dict:
    """
    GET /rest/backup/1/export/getProgress?taskId={taskId}
    Returns final response dict when backup is complete. Raises RuntimeError when
    the export failed (NoExportFile: finished without a file) or the server stays
    unreadable, TimeoutError after timeout_sec.
    """
    url = f"{site}/rest/backup/1/export/getProgress"
    headers = ui_headers(site, for_get=True)
    jar = transfer.site_cookies(site, cookies)

    deadline = time.time() + timeout_sec
    poll_count = useless = 0

    while time.time() < deadline:
        poll_count += 1
        resp = transfer.request_with_retry(
            "get", url, attempts=transfer.POLL_ATTEMPTS, wait=interval_sec, deadline=deadline,
            headers=headers,
            cookies=jar,
            params={"taskId": task_id, "_": str(int(time.time() * 1000))},
            timeout=60,
        )
        if _session_rejected(resp, site):
            _exit_session_rejected()
        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            useless += 1
            snippet = ui.redact(" ".join(resp.text.split())[:200]) or "(empty body)"
            ui.warn(f"[poll {poll_count}] getProgress returned non-JSON "
                    f"(HTTP {resp.status_code}, {useless}/{MAX_USELESS_POLLS}): {snippet}")
            if useless >= MAX_USELESS_POLLS:
                raise RuntimeError(f"Jira getProgress kept returning non-JSON "
                                   f"(HTTP {resp.status_code}): {snippet}")
            time.sleep(interval_sec)
            continue

        progress = data.get("progress", 0)
        status = str(data.get("status", data.get("currentStatus", "")))
        ui.info(f"[poll {poll_count}] progress={progress}% status={status}")

        # Backup complete when 'result' field appears (download fileId)
        if data.get("result"):
            return data

        # A failed export stays that way; polling on would only run into the timeout.
        if re.search("fail|error|cancel", status, re.IGNORECASE):
            raise RuntimeError(f"Jira export failed: status={status}, progress={progress}%, "
                               f"message={ui.redact(data.get('message') or '(none)')}")
        useless = useless + 1 if status.lower() == "success" else 0
        if useless >= MAX_USELESS_POLLS:
            raise NoExportFile("Jira reports the export as finished but offers no file")

        time.sleep(interval_sec)

    raise TimeoutError(f"Backup did not complete within {timeout_sec}s")


def download_backup(site: str, cookies: dict, file_id: str, out_path: Path,
                    show_progress: bool = False,
                    check: Callable[[Path], None] | None = None) -> int:
    """
    Download the Jira export through the UI download servlet — the exact link the
    browser uses:  {site}/plugins/servlet/export/download/?fileId=<uuid>

    `file_id` is the export's file UUID (the completion `result` is "<uuid>/binary";
    only the bare UUID goes in the query). The servlet authenticates via the
    session cookies and 302-redirects to a FRESHLY-signed api.media.atlassian.com
    URL, which requests follows automatically. We intentionally do NOT reuse any
    api.media URL taken straight from the completion response — that one carries a
    malformed path/token and rejects with HTTP 400. `check` can reject the file
    before it gets its name. Returns bytes written.
    """
    file_id = str(file_id).split("/", 1)[0]   # tolerate "<uuid>/binary"
    url = f"{site}/plugins/servlet/export/download/"
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/zip, application/octet-stream, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": f"{site}/secure/admin/CloudExport.jspa",
    }

    # Resilient streaming with resume + retry — the servlet re-issues a fresh
    # presigned media URL on every hit, so a Range resume is never tied to a
    # stale signed link. Disk pre-check happens inside, once the size is known.
    return transfer.resilient_download(
        url, out_path, headers=headers, params={"fileId": file_id},
        cookies=cookies, show_progress=show_progress, check=check,
    )


def test_connection(site: str, cookie_blob: str) -> tuple[bool, str]:
    """Non-exiting check: cookies present + session live + JWT expiry hint."""
    site = site.rstrip("/")
    cookies = cookies_from_blob(cookie_blob)
    missing = missing_cookies(cookies)
    if missing:
        return False, f"Missing required cookies: {missing}"

    days = session_token_days_left(cookies)
    note = f"; session token ~{days:.0f}d left" if days is not None else ""
    if days is not None and days < 0:
        return False, f"Session token expired{note} - refresh cookies"

    try:
        resp = _ask_last_task(site, cookies, attempts=1)
    except requests.RequestException as exc:
        return False, f"Request failed: {ui.redact(exc)}"

    # 200 = a prior task id is returned; 204 = authenticated but no backup run
    # yet (no last task). Both mean the cookies are valid.
    if resp.status_code in (200, 204) and not _session_rejected(resp, site):
        extra = " - no previous backup task yet" if resp.status_code == 204 else ""
        return True, f"Jira cookies valid (HTTP {resp.status_code}{extra}){note}"

    body = ui.redact(" ".join((resp.text or "").split())[:200])
    if resp.ok:
        return False, (f"HTTP {resp.status_code}, but a web page instead of a task id - "
                       f"likely a login page: refresh cookies{note}")
    if "only accessible from the UI" in (resp.text or ""):
        return False, (f"HTTP {resp.status_code}: Atlassian's UI-only gate rejected the "
                       f"request (not a cookie problem){note} - body: {body}")
    if resp.status_code in (401, 403):
        return False, (f"HTTP {resp.status_code} - likely expired/invalid cookies{note}; "
                       f"body: {body}")
    return False, f"Unexpected HTTP {resp.status_code}{note} - body: {body}"


def _download_from_task(site: str, cookies: dict, final: dict, out_dir: Path,
                        name_template: str, label: str) -> Path:
    """
    Pull the export's file UUID from the completed task response and download it
    via the servlet. The UUID comes from `result` ("<uuid>/binary") or `fileName`
    — NOT from any `downloadUrl`/`mediaUrl`, whose api.media URL embeds the tenant
    `client` UUID (wrong id) and a malformed path.
    """
    file_id = None
    for field in ("result", "fileName"):
        match = _UUID_RE.search(str(final.get(field) or ""))
        if match:
            file_id = match.group(0)
            break
    if not file_id:
        raise RuntimeError(f"No export file UUID in completion response: {ui.redact(final)}")
    out_path = out_dir / naming.render_name(name_template, "jira", ext=".zip", site=site)
    size = download_backup(site, cookies, file_id, out_path, show_progress=True,
                           check=lambda path: manifest.check_export(path, "jira"))
    (out_dir / COOLDOWN_MARKER).unlink(missing_ok=True)      # of an earlier run
    ui.ok(f"Jira backup{label}: {out_path} ({size / (1024 * 1024):.1f} MB)")
    return out_path


def fetch_existing_backup(site: str, cookies: dict, out_dir: Path,
                          name_template: str = naming.DEFAULT_PRODUCT_TEMPLATE,
                          poll_timeout: int = 21600) -> Path | None:
    """
    Download the most recent COMPLETED Jira backup WITHOUT triggering a new one.

    Used on cooldown (a fresh backup is blocked for 48h, but the previous one is
    usually still downloadable) and for reruns that just need to ship an existing
    backup. Returns the .zip path, or None when there is nothing to download: no
    earlier task, or its export has expired. Every other problem is raised, so a
    broken download does not pass for "nothing to back up".
    """
    task_id = get_last_task_id(site, cookies)
    if not task_id:
        ui.warn("No previous Jira backup task found - nothing to download")
        return None
    ui.info(f"Fetching most recent existing Jira backup (task {task_id})")
    try:
        final = poll_progress(site, cookies, str(task_id), timeout_sec=poll_timeout)
        print(f"[DEBUG] existing-backup completion response: {ui.redact(final)}")
        return _download_from_task(site, cookies, final, out_dir, name_template, " (existing)")
    except NoExportFile as exc:
        ui.warn(f"Existing Jira backup is not available any more: {exc}")
        return None
    except transfer.DownloadError as exc:
        if exc.status not in (404, 410):
            raise
        ui.warn(f"Existing Jira backup is not available any more (expired): {exc}")
        return None


def run_backup(site: str, cookies: dict, out_dir: Path,
               name_template: str = naming.DEFAULT_PRODUCT_TEMPLATE,
               poll_timeout: int = 21600,
               download_existing: bool = False,
               cooldown_action: str = "download-existing") -> Path | None:
    """
    Full trigger→poll→download flow. Returns the .zip path, or None when there is
    nothing to download (cooldown that was skipped, or no existing backup found).

    On the 48h cooldown a NEW backup is blocked. `cooldown_action` decides what
    happens then:
      - "download-existing" (default): download the most recent EXISTING backup so
        the (re)run still ships a Jira archive.
      - "skip": write a marker and return None (the pipeline policy decides whether
        that is a soft skip or a failure).
    `download_existing=True` skips the trigger entirely and only fetches the
    latest existing backup (handy for reruns).
    """
    site = site.rstrip("/")
    # A bad template must show before the trigger: it costs a 48h cooldown.
    naming.check_export_name(name_template, "jira", out_dir, site=site)
    cooldown_action = (cooldown_action or "").strip().lower() or COOLDOWN_ACTIONS[0]
    if cooldown_action not in COOLDOWN_ACTIONS:
        ui.warn(f"Unknown JIRA_COOLDOWN_ACTION '{cooldown_action}' - using {COOLDOWN_ACTIONS[0]}")
        cooldown_action = COOLDOWN_ACTIONS[0]
    out_dir.mkdir(parents=True, exist_ok=True)

    if download_existing:
        ui.info(f"Fetching existing Jira backup on {site} (no new trigger)")
        return fetch_existing_backup(site, cookies, out_dir,
                                     name_template=name_template,
                                     poll_timeout=poll_timeout)

    before = _task_before(site, cookies)
    ui.info(f"Triggering Jira backup on {site}")
    try:
        trigger_result = trigger_backup(site, cookies)
    except requests.RequestException as exc:
        # runbackup can answer 500, or not at all, for an export that runs all the
        # same (JRACLOUD-94107). A new task id proves it.
        refused = exc.response is not None and exc.response.status_code < 500
        started = None if refused or before is None else _new_task_id(site, cookies, before)
        if not started:
            raise
        ui.warn(f"runbackup failed ({ui.redact(exc)}), but Jira started export {started} - "
                f"continuing with it")
        trigger_result = {"taskId": started}

    if trigger_result is None:
        if cooldown_action == "download-existing":
            ui.warn("Jira backup on 48h cooldown - downloading the most recent existing backup")
            existing = fetch_existing_backup(site, cookies, out_dir,
                                             name_template=name_template,
                                             poll_timeout=poll_timeout)
            if existing is not None:
                return existing
            ui.warn("No existing backup available to download")
        marker = out_dir / COOLDOWN_MARKER
        marker.write_text(
            f"Cooldown active at {datetime.now(timezone.utc).isoformat()}; "
            f"action={cooldown_action}\n")
        ui.warn("Jira skipped - 48h cooldown active")
        return None

    # Extract task ID — field name varies across endpoint versions.
    task_id = (trigger_result.get("taskId") or
               trigger_result.get("id") or
               trigger_result.get("result"))
    if not task_id:
        ui.info("No task ID in runbackup response, querying lastTaskId")
        task_id = _new_task_id(site, cookies, before)
    if not task_id:
        raise RuntimeError(f"Cannot determine task ID: Jira shows no new export. "
                           f"Raw response: {ui.redact(trigger_result)}")

    ui.info(f"Polling progress (task {task_id})")
    final = poll_progress(site, cookies, str(task_id), timeout_sec=poll_timeout)
    # The download field varies by instance/version — log the full response so the
    # exact field can be confirmed if the download path needs adjusting.
    print(f"[DEBUG] completion response: {ui.redact(final)}")

    return _download_from_task(site, cookies, final, out_dir, name_template, "")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--site", required=True,
                        help="Jira site root, e.g. https://<YOUR_SITE>.atlassian.net")
    parser.add_argument("--out", required=True, type=Path,
                        help="Output directory for downloaded backup")
    parser.add_argument("--poll-timeout", type=int,
                        default=config.env_int("POLL_TIMEOUT", 21600),
                        help="Max seconds to wait for backup to complete "
                             "(default 21600 = 6h; env: POLL_TIMEOUT). Jira exports "
                             "can take minutes to several hours.")
    parser.add_argument("--name-template",
                        default=os.environ.get("PRODUCT_NAME_TEMPLATE",
                                               naming.DEFAULT_PRODUCT_TEMPLATE),
                        help="Filename template (tokens: {product}{site}{date}"
                             "{time}{datetime}{timestamp})")
    parser.add_argument("--download-existing", action="store_true",
                        default=os.environ.get("JIRA_DOWNLOAD_EXISTING", "").lower()
                        in ("1", "true", "yes"),
                        help="Skip triggering a new backup; download the most recent "
                             "existing Jira backup (useful on cooldown / reruns). "
                             "Env: JIRA_DOWNLOAD_EXISTING=true")
    parser.add_argument("--cooldown-action",
                        choices=["skip", "download-existing"],
                        default=os.environ.get("JIRA_COOLDOWN_ACTION", "download-existing"),
                        help="On the 48h cooldown: 'download-existing' (default - "
                             "ship the most recent existing backup) or 'skip'. "
                             "Env: JIRA_COOLDOWN_ACTION")
    args = parser.parse_args()

    cookie_blob = os.environ.get("JIRA_COOKIES")
    if not cookie_blob:
        sys.exit("JIRA_COOKIES env var not set - bind via Jenkins withCredentials")

    # Exit codes are a contract with the pipeline's failure policy:
    #   0 backup produced · 1 error/timeout · 2 credentials expired · 3 cooldown/no-backup
    cookies = parse_cookie_blob(cookie_blob)   # exits 2 if required cookies absent
    try:
        result = run_backup(args.site, cookies, args.out,
                            name_template=args.name_template,
                            poll_timeout=args.poll_timeout,
                            download_existing=args.download_existing,
                            cooldown_action=args.cooldown_action)
    except TimeoutError as exc:
        sys.exit(f"Timed out waiting for backup: {exc}")          # exit 1
    except (RuntimeError, ValueError, OSError) as exc:            # OSError: requests, disk
        sys.exit(ui.redact(exc))                                  # exit 1
    if result is None:
        print("[INFO] No Jira backup produced (cooldown / nothing to download)")
        sys.exit(3)


if __name__ == "__main__":
    main()
