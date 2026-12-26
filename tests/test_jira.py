"""
Offline tests for backup.jira — trigger, poll, download and exit codes.

A small fake of Jira's /rest/backup endpoints runs on localhost. The answers it
can give are the ones seen in public reports: a 412 frequency limit, a 500 for an
export that starts anyway (JRACLOUD-94107), status "Failed", "Success" without a
result, a login page instead of JSON.
"""
import sys

import pytest
import requests

from backup import jira

COOKIES = {"tenant.session.token": "SESSION.JWT.VALUE", "atlassian.xsrf.token": "XSRFVALUE"}
LOGIN_PAGE = b"<!DOCTYPE html><html><body>Log in to continue</body></html>"


@pytest.fixture
def server(fake_jira):
    return fake_jira


@pytest.fixture
def run(web, server, tmp_path, no_waiting):
    """run(**kwargs) -> jira.run_backup against the fake site."""
    site = web(server)
    server.site = site

    def call(**kwargs):
        kwargs.setdefault("name_template", "{product}")
        return jira.run_backup(site.url, COOKIES, tmp_path / "out", **kwargs)
    return call


def _out(tmp_path):
    return sorted(p.name for p in (tmp_path / "out").iterdir())


def test_full_flow(run, server, tmp_path):
    assert run() == tmp_path / "out" / "jira.zip"
    assert (tmp_path / "out" / "jira.zip").read_bytes() == server.export
    assert "taskId=10002" in next(r.path for r in server.site.seen if "getProgress" in r.path)


# ---- cooldown: the existing export ----

@pytest.fixture
def cooldown(server, reply):
    server.runbackup = [reply(412, b"Backup frequency is limited. You can not make another "
                                   b"backup right now.")]


def test_cooldown_downloads_the_existing_export(run, cooldown, tmp_path):
    assert run() == tmp_path / "out" / "jira.zip"


def test_cooldown_with_a_broken_download_fails(run, cooldown, server, tmp_path, monkeypatch):
    # Used to be reported as "likely expired": exit 0, and the partial file was shipped.
    monkeypatch.setenv("BACKUP_DOWNLOAD_MAX_ATTEMPTS", "2")
    server.download = server.reply(200, server.export, cut_after=50)
    with pytest.raises(RuntimeError, match="after 2 attempts"):
        run()
    assert "jira.zip" not in _out(tmp_path)


@pytest.mark.parametrize("status", [404, 410])
def test_cooldown_with_an_expired_export_is_skipped(run, cooldown, server, tmp_path, status):
    server.download = server.reply(status)
    assert run() is None
    assert _out(tmp_path) == ["jira_cooldown.txt"]


def test_cooldown_with_an_invalid_export_fails(run, cooldown, server, tmp_path):
    server.download = server.reply(200, LOGIN_PAGE)
    with pytest.raises(RuntimeError, match="invalid"):
        run()
    assert "jira.zip" not in _out(tmp_path)


def test_cooldown_without_any_earlier_task(run, cooldown, server):
    server.last_task = [server.reply(204)]
    assert run() is None


def test_cooldown_and_a_busy_server_is_not_no_backup(run, cooldown, server):
    # A 5xx from lastTaskId used to mean "nothing to download" - a skipped backup, exit 0.
    server.last_task = [server.reply(503)]
    with pytest.raises(RuntimeError, match="503"):
        run()


def test_cooldown_and_a_short_hiccup(run, cooldown, server, tmp_path):
    server.last_task = [server.reply(200, b"10001"), server.reply(503), server.reply(200, b"10001")]
    assert run() == tmp_path / "out" / "jira.zip"


def test_cooldown_and_an_export_that_never_finishes(run, cooldown, server):
    server.progress = [server.state(status="InProgress", progress=74)]
    with pytest.raises(TimeoutError):
        run(poll_timeout=600)


def test_finished_task_without_a_file_counts_as_expired(run, cooldown, server, no_waiting):
    server.progress = [server.state(status="Success", message="", result="", progress=100)]
    assert run(poll_timeout=21600) is None
    assert sum(no_waiting) < 1800                      # not six hours


def test_cooldown_marker_disappears_with_the_next_backup(run, server, tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "jira_cooldown.txt").write_text("Cooldown active", encoding="utf-8")
    run()
    assert _out(tmp_path) == ["jira.zip"]


# ---- trigger ----

def test_error_500_although_the_export_started(run, server, tmp_path):
    # JRACLOUD-94107: runbackup answers 500, the export runs all the same.
    server.runbackup = [server.reply(500, b"Internal Server Error")]
    server.last_task = [server.reply(200, b"10001"), server.reply(200, b"10002")]
    assert run() == tmp_path / "out" / "jira.zip"
    assert server.calls.count("runbackup") == 1
    assert "taskId=10002" in next(r.path for r in server.site.seen if "getProgress" in r.path)


def test_error_500_and_no_new_export(run, server, tmp_path):
    server.runbackup = [server.reply(500, b"Internal Server Error")]
    with pytest.raises(Exception, match="500"):
        run()
    assert _out(tmp_path) == []                        # the old export is not passed off as new


def test_lost_answer_to_the_trigger(run, server, tmp_path):
    # Sent once only: a new task shows whether the export started.
    server.runbackup = [server.reply(200, b"lost", cut_after=0)]
    with pytest.raises(requests.RequestException):
        run()
    assert server.calls.count("runbackup") == 1 and _out(tmp_path) == []
    server.last_task = [server.reply(200, b"10001"), server.reply(200, b"10002")]
    assert run() == tmp_path / "out" / "jira.zip"
    assert server.calls.count("runbackup") == 2


def test_error_500_with_an_unknown_earlier_task(run, server):
    server.runbackup = [server.reply(500)]
    server.last_task = [server.reply(404), server.reply(200, b"10001")]
    with pytest.raises(Exception, match="500"):
        run()


def test_trigger_waits_when_told_to(run, server, no_waiting):
    server.runbackup = [server.reply(429, headers={"Retry-After": "90"}),
                        server.reply(200, b'{"taskId":"10002"}')]
    assert run() is not None
    assert 90 in no_waiting


@pytest.mark.parametrize("status,body", [(202, b""), (200, b"OK"), (200, b"[]"), (202, b"null")])
def test_trigger_answer_without_a_task_id(run, server, status, body):
    server.runbackup = [server.reply(status, body)]
    server.last_task = [server.reply(200, b"10001"), server.reply(200, b"10001"),
                        server.reply(200, b"10002")]
    assert run() is not None                           # waits for the new task to show up
    assert all("taskId=10002" in r.path for r in server.site.seen if "getProgress" in r.path)


def test_trigger_answer_without_any_new_task(run, server):
    server.runbackup = [server.reply(202)]
    with pytest.raises(RuntimeError, match="task"):
        run()


def test_trigger_answers_with_a_bare_id(run, server):
    server.runbackup = [server.reply(200, b"10002")]
    server.last_task = [server.reply(200, b"10001"), server.reply(200, b"10002")]
    assert run() is not None


@pytest.mark.parametrize("answer", [(200, LOGIN_PAGE), (401, b""),
                                    (403, b'{"error":"This feature is only accessible from '
                                          b'the UI."}')])
def test_trigger_without_a_session_asks_for_new_cookies(run, server, answer):
    server.runbackup = [server.reply(*answer)]
    with pytest.raises(SystemExit) as err:
        run()
    assert err.value.code == 2


def test_bad_name_template_is_found_before_the_trigger(run, server, tmp_path):
    # Found only at the download, it wasted the export and started the 48 h cooldown.
    confluence_export = tmp_path / "out" / "acme.zip"
    confluence_export.parent.mkdir()
    confluence_export.write_bytes(b"the Confluence export")
    for template in ("{prodct}-{date}", "{year}/{product}", "acme"):
        with pytest.raises(ValueError):
            run(name_template=template)
    assert server.calls == [] and confluence_export.read_bytes() == b"the Confluence export"


def test_trailing_slash_in_the_site(web, server, tmp_path, no_waiting):
    site = web(server)
    assert jira.run_backup(site.url + "/", COOKIES, tmp_path / "out")
    assert not any(r.path.startswith("//") for r in site.seen)


# ---- polling ----

def test_polling_survives_hiccups(run, server, no_waiting):
    busy = server.state(status="InProgress", progress=50)
    server.progress = [busy, server.reply(503), server.reply(502, LOGIN_PAGE),
                       server.reply(200, b"lost", cut_after=0),
                       server.reply(429, headers={"Retry-After": "120"}),
                       server.reply(200, b""), server.reply(200, b"null"), busy, server.done()]
    assert run() is not None
    assert 120 in no_waiting


def test_polling_gives_up_on_a_dead_server(run, server, no_waiting):
    server.progress = [server.reply(503)]
    with pytest.raises(Exception, match="503"):
        run(poll_timeout=21600)
    assert 300 <= sum(no_waiting) <= 3600


def test_polling_a_dead_server_ends_at_the_timeout(run, server, no_waiting):
    server.progress = [server.reply(503)]
    with pytest.raises(Exception, match="503"):
        run(poll_timeout=100)
    assert sum(no_waiting) <= 100


def test_polling_gives_up_on_unreadable_answers(run, server):
    server.progress = [server.reply(200, b"")]
    with pytest.raises(RuntimeError, match="non-JSON"):
        run(poll_timeout=21600)


@pytest.mark.parametrize("answer", [(401, b""), (403, b"nope"), (200, LOGIN_PAGE)])
def test_session_that_ends_while_polling(run, server, answer):
    server.progress = [server.state(status="InProgress", progress=5), server.reply(*answer)]
    with pytest.raises(SystemExit) as err:
        run()
    assert err.value.code == 2


def test_failed_export_ends_the_polling(run, server, no_waiting):
    server.progress = [server.state(status="Failed", description="Cloud Export task", progress=4,
                                    message="Exporting JIRA data")]
    with pytest.raises(RuntimeError, match="(?i)failed.*Exporting JIRA data"):
        run(poll_timeout=21600)
    assert sum(no_waiting) < 120


def test_finished_export_without_a_file_is_an_error(run, server):
    server.progress = [server.state(status="Success", result="", progress=100)]
    with pytest.raises(RuntimeError):
        run(poll_timeout=21600)


# ---- secrets ----

@pytest.mark.parametrize("endpoint", ["", "getProgress"])
def test_cookies_go_to_the_site_only(web, server, reply, tmp_path, no_waiting, endpoint):
    elsewhere = web(lambda r: reply(200, b'{"taskId":"1"}'))

    def redirecting(request):
        if endpoint not in request.path:
            return server(request)
        return reply(302, headers={"Location":
                                   f"http://localhost:{elsewhere.port}{request.path}"})
    site = web(redirecting)
    with pytest.raises(SystemExit) as err:             # not logged in there: exit 2
        jira.run_backup(site.url, COOKIES, tmp_path / "out")
    assert err.value.code == 2
    jira.test_connection(site.url, "tenant.session.token=SESSION; atlassian.xsrf.token=X")
    assert elsewhere.seen and site.seen
    assert not any("Cookie" in r.headers for r in elsewhere.seen)
    assert all("SESSION" in r.headers["Cookie"] for r in site.seen)


@pytest.mark.parametrize("trigger", [(200, b'{"taskId":"10002"}'), (412, b"limited")])
def test_nothing_secret_is_printed(run, server, capsys, trigger):
    server.runbackup = [server.reply(*trigger)]
    media = ("https://media.example.test/file/x/binary?token=eyJhbGciOi.eyJpc3MiOi.SIGNATURE"
             "&client=TENANT-UUID")
    server.progress = [server.done(mediaUrl=media, token="PLAINTOKEN")]
    run()
    shown = "".join(capsys.readouterr())
    assert "completion response" in shown and server.FILE_ID in shown
    for secret in ("SIGNATURE", "TENANT-UUID", "PLAINTOKEN", "SESSION.JWT", "XSRFVALUE"):
        assert secret not in shown


# ---- connection test ----

@pytest.mark.parametrize("answer,ok", [((200, b"10001"), True), ((204, b""), True),
                                       ((200, LOGIN_PAGE), False), ((403, b"no"), False),
                                       ((500, b""), False)])
def test_connection(web, server, answer, ok):
    server.last_task = [server.reply(*answer)]
    site = web(server)
    blob = "; ".join(f"{k}={v}" for k, v in COOKIES.items())
    assert jira.test_connection(site.url, blob)[0] is ok


# ---- python -m backup.jira ----

@pytest.fixture
def module(web, server, tmp_path, no_waiting, monkeypatch):
    """Run `python -m backup.jira` in-process; returns the exit code (0 for a plain return)."""
    site = web(server)
    monkeypatch.setenv("JIRA_COOKIES", "; ".join(f"{k}={v}" for k, v in COOKIES.items()))

    def call(*args):
        monkeypatch.setattr(sys, "argv", ["jira", "--site", site.url, "--out",
                                          str(tmp_path / "out"), *args])
        try:
            jira.main()
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 1
        return 0
    return call


def test_module_exit_codes(module, server):
    assert module() == 0
    server.runbackup = [server.reply(403, b"This feature is only accessible from the UI.")]
    assert module() == 2
    server.runbackup = [server.reply(412, b"limited")]
    assert module("--cooldown-action", "skip") == 3
    server.progress = [server.state(status="Failed")]
    assert module() == 1


@pytest.mark.parametrize("value", ["", "six hours"])
def test_module_with_an_unusable_poll_timeout(module, monkeypatch, value):
    # A cleared "POLL_TIMEOUT" build parameter used to end the stage with a traceback.
    monkeypatch.setenv("POLL_TIMEOUT", value)
    assert module() == 0


@pytest.mark.parametrize("value", ["", "Download-Existing"])
def test_module_with_a_blank_or_capitalised_cooldown_action(module, server, monkeypatch, value):
    monkeypatch.setenv("JIRA_COOLDOWN_ACTION", value)
    server.runbackup = [server.reply(412, b"limited")]
    assert module() == 0
