"""
Offline tests for backup.ui — hidden multi-line input, rich markup, redaction.

`rich` is optional and not needed here: a stand-in with rich's markup rules shows
what a user with the [ui] extra would see.
"""
import hashlib
import importlib.util
import os
import re
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from backup import ui

REPO = Path(__file__).resolve().parents[1]


# ---- a paste of several lines ----

CURL = ("curl 'https://acme.example.test/' \\\n"
        "  -H 'accept: */*' \\\n"
        "  -b 'tenant.session.token=AAA; atlassian.xsrf.token=BBB' \\\n"
        "  -H 'user-agent: x'")


def _type(text, pauses=()):
    """(read_key, waiting) for scripted input; after the positions in `pauses` nothing waits."""
    left = list(text)

    def read_key():
        return left.pop(0) if left else ""

    def waiting():
        return bool(left) and len(text) - len(left) not in pauses
    return read_key, waiting, left


@pytest.mark.parametrize("enter", ["\r", "\n"])
def test_paste_is_read_to_its_end(enter):
    read_key, waiting, left = _type(CURL.replace("\n", enter) + enter)
    assert ui._collect_paste(read_key, waiting).rstrip() == CURL
    assert left == []                                 # nothing remains for the next prompt


def test_slow_paste_is_held_together_by_the_continuation_marks():
    text = CURL + "\n"
    pauses = {i + 1 for i, c in enumerate(text) if c == "\n"}
    read_key, waiting, left = _type(text, pauses)
    assert ui._collect_paste(read_key, waiting) == CURL
    assert left == []


def test_other_formats_do_not_spill_either():
    # "Copy as PowerShell" has no continuation marks, but it arrives in one go.
    text = "$session = New-Object X\r$session.UserAgent = 'y'\rInvoke-WebRequest z\r"
    read_key, waiting, left = _type(text)
    assert ui._collect_paste(read_key, waiting) == text.replace("\r", "\n").rstrip()
    assert left == []


def test_typed_line_ends_at_enter():
    read_key, waiting, left = _type("a=1; b=3\b2\rnext answer\r", pauses={11})
    assert ui._collect_paste(read_key, waiting) == "a=1; b=2"
    assert "".join(left) == "next answer\r"


def test_ctrl_c_cancels():
    with pytest.raises(KeyboardInterrupt):
        ui._collect_paste(*_type("abc\x03")[:2])


@pytest.mark.parametrize("curl", [CURL, CURL.replace("\\\n", "^\n")])
def test_paste_without_a_console(monkeypatch, curl):
    lines = iter([*curl.split("\n"), "next answer"])
    monkeypatch.setattr("getpass.getpass", lambda question="": next(lines))
    assert ui.prompt("Paste cURL", secret="paste") == curl
    assert next(lines) == "next answer"


def test_empty_paste_keeps_the_default(monkeypatch):
    monkeypatch.setattr("getpass.getpass", lambda question="": "")
    assert ui.prompt("Paste cURL", "current", secret="paste") == "current"


def test_terminal_is_restored(monkeypatch):
    # The POSIX side with a stand-in for termios, so that it is exercised on Windows as well.
    before = [0, 0, 0, 0b1111, 0, 0, [0] * 32]
    applied = []
    termios = types.ModuleType("termios")
    vars(termios).update(ECHO=0b0010, ICANON=0b0100, VMIN=6, VTIME=5, TCSADRAIN=1, error=OSError,
                         tcgetattr=lambda fd: [*before[:6], list(before[6])],
                         tcsetattr=lambda fd, when, mode: applied.append(mode))
    typed = list("t\u00f6ken\n".encode())
    monkeypatch.setitem(sys.modules, "termios", termios)
    monkeypatch.setattr(os, "O_NOCTTY", 0, raising=False)
    monkeypatch.setattr(os, "open", lambda path, flags: 99)
    monkeypatch.setattr(os, "close", lambda fd: None)
    monkeypatch.setattr(os, "read", lambda fd, n: bytes([typed.pop(0)]) if typed else b"")
    monkeypatch.setattr("select.select", lambda r, w, x, timeout: ([], [], []))
    with ui._terminal_keys() as (read_key, waiting):
        assert ui._collect_paste(read_key, waiting) == "t\u00f6ken"
        hidden = applied[0]
        assert hidden[3] == 0b1001 and (hidden[6][6], hidden[6][5]) == (1, 0)
    assert applied[-1] == before


CHILD = """
import hashlib
from backup import ui
text = ui.prompt("Paste cURL", secret="paste")
answer = input("next: ")
print("RESULT", len(text), hashlib.sha256(text.encode()).hexdigest(), repr(answer))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX pseudo-terminal")
def test_paste_on_a_real_terminal():
    import pty
    import select
    # Longer than the 4096 characters a terminal line can hold while it is being edited.
    text = CURL.replace("AAA", "A" * 9000)
    parent, child = pty.openpty()
    own_terminal = "import fcntl, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0)"
    process = subprocess.Popen(
        [sys.executable, "-c", f"{own_terminal}\n{CHILD}"],
        stdin=child, stdout=child, stderr=child, start_new_session=True,
        env={**os.environ, "PYTHONPATH": str(REPO)})
    os.close(child)
    shown = b""

    def wait_for(what):
        nonlocal shown
        while what not in shown:
            assert select.select([parent], [], [], 30)[0], f"no {what!r} in {shown!r}"
            shown += os.read(parent, 4096)
    try:
        wait_for(b"then Enter]: ")
        data = f"{text}\r".encode()
        while data:
            data = data[os.write(parent, data[:512]):]
        wait_for(b"next: ")
        os.write(parent, b"yes\r")
        wait_for(b"RESULT")
        wait_for(b"'yes'")
    finally:
        process.kill()
        process.wait()
        os.close(parent)
    result = shown.split(b"RESULT")[1].split()
    assert result[1].decode() == hashlib.sha256(text.encode()).hexdigest()
    assert b"AAAA" not in shown                        # never echoed


# ---- rich ----

class _Markup:
    """The part of rich.markup that matters: which text it removes as a style tag."""
    TAG = re.compile(r"((\\*)\[([a-z#/@][^[]*?)])")

    @staticmethod
    def escape(markup):
        return re.sub(r"(\\*)(\[[a-z#/@][^[]*?])", r"\1\1\\\2", markup)

    @classmethod
    def render(cls, markup):
        def one(m):
            slashes, tag = m[2], m[0][len(m[2]):]
            half = "\\" * (len(slashes) // 2)
            return half + tag if len(slashes) % 2 else half
        return cls.TAG.sub(one, markup)


@pytest.fixture
def rich_ui(monkeypatch):
    """backup.ui loaded a second time, next to a stand-in for rich; .shown is its output."""
    shown = []

    class Console:
        legacy_windows = False

        def __init__(self, **kwargs):
            pass

        def print(self, item):
            for text in (item.cells if isinstance(item, Table) else [item]):
                shown.append(_Markup.render(text))

        def rule(self, title, style=None):
            shown.append(_Markup.render(title))

    class Table:
        def __init__(self, title=None, **kwargs):
            self.cells = [title] if title else []

        def add_column(self, **kwargs):
            pass

        def add_row(self, *cells):
            self.cells += cells

    class Prompt:
        @staticmethod
        def ask(prompt, *, default=...):
            shown.append(_Markup.render(prompt))
            return default

    nothing = types.SimpleNamespace
    parts = {"console": {"Console": Console}, "markup": {"escape": _Markup.escape},
             "progress": dict.fromkeys(("Progress", "BarColumn", "DownloadColumn", "TextColumn",
                                        "TimeElapsedColumn", "TransferSpeedColumn"), nothing),
             "prompt": {"Prompt": Prompt, "Confirm": Prompt}, "table": {"Table": Table}}
    for name, attributes in {"": {}, **{f".{k}": v for k, v in parts.items()}}.items():
        module = types.ModuleType(f"rich{name}")
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, module.__name__, module)
    spec = importlib.util.spec_from_file_location("backup.ui_with_rich", ui.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.HAVE_RICH
    module.shown = shown
    return module


def test_rich_does_not_swallow_the_choices_of_a_prompt(rich_ui):
    assert rich_ui.prompt("Storage provider [local/gcs/s3/azure]", "local") == "local"
    rich_ui.confirm("Really [yes/no]?", default=True)
    assert rich_ui.shown == ["Storage provider [local/gcs/s3/azure]", "Really [yes/no]?"]


@pytest.mark.parametrize("show", ["info", "ok", "warn", "error", "section"])
def test_rich_shows_bracketed_text(rich_ui, show):
    getattr(rich_ui, show)("[download] file [/x] of C:\\[old]")
    assert "[download] file [/x] of C:\\[old]" in rich_ui.shown[0]


def test_rich_shows_bracketed_table_cells(rich_ui):
    rich_ui.table("Files [all]", [("[a].zip", "[b]")])
    assert rich_ui.shown == ["Files [all]", "[a].zip", "[b]"]


def test_with_the_real_rich():
    pytest.importorskip("rich")
    assert ui.HAVE_RICH
    with ui._con.capture() as captured:
        ui.info("choices [local/gcs/s3/azure]")
    assert "[local/gcs/s3/azure]" in captured.get()


# ---- redaction ----

@pytest.mark.parametrize("text,kept,gone", [
    ("404 from https://media.example.test/file/x/binary?token=abc.def&client=TENANT",
     "https://media.example.test/file/x/binary", ("abc.def", "TENANT")),
    ("Max retries exceeded with url: /file/x/binary?token=SIGNED&client=T1 (Caused by",
     "(Caused by", ("SIGNED", "T1")),
    ("{'status': 'Success', 'token': 'PLAIN', 'progress': 100}", "'progress': 100", ("PLAIN",)),
    ('{"mediaToken": "PLAIN", "id": 7}', '"id": 7', ("PLAIN",)),
    ("sent tenant.session.token=AAA.BBB; atlassian.xsrf.token=CCC", "tenant.session.token=",
     ("AAA.BBB", "CCC")),
    ("bearer eyJhbGciOiJI.eyJzdWIiOiIx.c2ln rejected", "rejected", ("eyJ", "c2ln")),
    ("cloning https://deploy:PASS@git.example.test/x.git", "git.example.test/x.git", ("PASS",)),
    ("(see https://a.example.test/x?key=K1)/y?key=K2 and why?", "/y?*** and why?", ("K1", "K2")),
])
def test_redact(text, kept, gone):
    shown = ui.redact(text)
    assert kept in shown and not [part for part in gone if part in shown]


@pytest.mark.parametrize("text", [
    "API token: create one at https://id.atlassian.com/manage-api-tokens",
    "cookies (at minimum: tenant.session.token and atlassian.xsrf.token).",
    "Cookies are auto-extracted; a plain 'name=value; ...' blob also works.",
    "Test the new cookies against Jira now? (y/n)",
    "[download] got 5 of 10 bytes - attempt 1/8",
    "Wrote jenkins-setup.groovy, global env STORAGE_DEST = gs-bucket",
])
def test_redact_leaves_ordinary_text_alone(text):
    assert ui.redact(text) == text


@pytest.mark.parametrize("text", ["A1b2-" * 3_000, "a/" * 50_000], ids=["token", "path"])
def test_redact_copes_with_very_long_words(text):
    # An error page can hold an inline image or a huge token: that took minutes to hours.
    start = time.perf_counter()
    assert ui.redact(text) == text
    assert time.perf_counter() - start < 2


def test_messages_are_redacted(capsys):
    for show in (ui.info, ui.ok, ui.warn, ui.error):
        show("failed: /download?token=SECRETVALUE")
    ui.table("", [("JENKINS_REPO_URL", "https://deploy:SECRETVALUE@git.example.test/x.git")])
    assert "SECRETVALUE" not in "".join(capsys.readouterr())
