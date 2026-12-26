"""
Offline tests for backup.confluence — trigger, poll, download and exit codes.

A small fake of the OBM endpoints runs on localhost, with the answers known from
public reports (a 406 that carries the frequency limit, empty progress bodies).
"""
import sys

import pytest
import requests

from backup import confluence


@pytest.fixture
def server(fake_confluence):
    return fake_confluence


@pytest.fixture
def run(web, server, tmp_path, no_waiting):
    """run(**kwargs) -> confluence.run_backup against the fake site."""
    site = web(server)
    server.site = site

    def call(path="/wiki", **kwargs):
        kwargs.setdefault("name_template", "{product}")
        return confluence.run_backup(site.url + path, "a@example.test", "TOKENVALUE",
                                     tmp_path / "out", **kwargs)
    return call


@pytest.mark.parametrize("path", ["/wiki", "/wiki/", "", "/"])
def test_full_flow_for_every_spelling_of_the_site(run, server, tmp_path, path):
    # Test connections accepted a site without /wiki; the backup then got a 404.
    assert run(path) == tmp_path / "out" / "confluence.zip"
    assert (tmp_path / "out" / "confluence.zip").read_bytes() == server.export


def test_frequency_limit_is_named(run, server, capsys):
    # OBM answers 406 with this text when it did NOT start a new backup.
    server.runbackup = [server.reply(
        406, b"Backup frequency is limited. You can not make another backup right now. "
             b"Approximate time till next allowed backup: 22h 5m")]
    assert run() is not None
    shown = capsys.readouterr().out
    assert "22h 5m" in shown and "(existing)" in shown
    assert "started anyway" not in shown


def test_other_406_still_means_started(run, server, capsys):
    server.runbackup = [server.reply(406, b"")]
    assert run() is not None
    shown = capsys.readouterr().out
    assert "started anyway" in shown and "(existing)" not in shown


def test_download_that_is_no_export_is_refused(run, server, tmp_path):
    server.export = b"<!DOCTYPE html><html>Log in to continue</html>"
    with pytest.raises(RuntimeError, match="invalid"):
        run()
    assert [p.name for p in (tmp_path / "out").iterdir()] == ["confluence.zip.invalid"]


def test_name_that_can_be_the_jira_export_is_refused(run, server, tmp_path):
    # Jenkins runs one module after the other into the same folder.
    jira_export = tmp_path / "out" / "acme.zip"
    jira_export.parent.mkdir()
    jira_export.write_bytes(b"the Jira export")
    with pytest.raises(ValueError, match="{product}"):
        run(name_template="acme")
    assert server.calls == [] and jira_export.read_bytes() == b"the Jira export"
    for _ in range(2):                                  # its own file may be replaced
        assert run(name_template="{product}")


@pytest.mark.parametrize("status,cut_after", [(500, None), (503, None), (200, 0)])
def test_trigger_is_sent_only_once(run, server, status, cut_after):
    # After an error or a lost answer the backup may be running all the same.
    server.runbackup = [server.reply(status, b"{}", cut_after=cut_after)]
    with pytest.raises(requests.RequestException):
        run()
    assert server.calls == ["/wiki/rest/obm/1.0/runbackup"]


def test_trigger_waits_when_told_to(run, server, no_waiting):
    server.runbackup = [server.reply(429, headers={"Retry-After": "90"}), server.reply(202)]
    assert run() is not None
    assert 90 in no_waiting


def test_polling_survives_hiccups(run, server, no_waiting):
    busy = server.state(currentStatus="PROCESSING", alternativePercentage="0", size=0)
    server.progress = [server.reply(200, b""), busy, server.reply(503), server.reply(502),
                       server.reply(200, b"lost", cut_after=0),
                       server.reply(429, headers={"Retry-After": "120"}),
                       server.reply(200, b"null"), busy, server.done()]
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


def test_polling_copes_with_a_null_size(run, server):
    server.progress = [server.state(fileName="abc123", size=None, currentStatus="PROCESSING"),
                       server.done(size=None)]
    assert run() is not None


@pytest.mark.parametrize("extra", [{}, {"fileName": "abc123", "size": 10}])
def test_failed_backup_ends_the_polling(run, server, no_waiting, extra):
    server.progress = [server.state(currentStatus="Backup failed: disk quota", **extra)]
    with pytest.raises(RuntimeError, match="disk quota"):
        run(poll_timeout=21600)
    assert sum(no_waiting) < 120


@pytest.mark.parametrize("answer,ok,says", [
    ((200, b'{"type":"known","publicName":"Backup Bot"}'), True, "Backup Bot"),
    ((200, b'{"type":"anonymous","displayName":"Anonymous"}'), False, "anonymous"),
    ((200, b"<!DOCTYPE html><html>Log in</html>"), False, "web page"),
    ((401, b""), False, "401"), ((503, b""), False, "503"),
])
def test_connection_accepts_only_a_logged_in_user(web, reply, answer, ok, says):
    # A rejected token can be served as "Anonymous" or end on a login page, both HTTP 200.
    site = web(lambda r: reply(*answer))
    result = confluence.test_connection(f"{site.url}/wiki", "a@example.test", "TOKENVALUE")
    assert result[0] is ok and says in result[1]


def test_rejected_token_exits_2(run, server):
    server.runbackup = [server.reply(401, b"<html>" + b"x" * 5000)]
    with pytest.raises(SystemExit) as err:
        run()
    assert err.value.code == 2


def test_bad_name_template_is_found_before_the_trigger(run, server):
    with pytest.raises(ValueError):
        run(name_template="{prodct}-{date}")
    assert server.calls == []


def test_module_exit_codes(web, server, tmp_path, no_waiting, monkeypatch):
    site = web(server)
    monkeypatch.setenv("ATL_EMAIL", "a@example.test")
    monkeypatch.setenv("ATL_TOKEN", "TOKENVALUE")
    monkeypatch.setenv("POLL_TIMEOUT", "")               # a cleared build parameter
    monkeypatch.setattr(sys, "argv", ["confluence", "--site", f"{site.url}/wiki",
                                      "--out", str(tmp_path / "out")])
    confluence.main()
    server.progress = [server.state(currentStatus="Backup failed")]
    with pytest.raises(SystemExit) as err:
        confluence.main()
    assert err.value.code not in (0, 2, None)
    server.runbackup = [server.reply(403)]
    with pytest.raises(SystemExit) as err:
        confluence.main()
    assert err.value.code == 2
