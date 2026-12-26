"""Shared fixtures: an isolated environment, small real exports, a scripted local web server.

Nothing here leaves the machine: the servers listen on 127.0.0.1 only.
"""
import http.server
import io
import json
import os
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from backup import config

# Settings the tool reads from the environment without a config.SPEC entry.
_OTHER_SETTINGS = ("MIN_FREE_DISK_MB", "STORAGE_PREFIX", "JIRA_DOWNLOAD_EXISTING",
                   "BACKUP_DOWNLOAD_MAX_ATTEMPTS", "BACKUP_DOWNLOAD_READ_TIMEOUT",
                   "BACKUP_DOWNLOAD_BACKOFF")


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run every test in an empty folder, without a keyboard and without the settings of
    whoever runs it."""
    saved = dict(os.environ)
    for name in [env for _, env, _, _ in config.SPEC] + list(_OTHER_SETTINGS):
        os.environ.pop(name, None)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO())
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def make_export() -> Callable[..., bytes]:
    """Build the bytes of a small valid export ZIP: make_export("jira", b"payload")."""
    def build(product: str = "jira", payload: bytes = b"<x/>") -> bytes:
        names = (("entities.xml", "activeobjects.xml") if product == "jira"
                 else ("exportDescriptor.properties", "attachments/1"))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
            for name in names:
                zf.writestr(name, payload)
        return buf.getvalue()
    return build


@dataclass
class Request:
    """One request a test server received."""
    method: str
    path: str
    headers: dict[str, str]
    body: bytes


@dataclass
class Reply:
    """What a test server answers; `cut_after` closes the connection after that many bytes."""
    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    cut_after: int | None = None


@dataclass
class Site:
    """A running test server and the requests it has received so far."""
    url: str
    port: int
    seen: list[Request]


@pytest.fixture
def reply() -> type[Reply]:
    """The Reply class, for tests that script a server."""
    return Reply


@pytest.fixture
def ranged(reply: type[Reply]) -> Callable[..., Reply]:
    """Answer a request for `payload` the way a Range-capable server does (RFC 9110)."""
    def answer(request: Request, payload: bytes, *, cut_after: int | None = None) -> Reply:
        wanted = request.headers.get("Range")
        if not wanted:
            return reply(200, payload, cut_after=cut_after)
        start = int(wanted.split("=", 1)[1].split("-", 1)[0])
        if start >= len(payload):
            return reply(416, b"", {"Content-Range": f"bytes */{len(payload)}"})
        return reply(206, payload[start:],
                     {"Content-Range": f"bytes {start}-{len(payload) - 1}/{len(payload)}"},
                     cut_after=cut_after)
    return answer


@pytest.fixture
def web() -> Iterator[Callable[[Callable[[Request], Reply]], Site]]:
    """Start local web servers: web(handler) -> Site; handler maps a Request to a Reply."""
    servers: list[http.server.ThreadingHTTPServer] = []

    def start(handler: Callable[[Request], Reply]) -> Site:
        seen: list[Request] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:    # keep the test output clean
                pass

            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                request = Request(self.command, self.path, dict(self.headers.items()),
                                  self.rfile.read(length))
                seen.append(request)
                out = handler(request)
                self.send_response(out.status)
                for name, value in out.headers.items():
                    self.send_header(name, value)
                if "Content-Length" not in out.headers:
                    self.send_header("Content-Length", str(len(out.body)))
                self.end_headers()
                self.wfile.write(out.body if out.cut_after is None
                                 else out.body[:out.cut_after])

            do_GET = do_POST = _answer

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02},
                         daemon=True).start()
        servers.append(server)
        port = server.server_address[1]
        return Site(f"http://127.0.0.1:{port}", port, seen)

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Let sleep() move the clock instead of waiting; returns the list of requested waits."""
    waits: list[float] = []
    real_time = time.time
    monkeypatch.setattr(time, "time", lambda: real_time() + sum(waits))
    monkeypatch.setattr(time, "sleep", waits.append)
    return waits


class FakeJira:
    """Jira's /rest/backup endpoints with scripted answers.

    A list of answers is used up one by one; its last entry repeats.
    """

    FILE_ID = "0a1b2c3d-1111-2222-3333-444455556666"

    def __init__(self, reply, ranged, export):
        self.reply, self.ranged, self.export = reply, ranged, export
        self.runbackup = [reply(200, b'{"taskId":"10002"}')]
        self.last_task = [reply(200, b"10001")]
        self.progress = [self.done()]
        self.download = None
        self.calls = []

    def done(self, **extra):
        body = {"status": "Success", "description": "Cloud Export task", "progress": 100,
                "result": f"{self.FILE_ID}/binary", "exportType": "CLOUD", **extra}
        return self.reply(200, json.dumps(body).encode())

    def state(self, **body):
        return self.reply(200, json.dumps(body).encode())

    def __call__(self, request):
        path = request.path.split("?")[0]
        name = path.rstrip("/").rsplit("/", 1)[-1]
        self.calls.append(name)
        if name == "download":
            return self.download or self.ranged(request, self.export)
        script = {"runbackup": self.runbackup, "lastTaskId": self.last_task,
                  "getProgress": self.progress}[name]
        return script.pop(0) if len(script) > 1 else script[0]


class FakeConfluence:
    """Confluence's OBM endpoints with scripted answers (see FakeJira)."""

    def __init__(self, reply, ranged, export):
        self.reply, self.ranged, self.export = reply, ranged, export
        self.runbackup = [reply(200, b"{}")]
        self.progress = [self.done()]
        self.calls = []

    def state(self, **body):
        return self.reply(200, json.dumps(body).encode())

    def done(self, **extra):
        return self.state(**{"fileName": "abc123", "size": len(self.export),
                             "concurrentBackupInProgress": False, "isOutdated": False,
                             "alternativePercentage": "100",
                             "currentStatus": "Site export (backup) finished successfully.",
                             **extra})

    def __call__(self, request):
        self.calls.append(request.path)
        if request.path == "/wiki/rest/obm/1.0/runbackup":
            script = self.runbackup
        elif request.path == "/wiki/rest/obm/1.0/getprogress":
            script = self.progress
        elif request.path == "/wiki/download/temp/filestore/abc123":
            return self.ranged(request, self.export)
        else:
            return self.reply(404)
        return script.pop(0) if len(script) > 1 else script[0]


@pytest.fixture
def fake_jira(reply, ranged, make_export) -> FakeJira:
    """A Jira that exports at once; hand it to web()."""
    return FakeJira(reply, ranged, make_export("jira"))


@pytest.fixture
def fake_confluence(reply, ranged, make_export) -> FakeConfluence:
    """A Confluence that backs up at once; hand it to web()."""
    return FakeConfluence(reply, ranged, make_export("confluence"))
