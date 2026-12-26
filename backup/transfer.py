"""
Resilient large-file HTTP download with resume + retry.

Atlassian export downloads (Jira 20 GB+, Confluence 10 GB+) stream over a single
HTTPS GET. When the transfer runs long — most often when CPU is throttled, e.g.
inside a CPU-capped container — an intermediary can close the connection before
the body is complete (urllib3 IncompleteRead / requests ChunkedEncodingError). A
single-shot download has no recovery, so the whole file is lost and the build
fails partway.

resilient_download() recovers by resuming with an HTTP Range request from the
bytes already on disk and retrying with linear backoff. The caller passes a URL
that re-issues a FRESH transfer each time it is hit (the Jira download servlet
302-redirects to a brand-new presigned media URL on every request), so resumes
are never tied to a stale signed link. If the origin ignores Range (returns 200
instead of 206), that attempt restarts from zero — still bounded by the retry
budget. Returns total bytes written.

While it runs, the data lives in <name>.part; a small <name>.part.json says which
download it belongs to. The file gets its real name only when it has the announced
size and passed the caller's check, so nothing unfinished can be archived or
uploaded as a backup. After a failure the .part stays: the next run with the same
file name continues it, provided it is still the same export.

Tunables (environment or .env):
  BACKUP_DOWNLOAD_MAX_ATTEMPTS   total attempts before giving up   (default 8)
  BACKUP_DOWNLOAD_READ_TIMEOUT   seconds between bytes before a read timeout (120)
  BACKUP_DOWNLOAD_BACKOFF        base backoff seconds, scaled by attempt    (10)

Author: David Malko. Version: see backup.__version__ (history: CHANGELOG.md).
"""
import hashlib
import http.client
import json
import os
import time
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
import urllib3
from urllib3.util.retry import Retry

from . import config, diskspace, ui

DEFAULT_MAX_ATTEMPTS = 8
DEFAULT_READ_TIMEOUT = 120
DEFAULT_BACKOFF = 10
MAX_RETRY_AFTER = 300            # longest Retry-After we sit out, in seconds
# Unanswered progress requests in a row that end the wait (~10 min at 30 s). The
# export runs on by itself, so a server that is busy for a while must not cost it.
POLL_ATTEMPTS = 20
CHUNK = 8 * 1024 * 1024

PART_SUFFIX = ".part"            # download in progress, or interrupted
INVALID_SUFFIX = ".invalid"      # complete, but not an export

# Mid-stream failures we recover from by resuming. A truncated body surfaces as
# ChunkedEncodingError or ConnectionError (wrapping urllib3 ProtocolError /
# IncompleteRead); read timeouts surface as ReadTimeout/Timeout.
_TRANSIENT = (
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.ConnectionError,
    requests.exceptions.ReadTimeout,
    requests.exceptions.Timeout,
    urllib3.exceptions.ProtocolError,
    urllib3.exceptions.IncompleteRead,
    http.client.IncompleteRead,
)
_BUSY = frozenset({408, 425, 429, 500, 502, 503, 504})


class DownloadError(RuntimeError):
    """A download that failed for good; `status` is the HTTP status if that was the reason."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def is_leftover(path: Path) -> bool:
    """True for what a failed download leaves behind: never archive or upload those."""
    return path.name.endswith((PART_SUFFIX, f"{PART_SUFFIX}.json", INVALID_SUFFIX))


def site_cookies(url: str, cookies: Mapping[str, str] | None) -> requests.cookies.RequestsCookieJar:
    """`cookies` tied to the host of `url`.

    requests repeats plain per-request cookies to every host a redirect leads to,
    so the admin session would travel to the media host along with the download.
    """
    parts = urlsplit(url)
    host = parts.hostname or ""
    if "." not in host:
        host += ".local"                       # how http.cookiejar names dotless hosts
    jar = requests.cookies.RequestsCookieJar()
    for name, value in (cookies or {}).items():
        jar.set(name, value, domain=host, secure=parts.scheme == "https")
    return jar


def retry_delay(resp: requests.Response, default: float) -> float:
    """Seconds to wait before asking again: what Retry-After says (capped), at least `default`."""
    try:
        asked = Retry().parse_retry_after(resp.headers.get("Retry-After") or "0")
    except urllib3.exceptions.InvalidHeader:
        asked = 0
    return max(default, min(asked, MAX_RETRY_AFTER))


def request_with_retry(method: str, url: str, *, attempts: int, wait: float,
                       statuses: Collection[int] = _BUSY, on_connection_error: bool = True,
                       deadline: float | None = None, max_wait: float | None = None,
                       **kwargs: Any) -> requests.Response:
    """requests.get/post that sits out a busy or briefly unreachable server.

    Asks up to `attempts` times, `wait` seconds apart (longer if Retry-After says
    so), but not past `deadline` (time.time()) or `max_wait` seconds of waiting.
    Returns the last answer whatever its status; raises the last connection error.
    """
    waited = 0.0
    attempt = 0
    while True:
        attempt += 1
        resp = None
        delay = wait
        try:
            resp = getattr(requests, method)(url, **kwargs)
            if resp.status_code not in statuses:
                return resp
            problem = f"HTTP {resp.status_code}"
            delay = retry_delay(resp, wait)
        except _TRANSIENT as exc:
            if not on_connection_error:
                raise
            problem, error = type(exc).__name__, exc
        if max_wait is not None:
            delay = min(delay, max_wait - waited)
        if attempt >= attempts or (deadline is not None and time.time() + delay >= deadline):
            if resp is None:
                raise error
            return resp
        ui.warn(f"{problem} from {urlsplit(url).hostname} - "
                f"trying again in {delay:.0f}s ({attempt}/{attempts})")
        time.sleep(delay)
        waited += delay


def _full_size(resp: requests.Response) -> int | None:
    """Full file size from Content-Range (206, 416) or Content-Length (plain 200)."""
    cr = resp.headers.get("Content-Range")        # e.g. "bytes 100-199/23456"
    if cr and "/" in cr:
        tail = cr.rsplit("/", 1)[-1].strip()
        if tail.isdigit():
            return int(tail)
    # On a 206 the Content-Length is only the remaining range, not the whole file.
    if resp.status_code == 200:
        cl = resp.headers.get("Content-Length")
        if cl and cl.isdigit():
            return int(cl)
    return None


def _continues_at(resp: requests.Response, offset: int) -> bool:
    """True when a 206 really starts at `offset` (or does not say where it starts)."""
    first = (resp.headers.get("Content-Range") or "").removeprefix("bytes ").split("-", 1)[0]
    return not first.strip().isdigit() or int(first) == offset


def _new_session() -> requests.Session:
    session = requests.Session()
    # urllib3 retries cover connect/handshake only. read=0: a truncated *body*
    # (200/206 that ends early) is handled by our resume loop, not by urllib3 —
    # which would otherwise replay the whole GET from zero. status=0: a busy
    # answer (429/5xx) has to reach the loop too, for its longer backoff.
    adapter = requests.adapters.HTTPAdapter(max_retries=Retry(
        total=3, connect=3, read=0, status=0, backoff_factor=1.0,
        allowed_methods=frozenset(["GET"]),
        respect_retry_after_header=False, raise_on_status=False,
    ))
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _note_path(part: Path) -> Path:
    return part.with_name(f"{part.name}.json")


def _drop_part(part: Path) -> None:
    part.unlink(missing_ok=True)
    _note_path(part).unlink(missing_ok=True)


def _resume_point(part: Path, source: str) -> tuple[int, int | None]:
    """(bytes on disk, full size) of an interrupted download of this very export.

    A partial file of another export can carry the same name - a rerun on the same
    day. Continuing it would splice the two, so it is dropped: (0, None). Without a
    readable note it is continued; the size and the caller's check decide in the end.
    """
    if not part.exists():
        return 0, None
    try:
        note = json.loads(_note_path(part).read_text(encoding="utf-8"))
        noted_source, size = note["source"], note["size"]
    except (OSError, ValueError, KeyError, TypeError):
        return part.stat().st_size, None
    if noted_source == source:
        return part.stat().st_size, size
    ui.info(f"[download] {part.name} belongs to another export - starting from 0")
    _drop_part(part)
    return 0, None


def resilient_download(url: str, out_path: str | Path, *,
                       headers: Mapping[str, str] | None = None,
                       params: Mapping[str, str] | None = None,
                       cookies: Mapping[str, str] | None = None,
                       show_progress: bool = False, max_attempts: int | None = None,
                       read_timeout: int | None = None, backoff: float | None = None,
                       check: Callable[[Path], None] | None = None) -> int:
    """Download `url` to `out_path`, resuming on mid-stream connection drops.

    `check` gets the path of the finished download before it is given its name and
    raises RuntimeError to reject it; a rejected file is kept as <name>.invalid.
    `cookies` are sent to the host of `url` only, not to a redirect target.

    Returns bytes written. Raises DownloadError (a RuntimeError) on a non-retryable
    HTTP status or after exhausting `max_attempts`.
    """
    out_path = Path(out_path)
    part = out_path.with_name(out_path.name + PART_SUFFIX)
    if max_attempts is None:
        max_attempts = config.env_int("BACKUP_DOWNLOAD_MAX_ATTEMPTS", DEFAULT_MAX_ATTEMPTS)
    if read_timeout is None:
        read_timeout = config.env_int("BACKUP_DOWNLOAD_READ_TIMEOUT", DEFAULT_READ_TIMEOUT)
    if backoff is None:
        backoff = config.env_int("BACKUP_DOWNLOAD_BACKOFF", DEFAULT_BACKOFF, minimum=0)

    # The address names the export (file id); hashed, so the note holds no site name.
    address = requests.Request("GET", url, params=params).prepare().url or url
    source = hashlib.sha256(address.encode("utf-8")).hexdigest()
    have, total = _resume_point(part, source)

    # Unencoded, because sizes and ranges must be those of the file itself.
    base_headers = {"Accept-Encoding": "identity", **(headers or {})}
    jar = site_cookies(url, cookies)
    session = _new_session()
    precheck_done = False
    answered = False         # got data in this run, so a later 401/403 is a stale link
    bar_cm = bar_update = None
    last_exc: Exception | None = None

    def _ensure_bar(seed: int) -> None:
        nonlocal bar_cm, bar_update
        if show_progress and bar_cm is None:
            bar_cm = ui.progress_bar(total, f"Downloading {out_path.name}")
            bar_update = bar_cm.__enter__()
            if seed:
                bar_update(seed)

    try:
        attempt = 0
        while attempt < max_attempts:
            attempt += 1
            req_headers = dict(base_headers)
            if have:
                req_headers["Range"] = f"bytes={have}-"

            try:
                with session.get(url, params=params, headers=req_headers,
                                 cookies=jar, stream=True,
                                 timeout=(30, read_timeout)) as resp:
                    size = _full_size(resp)
                    resumed = resp.status_code == 206
                    nothing_left = resp.status_code == 416
                    if have and nothing_left and have == (size or total):
                        break                          # already have the whole file
                    changed = size is not None and total is not None and size != total
                    if have and (nothing_left or (resumed and (
                            changed or not _continues_at(resp, have)))):
                        # What the server has now is not what we started with.
                        ui.warn("[download] the partial file does not fit - restarting from 0")
                        _drop_part(part)
                        have, total = 0, None
                        attempt -= 1             # bounded: the next request has no Range
                        continue

                    if resp.status_code >= 400:
                        retryable = (
                            resp.status_code in (408, 425, 429)
                            or resp.status_code >= 500
                            # 401/403 on a RESUME is usually a stale presigned URL;
                            # the next attempt re-resolves it. A clean-start 401/403
                            # is a real auth failure and falls through to raise.
                            or (resp.status_code in (401, 403) and answered)
                        )
                        if retryable and attempt < max_attempts:
                            last_exc = DownloadError(f"HTTP {resp.status_code} (retryable)",
                                                     resp.status_code)
                            ui.warn(f"[download] {last_exc} - attempt {attempt}/{max_attempts}, "
                                    f"re-resolving URL")
                            time.sleep(retry_delay(resp, min(backoff * attempt, 60)))
                            continue
                        snippet = ""
                        try:
                            snippet = " ".join((resp.text or "").split())[:300]
                        except Exception:  # noqa: BLE001
                            pass
                        raise DownloadError(
                            f"Download failed: HTTP {resp.status_code} from "
                            f"{ui.redact(resp.url)}\n  body: {ui.redact(snippet)}",
                            resp.status_code)

                    answered = True
                    if have and not resumed:
                        # Origin ignored our Range — discard partial, restart clean.
                        ui.warn("[download] origin ignored Range - restarting from 0")
                        have = 0
                    if not have or total is None:
                        total = size
                    if not precheck_done:
                        on_disk = part.stat().st_size if part.exists() else 0
                        diskspace.precheck(part.parent, max((total or 0) - on_disk, 0))
                        precheck_done = True
                    if not have:
                        _note_path(part).write_text(
                            json.dumps({"source": source, "size": total}), encoding="utf-8")

                    _ensure_bar(have)
                    with open(part, "ab" if have else "wb") as f:
                        for chunk in resp.iter_content(chunk_size=CHUNK):
                            if chunk:
                                f.write(chunk)
                                if bar_update:
                                    bar_update(len(chunk))

                # Response drained without raising — done if we have the whole file.
                have = part.stat().st_size
                if total is None or have == total:
                    break
                last_exc = DownloadError(f"got {have} of {total} bytes")
                ui.warn(f"[download] {last_exc} - attempt {attempt}/{max_attempts}")
                if have > total:
                    _drop_part(part)
                    have = 0
                time.sleep(min(backoff, 30))

            except _TRANSIENT as exc:
                last_exc = exc
                have = part.stat().st_size if part.exists() else 0
                pct = f" ({have * 100 // total}%)" if total else ""
                ui.warn(f"[download] connection dropped at {have / 1048576:.0f} MB{pct} - "
                        f"attempt {attempt}/{max_attempts}: {type(exc).__name__}")
                if attempt < max_attempts:
                    time.sleep(min(backoff * attempt, 60))
        else:
            raise DownloadError(
                f"Download failed after {max_attempts} attempts: {ui.redact(last_exc)}",
                getattr(last_exc, "status", None))
    finally:
        if bar_cm is not None:
            bar_cm.__exit__(None, None, None)
        session.close()

    if check is not None:
        try:
            check(part)
        except RuntimeError:
            # Never resume from it; kept so that it can be looked at or salvaged.
            rejected = out_path.with_name(out_path.name + INVALID_SUFFIX)
            os.replace(part, rejected)
            _drop_part(part)
            ui.warn(f"[download] kept the rejected file as {rejected}")
            raise
    os.replace(part, out_path)
    _drop_part(part)
    return have
