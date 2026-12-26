"""
Tests for ``backup.transfer.resilient_download`` — the resumable, retrying
large-file downloader.

A real localhost HTTP server is used (no mocking, no network egress). It can:
  * honour HTTP Range requests (``206`` + ``Content-Range``), and
  * cut the connection mid-stream on the first hit,
so the tests prove the downloader resumes from the bytes already on disk and
ends with a byte-identical file. The second half covers what is left on disk
after a failure: only a complete, checked file may carry the final name.
Standard library only, plus pytest.
"""
import collections
import gzip
import hashlib
import http.server
import os
import socketserver
import threading

import pytest
import requests

from backup import config, transfer

CHUNK = 8 * 1024 * 1024  # must match transfer's iter_content chunk size


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_handler(payload: bytes, *, drop_after=None, ignore_range=False):
    """Fresh handler subclass per test so the hit/range counters don't leak."""

    class _H(http.server.BaseHTTPRequestHandler):
        hits = 0
        ranges = []

        def log_message(self, *args):   # silence the default stderr logging
            pass

        def do_GET(self):
            cls = type(self)
            cls.hits += 1
            first = cls.hits == 1

            start = 0
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes=") and not ignore_range:
                start = int(rng.split("=", 1)[1].split("-", 1)[0])
            cls.ranges.append(start)

            body = payload[start:]
            if start and not ignore_range:
                self.send_response(206)
                self.send_header(
                    "Content-Range",
                    f"bytes {start}-{len(payload) - 1}/{len(payload)}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()

            if first and drop_after is not None:
                self.wfile.write(body[:drop_after])
                self.wfile.flush()
                self.connection.close()      # simulate a mid-stream drop
                return
            self.wfile.write(body)

    return _H


def _serve(handler_cls):
    srv = socketserver.TCPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _download(srv, out_path, **kwargs):
    port = srv.server_address[1]
    return transfer.resilient_download(
        f"http://127.0.0.1:{port}/export.bin", out_path,
        show_progress=False, backoff=0, **kwargs)   # backoff=0 → no sleeps


def test_clean_download(tmp_path):
    payload = os.urandom(3_000_000)
    handler = _make_handler(payload)
    srv = _serve(handler)
    try:
        out = tmp_path / "export.bin"
        written = _download(srv, out)
    finally:
        srv.shutdown()
    assert written == len(payload)
    assert _sha(out.read_bytes()) == _sha(payload)
    assert handler.hits == 1


def test_retry_after_midstream_drop(tmp_path):
    # Drop before a full chunk is flushed → the first attempt writes ~nothing,
    # the retry restarts from zero and completes.
    payload = os.urandom(3_000_000)
    handler = _make_handler(payload, drop_after=1_000_000)
    srv = _serve(handler)
    try:
        out = tmp_path / "export.bin"
        written = _download(srv, out)
    finally:
        srv.shutdown()
    assert written == len(payload)
    assert _sha(out.read_bytes()) == _sha(payload)
    assert handler.hits >= 2


def test_append_resume_via_range(tmp_path):
    # Payload spans multiple chunks; drop after >1 chunk so a partial file is on
    # disk. The resume must send a Range header and the server replies 206.
    payload = os.urandom(CHUNK * 3)               # 24 MB
    handler = _make_handler(payload, drop_after=CHUNK + 1_000_000)
    srv = _serve(handler)
    try:
        out = tmp_path / "export.bin"
        written = _download(srv, out)
    finally:
        srv.shutdown()
    assert written == len(payload)
    assert _sha(out.read_bytes()) == _sha(payload)
    assert any(r > 0 for r in handler.ranges)     # a Range/resume request was issued


def test_origin_ignoring_range_restarts(tmp_path):
    # Server drops mid-stream, then ignores Range on the retry (answers 200 with
    # the full body). The downloader must discard the partial and restart clean.
    payload = os.urandom(CHUNK * 2)               # 16 MB
    handler = _make_handler(payload, drop_after=CHUNK + 500_000, ignore_range=True)
    srv = _serve(handler)
    try:
        out = tmp_path / "export.bin"
        written = _download(srv, out)
    finally:
        srv.shutdown()
    assert written == len(payload)
    assert _sha(out.read_bytes()) == _sha(payload)
    assert handler.hits >= 2


# ---- what a run may leave behind, and what the next run may build on ----

STEP = 64 * 1024                 # small chunks, so a few hundred kB show a resume


@pytest.fixture
def fetch(tmp_path, monkeypatch):
    """Download into out/ with small chunks and without waiting between attempts."""
    monkeypatch.setattr(transfer, "CHUNK", STEP, raising=False)
    (tmp_path / "out").mkdir()

    def run(url, name="jira-2026-12-25.zip", **kwargs):
        out = tmp_path / "out" / name
        kwargs.setdefault("backoff", 0)
        return transfer.resilient_download(url, out, **kwargs)
    return run


def _files(tmp_path):
    return sorted(p.name for p in (tmp_path / "out").iterdir())


def test_failed_download_never_gets_the_final_name(fetch, tmp_path, web, ranged):
    payload = os.urandom(10 * STEP)
    site = web(lambda r: ranged(r, payload, cut_after=3 * STEP + 100))
    with pytest.raises(RuntimeError, match="after 2 attempts"):
        fetch(f"{site.url}/export", max_attempts=2)
    assert "jira-2026-12-25.zip" not in _files(tmp_path)
    part = tmp_path / "out" / "jira-2026-12-25.zip.part"
    assert payload.startswith(part.read_bytes()) and part.stat().st_size >= 3 * STEP


def test_next_run_resumes_the_part_file(fetch, tmp_path, web, ranged):
    payload = os.urandom(10 * STEP)
    broken = {"now": True}
    site = web(lambda r: ranged(r, payload, cut_after=3 * STEP + 100 if broken["now"] else None))
    with pytest.raises(RuntimeError):
        fetch(f"{site.url}/export", max_attempts=1)
    broken["now"] = False
    assert fetch(f"{site.url}/export", max_attempts=1) == len(payload)
    assert int(site.seen[-1].headers["Range"].strip("bytes=-")) >= 3 * STEP
    assert (tmp_path / "out" / "jira-2026-12-25.zip").read_bytes() == payload
    assert _files(tmp_path) == ["jira-2026-12-25.zip"]


def test_rerun_with_the_finished_file_in_place(fetch, tmp_path, web, ranged):
    # Same-day rerun: the complete file of run 1 used to be "resumed" -> HTTP 416.
    payload = os.urandom(3 * STEP)
    site = web(lambda r: ranged(r, payload))
    (tmp_path / "out" / "jira-2026-12-25.zip").write_bytes(payload)
    assert fetch(f"{site.url}/export") == len(payload)
    assert (tmp_path / "out" / "jira-2026-12-25.zip").read_bytes() == payload


def test_rerun_does_not_splice_two_exports(fetch, tmp_path, web, ranged):
    old, new = os.urandom(3 * STEP), os.urandom(5 * STEP)
    site = web(lambda r: ranged(r, new))
    out = tmp_path / "out" / "jira-2026-12-25.zip"
    out.write_bytes(old)
    fetch(f"{site.url}/export")
    assert out.read_bytes() == new


def test_part_file_of_another_export_is_not_resumed(fetch, tmp_path, web, ranged):
    # Of the same size, so that only the note next to it can tell them apart.
    exports = {"/export?fileId=old": os.urandom(6 * STEP),
               "/export?fileId=new": os.urandom(6 * STEP)}
    site = web(lambda r: ranged(r, exports[r.path],
                                cut_after=4 * STEP if r.path.endswith("old") else None))
    with pytest.raises(RuntimeError):
        fetch(f"{site.url}/export", params={"fileId": "old"}, max_attempts=1)
    fetch(f"{site.url}/export", params={"fileId": "new"}, max_attempts=1)
    assert (tmp_path / "out" / "jira-2026-12-25.zip").read_bytes() == exports["/export?fileId=new"]


def test_part_file_without_a_note_is_continued_and_checked(fetch, tmp_path, web, ranged):
    # E.g. the partial .zip that 1.3.3 left behind, renamed to .part by hand.
    payload = os.urandom(5 * STEP)
    site = web(lambda r: ranged(r, payload))
    part = tmp_path / "out" / "jira-2026-12-25.zip.part"

    def check(path):
        if path.read_bytes() != payload:
            raise RuntimeError("corrupt")
    part.write_bytes(payload[:2 * STEP])
    fetch(f"{site.url}/export", check=check)
    assert site.seen[0].headers["Range"] == f"bytes={2 * STEP}-"
    part.write_bytes(b"z" * STEP)                         # of something else entirely
    with pytest.raises(RuntimeError, match="corrupt"):
        fetch(f"{site.url}/export", check=check)
    assert (tmp_path / "out" / "jira-2026-12-25.zip").read_bytes() == payload
    fetch(f"{site.url}/export", check=check)              # and the next run starts afresh


def test_changed_size_on_the_server_starts_again(fetch, tmp_path, web, ranged):
    # Same address, other content: 206 with a new total, or 416 when it shrank.
    first, bigger, smaller = os.urandom(6 * STEP), os.urandom(9 * STEP), os.urandom(2 * STEP)
    for changed in (bigger, smaller):
        served = {"body": first, "cut": 4 * STEP}
        site = web(lambda r: ranged(r, served["body"], cut_after=served["cut"]))
        with pytest.raises(RuntimeError):
            fetch(f"{site.url}/export", max_attempts=1)
        served.update(body=changed, cut=None)
        fetch(f"{site.url}/export", max_attempts=1)
        assert (tmp_path / "out" / "jira-2026-12-25.zip").read_bytes() == changed


def test_answer_for_another_range_is_not_appended(fetch, tmp_path, web, ranged, reply):
    # A proxy that answers 206 with a different start would corrupt the file silently.
    payload = os.urandom(8 * STEP)

    def handler(request):
        if len(site.seen) == 1:
            return ranged(request, payload, cut_after=4 * STEP)
        if "Range" in request.headers:
            return reply(206, payload, {"Content-Range":
                                        f"bytes 0-{len(payload) - 1}/{len(payload)}"})
        return reply(200, payload)
    site = web(handler)
    fetch(f"{site.url}/export", max_attempts=2)
    assert (tmp_path / "out" / "jira-2026-12-25.zip").read_bytes() == payload


def test_answer_that_is_too_long_is_not_kept(fetch, tmp_path, web, ranged):
    payload = os.urandom(8 * STEP)

    def handler(request):
        answer = ranged(request, payload, cut_after=4 * STEP if len(site.seen) == 1 else None)
        if len(site.seen) == 2:
            answer.body += b"more than the announced size"
        return answer
    site = web(handler)
    fetch(f"{site.url}/export", max_attempts=3)
    assert (tmp_path / "out" / "jira-2026-12-25.zip").read_bytes() == payload
    assert ["Range" in r.headers for r in site.seen] == [False, True, False]


def test_export_is_asked_for_without_compression(fetch, tmp_path, web, reply):
    # A gzipped transfer has another size than the file: every attempt was thrown away.
    payload = b"export " * STEP

    def handler(request):
        if "gzip" in request.headers.get("Accept-Encoding", ""):
            return reply(200, gzip.compress(payload), {"Content-Encoding": "gzip"})
        return reply(200, payload)
    site = web(handler)
    assert fetch(f"{site.url}/export", max_attempts=2) == len(payload)
    assert (tmp_path / "out" / "jira-2026-12-25.zip").read_bytes() == payload


def test_check_runs_before_the_file_gets_its_name(fetch, tmp_path, web, ranged):
    payload = os.urandom(2 * STEP)
    site = web(lambda r: ranged(r, payload))
    checked = []

    def check(path):
        checked.append((path.name, path.read_bytes() == payload, _files(tmp_path)))
    fetch(f"{site.url}/export", check=check)
    name, whole, files = checked[0]
    assert whole and name != "jira-2026-12-25.zip" and "jira-2026-12-25.zip" not in files
    assert _files(tmp_path) == ["jira-2026-12-25.zip"]


def test_rejected_file_is_set_aside_and_not_resumed(fetch, tmp_path, web, ranged):
    page, export = b"<html>log in</html>", os.urandom(2 * STEP)
    served = {"body": page}
    site = web(lambda r: ranged(r, served["body"]))

    def check(path):
        if path.read_bytes().startswith(b"<html>"):
            raise RuntimeError("not an export")
    with pytest.raises(RuntimeError, match="not an export"):
        fetch(f"{site.url}/export", check=check)
    assert _files(tmp_path) == ["jira-2026-12-25.zip.invalid"]     # kept, but nothing ships it
    served["body"] = export
    fetch(f"{site.url}/export", check=check)
    assert "Range" not in site.seen[-1].headers
    assert (tmp_path / "out" / "jira-2026-12-25.zip").read_bytes() == export


def test_complete_part_file_only_needs_its_check(fetch, tmp_path, web, ranged):
    # The run died between the last byte and the check: no second download.
    payload = os.urandom(4 * STEP)
    site = web(lambda r: ranged(r, payload))

    def killed(path):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        fetch(f"{site.url}/export", check=killed)
    assert _files(tmp_path)[0] == "jira-2026-12-25.zip.part"
    served_so_far = len(site.seen)
    assert fetch(f"{site.url}/export", check=lambda path: None) == len(payload)
    assert (tmp_path / "out" / "jira-2026-12-25.zip").read_bytes() == payload
    assert all(r.headers.get("Range") for r in site.seen[served_so_far:])


# ---- busy servers ----

@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_burst_of_busy_answers_is_sat_out(fetch, tmp_path, web, reply, status):
    payload = os.urandom(STEP)
    site = web(lambda r: reply(status) if len(site.seen) <= 5 else reply(200, payload))
    assert fetch(f"{site.url}/export", max_attempts=8) == len(payload)
    assert len(site.seen) == 6                     # one request per attempt, none hidden


def test_busy_answers_until_the_end_raise_runtimeerror(fetch, tmp_path, web, reply):
    site = web(lambda r: reply(503))
    with pytest.raises(RuntimeError, match="503") as err:
        fetch(f"{site.url}/export", max_attempts=3)
    assert err.value.status == 503
    assert len(site.seen) == 3
    assert _files(tmp_path) == []


def test_retry_after_is_respected(fetch, web, reply, monkeypatch):
    waits = []
    monkeypatch.setattr(transfer.time, "sleep", waits.append)
    site = web(lambda r: reply(429, headers={"Retry-After": "120"}) if len(site.seen) == 1
               else reply(429, headers={"Retry-After": "86400"}) if len(site.seen) == 2
               else reply(200, b"ok"))
    fetch(f"{site.url}/export", backoff=1)
    assert waits[0] == 120
    assert 60 <= waits[1] <= 3600                  # capped: nobody waits a day


def test_refused_download_fails_at_once(fetch, web, reply):
    site = web(lambda r: reply(404, b"gone"))
    with pytest.raises(RuntimeError, match="404") as err:
        fetch(f"{site.url}/export", max_attempts=5)
    assert err.value.status == 404
    assert len(site.seen) == 1


def test_403_after_a_drop_is_a_stale_link(fetch, tmp_path, web, ranged, reply):
    payload = os.urandom(6 * STEP)

    def handler(request):
        if len(site.seen) == 1:
            return ranged(request, payload, cut_after=3 * STEP)
        return reply(403) if len(site.seen) == 2 else ranged(request, payload)
    site = web(handler)
    assert fetch(f"{site.url}/export", max_attempts=5) == len(payload)
    assert (tmp_path / "out" / "jira-2026-12-25.zip").read_bytes() == payload


def test_403_from_the_start_is_a_refusal(fetch, tmp_path, web, ranged, reply):
    # Also with a .part of an earlier run on disk: no retries, and the .part stays.
    payload = os.urandom(6 * STEP)
    refuse = {"now": False}
    site = web(lambda r: reply(403) if refuse["now"] else ranged(r, payload, cut_after=3 * STEP))
    with pytest.raises(RuntimeError):
        fetch(f"{site.url}/export", max_attempts=1)
    refuse["now"] = True
    before = len(site.seen)
    with pytest.raises(RuntimeError, match="403"):
        fetch(f"{site.url}/export", max_attempts=5)
    assert len(site.seen) == before + 1
    assert "jira-2026-12-25.zip.part" in _files(tmp_path)


# ---- secrets ----

SIGNED = "token=SIGNED.JWT.VALUE&client=TENANT-UUID"


def _redirect_to(reply, target):
    return lambda r: reply(302, headers={"Location": target})


def test_cookies_and_basic_auth_stay_on_the_site(fetch, web, reply):
    media = web(lambda r: reply(200, b"PK"))
    site = web(_redirect_to(reply, f"http://localhost:{media.port}/file/x/binary?{SIGNED}"))
    fetch(f"{site.url}/plugins/servlet/export/download/",
          headers={"Authorization": "Basic Zm9vOmJhcg=="},
          cookies={"tenant.session.token": "SESSION", "atlassian.xsrf.token": "XSRF"})
    assert "tenant.session.token=SESSION" in site.seen[0].headers["Cookie"]
    assert "Cookie" not in media.seen[0].headers
    assert "Authorization" not in media.seen[0].headers


def test_signed_url_is_not_in_the_http_error(fetch, web, reply):
    echo = b'{"error":{"href":"https://media.example.test/file/x/binary?' + SIGNED.encode() + b'"}}'
    site = web(lambda r: reply(404, echo) if r.path.startswith("/file/")
               else reply(302, headers={"Location": f"/file/x/binary?{SIGNED}"}))
    with pytest.raises(RuntimeError) as err:
        fetch(f"{site.url}/servlet?fileId=abc", max_attempts=1)
    text = str(err.value)
    assert "404" in text and "/file/x/binary" in text
    assert "SIGNED" not in text and "TENANT-UUID" not in text


def test_signed_url_is_not_in_the_connection_error(fetch, web, reply, monkeypatch):
    # No connect retries: refusing a connection takes Windows two seconds each time.
    monkeypatch.setattr(transfer, "_new_session", requests.Session)
    site = web(_redirect_to(reply, f"http://127.0.0.1:9/file/x/binary?{SIGNED}"))
    with pytest.raises(RuntimeError) as err:
        fetch(f"{site.url}/servlet", max_attempts=1)
    assert "SIGNED" not in str(err.value) and "TENANT-UUID" not in str(err.value)


# ---- disk space ----

def test_resume_needs_room_only_for_the_rest(fetch, tmp_path, web, ranged, monkeypatch):
    payload = os.urandom(10 * STEP)
    broken = {"now": True}
    site = web(lambda r: ranged(r, payload, cut_after=6 * STEP if broken["now"] else None))
    with pytest.raises(RuntimeError):
        fetch(f"{site.url}/export", max_attempts=1)
    broken["now"] = False
    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr("shutil.disk_usage", lambda p: usage(10**9, 0, 5 * STEP))
    fetch(f"{site.url}/export", max_attempts=1)
    assert (tmp_path / "out" / "jira-2026-12-25.zip").read_bytes() == payload


def test_fresh_download_needs_room_for_everything(fetch, tmp_path, web, ranged, monkeypatch):
    site = web(lambda r: ranged(r, os.urandom(10 * STEP)))
    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr("shutil.disk_usage", lambda p: usage(10**9, 0, 5 * STEP))
    with pytest.raises(RuntimeError, match="Not enough free disk") as err:
        fetch(f"{site.url}/export", max_attempts=1)
    assert "MIN_FREE_DISK_MB" not in str(err.value)     # it only moves the warning
    assert _files(tmp_path) == []


# ---- tunables ----

@pytest.mark.parametrize("value", ["", "ten", "-3", "0"])
def test_bad_attempts_setting_falls_back(fetch, web, reply, monkeypatch, value):
    monkeypatch.setenv("BACKUP_DOWNLOAD_MAX_ATTEMPTS", value)
    site = web(lambda r: reply(503))
    with pytest.raises(RuntimeError, match="503"):
        fetch(f"{site.url}/export")
    assert len(site.seen) == 8


def test_attempts_setting_from_the_env_file(fetch, tmp_path, web, reply):
    (tmp_path / ".env").write_text("BACKUP_DOWNLOAD_MAX_ATTEMPTS=3\n", encoding="utf-8")
    config.load()
    site = web(lambda r: reply(503))
    with pytest.raises(RuntimeError, match="503"):
        fetch(f"{site.url}/export")
    assert len(site.seen) == 3
