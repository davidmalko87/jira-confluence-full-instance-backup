"""
Console UI helpers — uses `rich` when available, degrades to plain text when not.

`rich` is an OPTIONAL dependency (pip install rich, or -r requirements-ui.txt).
Everything works without it. Output is ASCII-only by design ([LEVEL] tags, not
emoji) so it never crashes on a legacy Windows console (cp1252); rich is used
purely for color, and unicode-heavy widgets (rule lines, progress bars) are
gated to terminals that can render them. Text that is shown never goes through
rich's markup: it would swallow [bracketed] words such as the choices of a prompt.

stdout = progress / info / warnings, stderr = fatal errors only. (Warnings go to
stdout so a CI runner that wraps native-command stderr as an error — e.g.
Jenkins' PowerShell step — doesn't make benign warnings look like failures.)

Author: David Malko. Version: see backup.__version__ (history: CHANGELOG.md).
"""
import codecs
import getpass
import os
import re
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Literal

# Best-effort: never crash on a stray non-ASCII byte in the plain path.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

try:
    from rich.console import Console
    from rich.markup import escape
    from rich.progress import (Progress, BarColumn, DownloadColumn,
                               TextColumn, TimeElapsedColumn, TransferSpeedColumn)
    from rich.prompt import Prompt, Confirm
    from rich.table import Table
    _con = Console()
    _err = Console(stderr=True)
    HAVE_RICH = True
    # Box-drawing / progress glyphs are unsafe on the legacy Windows console.
    RICH_UNICODE = not _con.legacy_windows
except ImportError:                                # pragma: no cover - env dependent
    _con = _err = None
    HAVE_RICH = RICH_UNICODE = False

    def escape(markup: str) -> str:
        """Without rich there is no markup to protect the text from."""
        return markup


# Muted, low-contrast palette (kept readable; avoids the loud bright defaults).
_C_RULE = "grey50"
_C_TITLE = "steel_blue"
_C_INFO = "grey62"
_C_OK = "sea_green3"
_C_WARN = "gold3"
_C_ERR = "indian_red"


# What must never reach a console, a log or a CI build page. No pattern may start at any
# letter: "letters, then token=" took minutes on one very long word.
_SECRETS = (
    # user:password@ in a URL
    (re.compile(r"(https?://)[^\s/@'\"<>]+@", re.I), r"\1***@"),
    # the query of a URL or path: signed links carry their token there
    (re.compile(r"(?<![^\s?'\"<>)])(?=[^\s?'\"<>/]*/)([^\s?'\"<>]+)\?[^\s'\"<>)]+"), r"\1?***"),
    # name=value, and "name": "value" as in JSON or a printed dict
    (re.compile(r"((?:token|secret|password|signature|jwt)=)[^\s&;,'\"<>)]+", re.I), r"\1***"),
    (re.compile(r"(['\"][\w.-]*(?:token|secret|password|signature|jwt)['\"]\s*:\s*['\"])[^'\"]+",
                re.I), r"\1***"),
    # a bare JWT
    (re.compile(r"\beyJ[\w-]{6,}\.[\w-]+(?:\.[\w-]*)?"), "***"),
)


def redact(text: object) -> str:
    """`text` without signed-URL queries, tokens and session cookies.

    For everything that comes from outside: HTTP bodies, redirect targets and
    exception texts (requests puts the full request path into its messages).
    """
    out = str(text)
    for pattern, replacement in _SECRETS:
        out = pattern.sub(replacement, out)
    return out


def section(title: str) -> None:
    if RICH_UNICODE:
        _con.rule(f"[{_C_TITLE}]{escape(title)}[/]", style=_C_RULE)
    elif HAVE_RICH:
        _con.print(f"[{_C_TITLE}]-- {escape(title)} --[/]")
    else:
        print(f"\n=== {title} ===")


def info(msg: str) -> None:
    msg = escape(redact(msg))
    _con.print(f"[{_C_INFO}][INFO][/] {msg}") if HAVE_RICH else print(f"[INFO] {msg}")


def ok(msg: str) -> None:
    msg = escape(redact(msg))
    _con.print(f"[{_C_OK}][OK][/] {msg}") if HAVE_RICH else print(f"[OK] {msg}")


def warn(msg: str) -> None:
    # stdout, not stderr: a warning is not a failure, and CI runners that treat
    # native stderr as an error (Jenkins' powershell step) would otherwise flag it.
    msg = escape(redact(msg))
    _con.print(f"[{_C_WARN}][WARN][/] {msg}") if HAVE_RICH else print(f"[WARN] {msg}")


def error(msg: str) -> None:
    msg = escape(redact(msg))
    _err.print(f"[{_C_ERR}][ERROR][/] {msg}") if HAVE_RICH \
        else print(f"[ERROR] {msg}", file=sys.stderr)


@contextmanager
def _windows_keys() -> Iterator[tuple[Callable[[], str], Callable[[], bool]]]:
    """(read one key without echo, is more input waiting?) for a Windows console."""
    import msvcrt

    def waiting() -> bool:
        for _ in range(10):                 # a paste arrives key by key
            if msvcrt.kbhit():
                return True
            time.sleep(0.02)
        return False
    yield msvcrt.getwch, waiting


@contextmanager
def _terminal_keys() -> Iterator[tuple[Callable[[], str], Callable[[], bool]]]:
    """The same for a POSIX terminal.

    getpass is no use for several lines: it discards what is waiting before and
    after each one. Reading without ICANON also lifts the terminal's limit of 4096
    characters per line, which a cookie header easily exceeds.
    """
    import select
    import termios
    fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    try:
        try:
            before, hidden = termios.tcgetattr(fd), termios.tcgetattr(fd)
        except termios.error as exc:
            raise OSError(*exc.args) from exc                # not a terminal after all
        hidden[3] &= ~(termios.ECHO | termios.ICANON)
        hidden[6][termios.VMIN], hidden[6][termios.VTIME] = 1, 0
        decoder = codecs.getincrementaldecoder("utf-8")("replace")

        def read_key() -> str:
            while True:
                byte = os.read(fd, 1)
                key = decoder.decode(byte)
                if key or not byte:
                    return key
        termios.tcsetattr(fd, termios.TCSADRAIN, hidden)
        try:
            yield read_key, lambda: bool(select.select([fd], [], [], 0.2)[0])
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, before)
    finally:
        os.close(fd)


def _collect_paste(read_key: Callable[[], str], waiting: Callable[[], bool]) -> str:
    """Read a paste to its end, however many lines it has.

    Enter ends it only when the line does not announce another one (backslash in
    bash, caret in cmd) and no more input is waiting. Stopping at the first line
    break would let the rest of the paste answer the next prompts, the archive
    password among them.
    """
    text = ""
    while True:
        key = read_key()
        if key == "\x03":                                    # Ctrl+C
            raise KeyboardInterrupt
        if key in ("", "\x04", "\x1a"):                      # end of input
            return text
        if key in "\r\n":
            if not text.rstrip(" \t").endswith(("\\", "^")) and not waiting():
                return text
            text += "\n"
        elif key in "\b\x7f":
            text = text[:-1]
        else:
            text += key


def _hidden_paste(question: str) -> str:
    """Ask for hidden input of any number of lines."""
    keys = _windows_keys if os.name == "nt" else _terminal_keys
    if sys.stdin is not None and sys.stdin.isatty():
        try:
            with keys() as (read_key, waiting):
                print(question, end="", flush=True)
                text = _collect_paste(read_key, waiting)
            print()
            return text
        except (ImportError, OSError):
            pass                                             # no terminal to control
    line = getpass.getpass(question)
    text = line
    while line.rstrip().endswith(("\\", "^")):
        line = getpass.getpass("")
        text += f"\n{line}"
    return text


def prompt(label: str, default: str | None = None,
           secret: bool | Literal["paste"] = False) -> str:
    """Ask for one value. `secret` hides the input; "paste" also takes several lines."""
    if secret:
        # Hidden on purpose (no echo to screen/scrollback).
        question = f"{label} [input hidden - paste, then Enter]: "
        val = _hidden_paste(question).strip() if secret == "paste" else getpass.getpass(question)
        return val or (default or "")
    if HAVE_RICH:
        return Prompt.ask(escape(label), default=default or None) or ""
    suffix = f" [{default}]" if default else ""
    val = input(f"{label}{suffix}: ").strip()
    return val or (default or "")


def confirm(label: str, default: bool = False) -> bool:
    if HAVE_RICH:
        return Confirm.ask(escape(label), default=default)
    d = "Y/n" if default else "y/N"
    val = input(f"{label} [{d}]: ").strip().lower()
    return default if not val else val in ("y", "yes")


def table(title: str, rows: list[tuple[str, str]]) -> None:
    """Two-column key/value table (ASCII-safe: no box borders)."""
    if HAVE_RICH:
        t = Table(title=escape(title) or None, show_header=False, box=None)
        t.add_column(style="bold")
        t.add_column()
        for k, v in rows:
            t.add_row(escape(k), escape(redact(v)))
        _con.print(t)
    else:
        if title:
            print(title)
        width = max((len(k) for k, _ in rows), default=0)
        for k, v in rows:
            print(f"  {k.ljust(width)} : {redact(v)}")


@contextmanager
def progress_bar(total: int | None, description: str) -> Iterator[Callable[[int], None]]:
    """
    Context manager yielding an `update(n_bytes)` callable for streaming
    transfers. `total` may be None when the size is unknown. Falls back to
    periodic percentage prints when a rich progress bar isn't safe to render.
    """
    if RICH_UNICODE:
        cols = [TextColumn("[progress.description]{task.description}"), BarColumn(),
                DownloadColumn(), TransferSpeedColumn(), TimeElapsedColumn()]
        with Progress(*cols, console=_con, transient=True) as prog:
            task = prog.add_task(escape(description), total=total)
            yield lambda n: prog.update(task, advance=n)
    else:
        state = {"done": 0, "last": -1}

        def update(n: int) -> None:
            state["done"] += n
            if total:
                pct = int(state["done"] * 100 / total)
                if pct != state["last"] and pct % 10 == 0:
                    print(f"  {description}: {pct}%")
                    state["last"] = pct

        print(f"  {description}: starting"
              + (f" ({total / 1048576:.1f} MB)" if total else ""))
        yield update
        print(f"  {description}: done ({state['done'] / 1048576:.1f} MB)")


@contextmanager
def status(description: str) -> Iterator[None]:
    """Spinner/status for indefinite waits (e.g. polling)."""
    if RICH_UNICODE:
        with _con.status(escape(description)):
            yield
    else:
        print(f"  {description}")
        yield
