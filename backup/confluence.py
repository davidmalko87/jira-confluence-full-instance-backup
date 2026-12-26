"""
Confluence full-site backup via OBM REST API.

Auth model: Basic auth with email + API token. This is the same flow the
PowerShell script has been running reliably; just ported to Python so it
lives in the same pipeline as the Jira stage.

The OBM API never got the UI-only lockdown that hit Jira's backup endpoint.

OBM response shape (getprogress):
{
  "fileName": "...",
  "size": <bytes>,
  "concurrentBackupInProgress": false,
  "alternativePercentage": "x%",
  "time": <ms>,
  "isOutdated": false,
  "currentStatus": "..."   # use this field, NOT "size", for completion check
}

A 406 on runbackup is cosmetic — the backup actually starts. Treat as success.
The exception is a 406 whose text says "Backup frequency is limited": no new backup
starts then, and getprogress describes the most recent existing one.
14-day Filestore retention applies once the file appears.

Author: David Malko. Version: see backup.__version__ (history: CHANGELOG.md).
"""
import argparse
import base64
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

import requests

from . import config, manifest, naming, transfer, ui


# A browser-like UA + explicit JSON Accept: some Atlassian Cloud endpoints return
# an HTML error/redirect page (which then fails to JSON-parse) for non-browser
# user agents or when the client doesn't ask for JSON. This mirrors what a real
# logged-in browser session sends.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)


def basic_auth_header(email: str, token: str) -> str:
    raw = f"{email}:{token}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _wiki_root(site: str) -> str:
    """The Confluence root ending in /wiki, however SITE_CONFLUENCE is written."""
    base = site.strip().rstrip("/")
    return base if base.endswith("/wiki") else f"{base}/wiki"


def _snippet(resp: requests.Response) -> str:
    """The start of a response body on one line, for messages."""
    return ui.redact(" ".join((resp.text or "").split())[:200]) or "(empty body)"


def trigger_backup(site: str, auth_header: str) -> dict:
    """
    POST /wiki/rest/obm/1.0/runbackup
    A 406 here is cosmetic — backup starts anyway — unless its text names the
    frequency limit; then the result is {"existing": True}.
    """
    url = f"{_wiki_root(site)}/rest/obm/1.0/runbackup"
    headers = {
        "Authorization": auth_header,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "X-Atlassian-Token": "no-check",
    }
    body = {"cbAttachments": True, "exportToCloud": True}

    # Only a 429 is repeated: after any other error the backup may already be running.
    resp = transfer.request_with_retry("post", url, attempts=4, wait=30, statuses=(429,),
                                       on_connection_error=False,
                                       headers=headers, json=body, timeout=60)
    print(f"[DEBUG] Confluence runbackup -> HTTP {resp.status_code}: {_snippet(resp)}")

    if resp.status_code in (406, 412) and "frequency" in resp.text.lower():
        ui.warn(f"Confluence did not start a new backup: {_snippet(resp)}")
        ui.warn("Downloading the most recent existing Confluence backup instead")
        return {"existing": True}
    if resp.status_code == 406:
        print("[INFO] runbackup returned 406 (cosmetic, backup started anyway)")
        return {}

    # Auth rejected — bad/expired email or API token. Exit 2 = "needs human"
    # (matches Jira's credentials exit code so the pipeline policy treats both
    # the same way).
    if resp.status_code in (401, 403):
        print(f"[ERROR] Confluence auth rejected (HTTP {resp.status_code}) - check "
              f"ATL_EMAIL / ATL_TOKEN: {_snippet(resp)}", file=sys.stderr)
        sys.exit(2)

    if resp.status_code >= 400:
        print(f"[ERROR] runbackup {resp.status_code}: {_snippet(resp)}", file=sys.stderr)
        resp.raise_for_status()

    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def poll_progress(site: str, auth_header: str,
                  timeout_sec: int = 21600, interval_sec: int = 30) -> dict:
    """
    GET /wiki/rest/obm/1.0/getprogress
    Completion when currentStatus contains 'completed' / file ready.
    """
    url = f"{_wiki_root(site)}/rest/obm/1.0/getprogress"
    headers = {
        "Authorization": auth_header,
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        "X-Atlassian-Token": "no-check",
    }

    deadline = time.time() + timeout_sec
    poll_count = 0
    nonjson_streak = 0
    max_nonjson = 6   # ~3 min of empties before giving up (interval_sec=30)

    while time.time() < deadline:
        poll_count += 1
        resp = transfer.request_with_retry(
            "get", url, attempts=transfer.POLL_ATTEMPTS, wait=interval_sec, deadline=deadline,
            headers=headers, timeout=60)
        if resp.status_code in (401, 403):
            print(f"[ERROR] Confluence getprogress auth rejected (HTTP "
                  f"{resp.status_code}) - check ATL_EMAIL / ATL_TOKEN", file=sys.stderr)
            sys.exit(2)
        resp.raise_for_status()

        # getprogress sometimes returns an empty/non-JSON body right after the
        # backup is requested. Tolerate a few, but surface the actual body so a
        # persistent failure is diagnosable instead of an opaque "Expecting value".
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            nonjson_streak += 1
            snippet = _snippet(resp)
            ui.warn(f"[poll {poll_count}] getprogress returned non-JSON "
                    f"(HTTP {resp.status_code}, {nonjson_streak}/{max_nonjson}): {snippet}")
            if nonjson_streak >= max_nonjson:
                raise RuntimeError(
                    f"Confluence getprogress kept returning non-JSON (HTTP "
                    f"{resp.status_code}): {snippet}. The OBM backup likely didn't "
                    f"start - verify ATL_EMAIL/ATL_TOKEN belong to an admin and that "
                    f"backups are permitted on this Confluence instance.")
            time.sleep(interval_sec)
            continue
        nonjson_streak = 0

        current_status = str(data.get("currentStatus") or "").lower()
        file_name = data.get("fileName") or ""
        size = data.get("size") or 0
        pct = data.get("alternativePercentage", "0%")

        ui.info(f"[poll {poll_count}] status='{current_status}' "
                f"file='{file_name}' size={size} pct={pct}")

        # OBM completion signals: status text + fileName populated
        if file_name and ("complete" in current_status or "success" in current_status):
            return data

        # Genuine backup-side failure — fail fast instead of polling for hours (or
        # taking the file of an earlier backup that is still listed).
        if "error" in current_status or "fail" in current_status:
            raise RuntimeError(
                f"Confluence backup reported a failure status: '{current_status}' "
                f"(full response: {ui.redact(data)})")

        # Fallback: fileName present + size > 0 + no error
        if file_name and isinstance(size, (int, float)) and size > 0:
            return data

        time.sleep(interval_sec)

    raise TimeoutError(f"Confluence backup did not complete within {timeout_sec}s")


def download_backup(site: str, auth_header: str, file_name: str,
                    out_path: Path, show_progress: bool = False,
                    check: Callable[[Path], None] | None = None) -> int:
    """
    GET /wiki/download/temp/filestore/{file_name}
    Streams to disk; `check` can reject the file before it gets its name.
    Returns bytes written.
    """
    url = f"{_wiki_root(site)}/download/temp/filestore/{file_name}"
    headers = {
        "Authorization": auth_header,
        "User-Agent": USER_AGENT,
    }

    # Resilient streaming with resume + retry on mid-stream drops; the disk
    # pre-check runs inside, once the response size is known.
    return transfer.resilient_download(
        url, out_path, headers=headers, show_progress=show_progress, check=check,
    )


def test_connection(site: str, email: str, token: str) -> tuple[bool, str]:
    """Non-exiting check: API token can authenticate against the site."""
    if not email or not token:
        return False, "ATL_EMAIL / ATL_TOKEN not set"
    url = f"{_wiki_root(site)}/rest/api/user/current"
    try:
        resp = requests.get(url, headers={"Authorization": basic_auth_header(email, token),
                                          "User-Agent": USER_AGENT}, timeout=30)
    except requests.RequestException as exc:
        return False, f"Request failed: {ui.redact(exc)}"
    if resp.status_code == 200:
        try:
            user = resp.json()
        except ValueError:
            user = None
        if not isinstance(user, dict):
            return False, "HTTP 200, but a web page instead of the user - check email/token"
        if user.get("type") == "anonymous":
            return False, "Confluence answers as to an anonymous visitor - check email/token"
        who = user.get("publicName") or user.get("displayName") or email
        return True, f"Confluence token valid (as {who})"
    if resp.status_code in (401, 403):
        return False, f"Auth rejected (HTTP {resp.status_code}) - check email/token"
    return False, f"Unexpected HTTP {resp.status_code}"


def run_backup(site: str, email: str, token: str, out_dir: Path,
               name_template: str = naming.DEFAULT_PRODUCT_TEMPLATE,
               poll_timeout: int = 21600) -> Path:
    """Full trigger→poll→download flow. Returns the downloaded .zip path."""
    auth_header = basic_auth_header(email, token)
    # A bad template must show before the trigger, not after hours of waiting.
    naming.check_export_name(name_template, "confluence", out_dir, site=site)
    out_dir.mkdir(parents=True, exist_ok=True)

    ui.info(f"Triggering Confluence backup on {site}")
    label = " (existing)" if trigger_backup(site, auth_header).get("existing") else ""

    ui.info("Polling progress")
    final = poll_progress(site, auth_header, timeout_sec=poll_timeout)

    file_name = final.get("fileName")
    if not file_name:
        raise RuntimeError(f"No fileName in completion response: {ui.redact(final)}")

    out_path = out_dir / naming.render_name(name_template, "confluence",
                                            ext=".zip", site=site)
    size = download_backup(site, auth_header, file_name, out_path, show_progress=True,
                           check=lambda path: manifest.check_export(path, "confluence"))
    ui.ok(f"Confluence backup{label}: {out_path} ({size / (1024 * 1024):.1f} MB)")
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--site", required=True,
                        help="Confluence root, e.g. https://<YOUR_SITE>.atlassian.net/wiki")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--poll-timeout", type=int,
                        default=config.env_int("POLL_TIMEOUT", 21600),
                        help="Max seconds to wait for backup to complete "
                             "(default 21600 = 6h; env: POLL_TIMEOUT)")
    parser.add_argument("--name-template",
                        default=os.environ.get("PRODUCT_NAME_TEMPLATE",
                                               naming.DEFAULT_PRODUCT_TEMPLATE),
                        help="Filename template (tokens: {product}{site}{date}"
                             "{time}{datetime}{timestamp})")
    args = parser.parse_args()

    email = os.environ.get("ATL_EMAIL")
    token = os.environ.get("ATL_TOKEN")
    if not email or not token:
        sys.exit("ATL_EMAIL / ATL_TOKEN env vars not set")

    # Exit codes match Jira's contract: 0 success · 1 error/timeout · 2 credentials.
    try:
        run_backup(args.site, email, token, args.out,
                   name_template=args.name_template, poll_timeout=args.poll_timeout)
    except TimeoutError as exc:
        sys.exit(f"Timed out waiting for backup: {exc}")          # exit 1
    except (RuntimeError, ValueError, OSError) as exc:            # OSError: requests, disk
        sys.exit(ui.redact(exc))                                  # exit 1


if __name__ == "__main__":
    main()
