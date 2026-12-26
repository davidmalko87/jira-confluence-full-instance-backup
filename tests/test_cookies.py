"""Offline tests for backup.jira cookie handling — parse, validate, JWT expiry.

No secrets: JWTs here are synthetic (a base64url payload with a chosen `exp`,
dummy header/signature), never a real session token.
"""
import base64
import json
import time

import pytest

from backup import jira


def test_cookies_from_blob_basic():
    assert jira.cookies_from_blob("a=1; b=2;  c=3 ") == {"a": "1", "b": "2", "c": "3"}


def test_cookies_from_blob_value_with_equals():
    out = jira.cookies_from_blob("tenant.session.token=ab.cd=ef; x=1")
    assert out["tenant.session.token"] == "ab.cd=ef"
    assert out["x"] == "1"


def test_missing_cookies():
    assert jira.missing_cookies({"atlassian.xsrf.token": "z"}) == ["tenant.session.token"]
    full = {"tenant.session.token": "j", "atlassian.xsrf.token": "z"}
    assert jira.missing_cookies(full) == []


def test_extract_cookie_blob_from_curl():
    curl = (
        "curl 'https://acme.atlassian.net/rest/backup/1/export/runbackup' "
        "-H 'accept: application/json' "
        "-b 'tenant.session.token=jwt; atlassian.xsrf.token=xsrf' "
        "--compressed"
    )
    assert jira.extract_cookie_blob(curl) == "tenant.session.token=jwt; atlassian.xsrf.token=xsrf"


def test_extract_cookie_blob_from_header():
    header = "Cookie: tenant.session.token=jwt; atlassian.xsrf.token=xsrf;"
    assert jira.extract_cookie_blob(header) == "tenant.session.token=jwt; atlassian.xsrf.token=xsrf"


def test_extract_cookie_blob_passthrough():
    assert jira.extract_cookie_blob("a=1; b=2") == "a=1; b=2"


COOKIES = "ajs_id=%22x1%22; atlassian.xsrf.token=XS|RF_lin; tenant.session.token=AAA.BBB.CCC"

# Chrome/Edge "Copy as cURL (bash)": one option per line, backslash continuations.
CURL_BASH = f"""curl 'https://acme.atlassian.net/secure/admin/CloudExport.jspa' \\
  -H 'accept: text/html,application/xhtml+xml;q=0.9' \\
  -H 'accept-language: en-US,en;q=0.9' \\
  -b '{COOKIES}' \\
  -H 'priority: u=0, i' \\
  -H 'user-agent: Mozilla/5.0'"""

# The same as "Copy as cURL (cmd)": caret continuations, special characters get a caret.
CURL_CMD = """curl ^"https://acme.atlassian.net/secure/admin/CloudExport.jspa^" ^
  -H ^"accept: text/html,application/xhtml+xml;q=0.9^" ^
  -b ^"ajs_id=^%^22x1^%^22; atlassian.xsrf.token=XS^|RF_lin; tenant.session.token=AAA.BBB.CCC^" ^
  -H ^"user-agent: Mozilla/5.0^\""""


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("curl", [CURL_BASH, CURL_CMD])
def test_extract_cookie_blob_from_multiline_curl(curl, newline):
    assert jira.extract_cookie_blob(curl.replace("\n", newline)) == COOKIES


def test_extract_cookie_blob_from_firefox_curl():
    curl = CURL_BASH.replace("  -b '", "  -H 'Cookie: ")
    assert jira.extract_cookie_blob(curl) == COOKIES


def test_extract_cookie_blob_with_ansi_c_quoting():
    # bash format when a value holds ! or ' - Chrome then writes $'...'
    curl = ("curl 'https://acme.atlassian.net/' \\\n"
            "  -b $'a=it\\'s\\u0021; b=back\\\\slash' \\\n  -H 'x: y'")
    assert jira.extract_cookie_blob(curl) == "a=it's!; b=back\\slash"


@pytest.mark.parametrize("quoted", ['{^\\^"k^\\^":1}', '{^"^"k^"^":1}'])
def test_extract_cookie_blob_with_quotes_in_a_cmd_value(quoted):
    curl = f'curl ^"https://acme.atlassian.net/^" ^\n  -b ^"a={quoted}; b=2^" ^\n  -H ^"x: y^"'
    assert jira.extract_cookie_blob(curl) == 'a={"k":1}; b=2'


def test_extract_cookie_blob_keeps_carets_in_the_bash_format():
    curl = """curl 'https://acme.atlassian.net/' \\\n  -b 'a={"x^":"y^"}; b=2'"""
    assert jira.extract_cookie_blob(curl) == 'a={"x^":"y^"}; b=2'


@pytest.mark.parametrize("url", ['--url ^"https://acme.atlassian.net/^"',
                                 '-X ^"GET^" ^"https://acme.atlassian.net/^"'])
def test_extract_cookie_blob_when_options_come_first(url):
    assert jira.extract_cookie_blob(f'curl {url} ^\n  -b ^"a=^%^22; b=2^"') == "a=%22; b=2"


def test_extract_cookie_blob_from_a_header_block():
    block = 'accept: */*\ncookie: a="x y"; b=2\nuser-agent: Mozilla/5.0'
    assert jira.extract_cookie_blob(block) == 'a="x y"; b=2'


def test_extract_cookie_blob_joins_a_wrapped_blob():
    assert jira.cookies_from_blob(jira.extract_cookie_blob("a=1;\n  b=22\n22; c=3")) == {
        "a": "1", "b": "2222", "c": "3"}


def _jwt_with_exp(exp):
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


def test_session_token_days_left_future():
    cookies = {"tenant.session.token": _jwt_with_exp(time.time() + 10 * 86400)}
    days = jira.session_token_days_left(cookies)
    assert days is not None and 9.9 < days < 10.1


def test_session_token_days_left_expired():
    cookies = {"tenant.session.token": _jwt_with_exp(time.time() - 5 * 86400)}
    days = jira.session_token_days_left(cookies)
    assert days is not None and days < 0


def test_session_token_days_left_malformed():
    assert jira.session_token_days_left({"tenant.session.token": "not-a-jwt"}) is None
    assert jira.session_token_days_left({"tenant.session.token": "h.W10.s"}) is None     # "[]"
    assert jira.session_token_days_left({}) is None
