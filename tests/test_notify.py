"""
Offline tests for backup.notify — payloads, retries, mail over TLS, and no secrets in errors.

Webhooks go to a server on localhost; SMTP is a stand-in that records how it was used.
"""
import base64
import json
import ssl
import sys
import time

import pytest

from backup import notify

SECRET_PATH = "/services/T00000000/B00000000/SECRETTOKEN123"
SECRETS = ("SECRETTOKEN123", "T00000000", "QUERYSECRET")


@pytest.fixture
def report(tmp_path):
    """A report about one archive."""
    (tmp_path / "archive").mkdir()
    (tmp_path / "archive" / "jira-2026-12-25.7z").write_bytes(b"x" * 1024 * 1024)
    return notify.build_report("success", tmp_path / "archive", "https://ci.example.test/1")


# ---- webhooks ----

@pytest.mark.parametrize("channel,part", [
    ("slack", "text"), ("discord", "embeds"), ("teams", "sections"),
    ("google-chat", "cardsV2"), ("webhook", "archives"),
])
def test_every_webhook_channel_posts_its_format(web, reply, report, channel, part):
    site = web(lambda r: reply(204))
    assert notify.dispatch([channel], report, site.url + SECRET_PATH) == 0
    payload = json.loads(site.seen[0].body)
    assert part in payload and "jira-2026-12-25.7z" in json.dumps(payload)


def test_busy_webhook_gets_another_try(web, reply, report, no_waiting):
    answers = [reply(429, headers={"Retry-After": "7"}), reply(503), reply(202)]
    site = web(lambda r: answers.pop(0))
    assert notify.dispatch(["slack"], report, site.url) == 0
    assert len(site.seen) == 3 and no_waiting[0] == 7


def test_dead_webhook_fails_after_a_bounded_time(web, reply, report, no_waiting, capsys):
    site = web(lambda r: reply(429, headers={"Retry-After": "86400"}))
    assert notify.dispatch(["slack"], report, site.url) == 1
    assert len(site.seen) == 3 and sum(no_waiting) <= 60


def test_refused_payload_is_not_repeated(web, reply, report):
    site = web(lambda r: reply(400, b"invalid_payload"))
    assert notify.dispatch(["slack"], report, site.url) == 1
    assert len(site.seen) == 1


def test_failing_channel_does_not_stop_the_next(web, reply, report):
    site = web(lambda r: reply(404) if b"embeds" in r.body else reply(200))
    assert notify.dispatch(["discord", "slack"], report, site.url) == 1
    assert len(site.seen) == 2


def test_webhook_url_is_not_in_a_connection_error(report, monkeypatch, capsys, no_waiting):
    # requests puts the path into its message, and for a chat webhook that is the password.
    url = f"http://127.0.0.1:9{SECRET_PATH}?key=QUERYSECRET"
    monkeypatch.setattr(notify, "WEBHOOK_ATTEMPTS", 1)
    assert notify.dispatch(["slack"], report, url) == 1
    shown = "".join(capsys.readouterr())
    assert "slack failed" in shown and "127.0.0.1" in shown
    assert not [s for s in SECRETS if s in shown]


def test_webhook_url_is_not_in_an_echoing_error_page(web, reply, report, capsys):
    site = web(lambda r: reply(404, f"The requested URL {r.path} was not found".encode()))
    notify.dispatch(["slack"], report, f"{site.url}{SECRET_PATH}?key=QUERYSECRET")
    shown = "".join(capsys.readouterr())
    assert "404" in shown and "was not found" in shown
    assert not [s for s in SECRETS if s in shown]


def test_webhook_url_without_scheme(report, capsys):
    notify.dispatch(["slack"], report, f"hooks.example.test{SECRET_PATH}")
    shown = "".join(capsys.readouterr())
    assert "slack failed" in shown and not [s for s in SECRETS if s in shown]


def test_missing_webhook_url_counts_as_failure(report):
    assert notify.dispatch(["slack", "webhook"], report, "") == 2


# ---- mail ----

@pytest.fixture
def mail(monkeypatch):
    """Stand-ins for smtplib; returns the record of what send_email did."""
    seen = {}

    class Server:
        def __init__(self, host, port, timeout=None, context=None):
            seen.update(kind=type(self).__name__, host=host, port=port, context=context)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def starttls(self, *, context=None):
            seen.update(starttls=True, context=context)

        def login(self, user, password):
            seen["login"] = (user, password)

        def send_message(self, message):
            seen["message"] = message
    monkeypatch.setattr("smtplib.SMTP", type("SMTP", (Server,), {}))
    monkeypatch.setattr("smtplib.SMTP_SSL", type("SMTP_SSL", (Server,), {}))
    for name, value in (("SMTP_HOST", "smtp.example.test"), ("SMTP_FROM", "a@example.test"),
                        ("SMTP_TO", "b@example.test"), ("SMTP_USER", "a@example.test"),
                        ("SMTP_PASSWORD", "MAILPASSWORD")):
        monkeypatch.setenv(name, value)
    return seen


@pytest.mark.parametrize("port,kind", [("587", "SMTP"), ("465", "SMTP_SSL"), ("", "SMTP")])
def test_mail_checks_the_server_certificate(mail, report, monkeypatch, port, kind):
    # Without a context smtplib accepts any certificate - and gets sent the password.
    monkeypatch.setenv("SMTP_PORT", port)
    assert notify.dispatch(["email"], report, "") == 0
    assert mail["kind"] == kind and mail["port"] == int(port or 587)
    assert mail["context"].verify_mode == ssl.CERT_REQUIRED and mail["context"].check_hostname
    assert mail["login"] == ("a@example.test", "MAILPASSWORD")


@pytest.mark.parametrize("port", ["587", "465"])
def test_mail_to_a_relay_with_a_self_signed_certificate(mail, report, monkeypatch, port):
    monkeypatch.setenv("SMTP_PORT", port)
    monkeypatch.setenv("SMTP_TLS_VERIFY", "False")
    assert notify.dispatch(["email"], report, "") == 0
    assert mail["context"].verify_mode == ssl.CERT_NONE and not mail["context"].check_hostname


@pytest.mark.parametrize("value", ["", "true", "no", "0"])
def test_only_false_turns_the_check_off(mail, report, monkeypatch, value):
    monkeypatch.setenv("SMTP_TLS_VERIFY", value)
    notify.dispatch(["email"], report, "")
    assert mail["context"].verify_mode == ssl.CERT_REQUIRED


def test_mail_without_starttls(mail, report, monkeypatch):
    monkeypatch.setenv("SMTP_PORT", "25")
    monkeypatch.setenv("SMTP_STARTTLS", "false")
    assert notify.dispatch(["email"], report, "") == 0
    assert "starttls" not in mail and mail["port"] == 25


def test_untrusted_certificate_names_the_setting(mail, report, monkeypatch, capsys):
    def untrusted(self, *, context=None):
        raise ssl.SSLCertVerificationError(1, "certificate verify failed: self-signed certificate")
    monkeypatch.setattr("smtplib.SMTP.starttls", untrusted)
    assert notify.dispatch(["email"], report, "") == 1
    shown = capsys.readouterr().err
    assert "SMTP_TLS_VERIFY=false" in shown and "self-signed" in shown
    assert "login" not in mail


# ---- report ----

@pytest.mark.parametrize("days,warned", [(-1, True), (3, True), (20, False)])
def test_report_warns_about_the_session_cookie(tmp_path, monkeypatch, days, warned):
    payload = base64.urlsafe_b64encode(
        json.dumps({"exp": time.time() + days * 86400}).encode()).decode().rstrip("=")
    monkeypatch.setenv("JIRA_COOKIES", f"tenant.session.token=h.{payload}.s")
    assert bool(notify.build_report("success", tmp_path, "").warnings) is warned


def test_templates_shape_subject_and_body(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTIFY_SUBJECT_TEMPLATE", "Backup {status}")
    monkeypatch.setenv("NOTIFY_BODY_TEMPLATE", "{count} file(s) {build_url}")
    report = notify.build_report("failure", tmp_path, "https://ci.example.test/1")
    assert report.subject() == "Backup failure"
    assert report.body() == "0 file(s) https://ci.example.test/1"


def test_module_exits_non_zero_when_a_channel_fails(web, reply, tmp_path, monkeypatch):
    site = web(lambda r: reply(400))
    monkeypatch.setattr(sys, "argv", ["notify", "--channels", "slack", "--status", "failure",
                                      "--webhook-url", site.url])
    with pytest.raises(SystemExit) as err:
        notify.main()
    assert err.value.code not in (0, None)
