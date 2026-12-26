"""Offline tests for backup.config — .env parsing + env precedence.

config.load() mutates os.environ via setdefault, so an autouse fixture snapshots
and restores os.environ around each test to keep them isolated.
"""
import os
import re
from pathlib import Path

import pytest

from backup import config

ENV_EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"


@pytest.fixture(autouse=True)
def restore_env():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


def test_parse_env_file_handles_comments_blanks_quotes(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "\n".join([
            "# a comment",
            "",
            "SITE_JIRA=https://acme.atlassian.net",
            'ATL_EMAIL="quoted@example.com"',
            "ARCHIVE_PASSWORD='single quoted'",
            "  SPACED = value with spaces  ",
            "NOT_A_PAIR",
        ]),
        encoding="utf-8",
    )
    parsed = config.parse_env_file(env)
    assert parsed["SITE_JIRA"] == "https://acme.atlassian.net"
    assert parsed["ATL_EMAIL"] == "quoted@example.com"
    assert parsed["ARCHIVE_PASSWORD"] == "single quoted"
    assert parsed["SPACED"] == "value with spaces"
    assert "NOT_A_PAIR" not in parsed


def test_parse_env_file_missing_returns_empty(tmp_path):
    assert config.parse_env_file(tmp_path / "nope.env") == {}


def test_load_real_env_wins_over_dotenv(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("SITE_JIRA=https://from-dotenv.atlassian.net\n", encoding="utf-8")
    monkeypatch.setenv("SITE_JIRA", "https://from-real-env.atlassian.net")
    cfg = config.load(env_file=env)
    assert cfg.site_jira == "https://from-real-env.atlassian.net"


def test_load_reads_dotenv_when_env_absent(tmp_path, monkeypatch):
    monkeypatch.delenv("STORAGE_DEST", raising=False)
    env = tmp_path / ".env"
    env.write_text("STORAGE_DEST=my-bucket\n", encoding="utf-8")
    cfg = config.load(env_file=env)
    assert cfg.storage_dest == "my-bucket"


def test_load_defaults_when_unset(tmp_path, monkeypatch):
    for key in ("STORAGE_PROVIDER", "FAILURE_POLICY", "ARCHIVE_MODE", "JIRA_COOLDOWN_ACTION"):
        monkeypatch.delenv(key, raising=False)
    cfg = config.load(env_file=tmp_path / "absent.env")
    assert cfg.storage_provider == "local"
    assert cfg.failure_policy == "balanced"
    assert cfg.archive_mode == "per-product"
    assert cfg.jira_cooldown_action == "download-existing"


# ---- saving ----

HAND_WRITTEN = """\
# my notes, keep them
SITE_JIRA=https://acme.example.test
MIN_FREE_DISK_MB=2000

STORAGE_PREFIX=team/backups
# JIRA_COOKIES=example
JIRA_COOKIES=tenant.session.token=OLD; atlassian.xsrf.token=OLD
BACKUP_DOWNLOAD_MAX_ATTEMPTS=12
"""


def test_save_keeps_comments_and_unknown_keys(tmp_path):
    env = tmp_path / "prod.env"
    env.write_text(HAND_WRITTEN, encoding="utf-8")
    cfg = config.load(env)
    cfg.jira_cookies = "tenant.session.token=NEW; atlassian.xsrf.token=NEW"
    cfg.archive_password = "pw"
    assert config.save_env(cfg) == env                     # back to where it came from
    lines = env.read_text(encoding="utf-8").splitlines()
    assert lines == [*HAND_WRITTEN.replace("OLD", "NEW").splitlines(), "ARCHIVE_PASSWORD=pw"]
    assert not (tmp_path / ".env").exists()


def test_new_file_lists_the_defaults_too(tmp_path):
    cfg = config.load(tmp_path / "new.env")
    cfg.site_jira = "https://acme.example.test"
    saved = config.parse_env_file(config.save_env(cfg))
    assert saved["SITE_JIRA"] == cfg.site_jira and saved["POLL_TIMEOUT"] == "21600"
    assert config.load(tmp_path / "new.env") == cfg


def test_save_creates_the_folder(tmp_path):
    # "--configure --env-file etc/prod.env" failed at the very end, after all the questions.
    cfg = config.load(tmp_path / "etc" / "backup" / "prod.env")
    cfg.site_jira = "https://acme.example.test"
    assert config.parse_env_file(config.save_env(cfg))["SITE_JIRA"] == cfg.site_jira


def test_save_one_field_leaves_the_rest_alone(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(HAND_WRITTEN, encoding="utf-8")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "from-the-shell")
    cfg = config.load()
    cfg.jira_cookies = "tenant.session.token=NEW; atlassian.xsrf.token=NEW"
    config.save_env(cfg, only=("jira_cookies",))
    assert env.read_text(encoding="utf-8") == HAND_WRITTEN.replace("OLD", "NEW")


@pytest.mark.parametrize("value", ['"Tr0ub4dor"', "'s3cret'", " lead", "trail ", "plain", '"',
                                   "''", "a=b#c", '"half', "\\back\\", "\u00fcml\u00e4ut"])
def test_saved_values_read_back_the_same(tmp_path, value):
    cfg = config.load(tmp_path / "rt.env")
    cfg.archive_password = value
    path = config.save_env(cfg)
    assert config.parse_env_file(path)["ARCHIVE_PASSWORD"] == value
    config.save_env(cfg)                                   # and again, now in place
    assert config.parse_env_file(path)["ARCHIVE_PASSWORD"] == value


def test_save_replaces_every_copy_of_a_key(tmp_path):
    env = tmp_path / ".env"
    env.write_text("ATL_TOKEN=one\nATL_TOKEN=two\n", encoding="utf-8")
    cfg = config.load()
    cfg.atl_token = "three"
    config.save_env(cfg)
    assert config.parse_env_file(env)["ATL_TOKEN"] == "three"


def test_cleared_value_stays_cleared(tmp_path):
    env = tmp_path / ".env"
    env.write_text("NOTIFY_CHANNELS=slack\n", encoding="utf-8")
    cfg = config.load()
    cfg.notify_channels = ""
    config.save_env(cfg)
    assert not config.parse_env_file(env).get("NOTIFY_CHANNELS")


@pytest.mark.parametrize("value", ["line 1\nATL_TOKEN=line 2", "line 1\n"])
def test_value_with_a_line_break_is_not_saved(tmp_path, monkeypatch, capsys, value):
    # .env has one line per key: the rest would be lost, or read as another setting.
    monkeypatch.setenv("NOTIFY_BODY_TEMPLATE", value)
    cfg = config.load(tmp_path / "new.env")
    saved = config.parse_env_file(config.save_env(cfg))
    assert "ATL_TOKEN" not in saved and "NOTIFY_BODY_TEMPLATE" not in saved
    assert "NOTIFY_BODY_TEMPLATE" in capsys.readouterr().out


def test_env_file_with_a_byte_order_mark(tmp_path):
    # Windows PowerShell 5.1 and Notepad write one; it used to hide the first key.
    env = tmp_path / ".env"
    env.write_bytes(b"\xef\xbb\xbfSITE_JIRA=https://acme.example.test\n")
    assert config.parse_env_file(env) == {"SITE_JIRA": "https://acme.example.test"}


def test_activate_sets_and_clears_the_process_environment(monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "old.example.test")
    monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://old.example.test")
    cfg = config.load()
    cfg.smtp_host, cfg.notify_webhook_url = "new.example.test", ""
    config.activate(cfg)
    assert os.environ["SMTP_HOST"] == "new.example.test"
    assert "NOTIFY_WEBHOOK_URL" not in os.environ


# ---- numbers ----

@pytest.mark.parametrize("value,expected", [("900", 900), (" 900 ", 900), ("", 21600),
                                            (None, 21600), ("6h", 21600), ("0", 21600),
                                            ("-1", 21600)])
def test_as_int(value, expected):
    assert config.as_int("POLL_TIMEOUT", value, 21600) == expected


# ---- showing ----

@pytest.mark.parametrize("secret", ["Passw0rd", "correct-horse", "x" * 15])
def test_short_secrets_are_masked_completely(secret):
    # First 3 + last 2 characters gave away most of an eight-character password.
    assert config.mask(secret) == "***"


def test_long_secrets_stay_recognisable():
    assert config.mask("ATATT3x" + "y" * 100 + "9Z") == "ATA...9Z (109 chars)"


# ---- .env.example ----

def test_env_example_lists_every_setting():
    listed = set(re.findall(r"^(?:# )?([A-Z][A-Z0-9_]+)=", ENV_EXAMPLE.read_text(encoding="utf-8"),
                            re.MULTILINE))
    assert [env for _, env, _, _ in config.SPEC if env not in listed] == []


def test_env_example_has_no_comment_behind_a_value():
    # The parser takes the whole rest of the line: "8   # attempts" would not be a number.
    lines = re.findall(r"^(?:# )?[A-Z][A-Z0-9_]+=.*", ENV_EXAMPLE.read_text(encoding="utf-8"),
                       re.MULTILINE)
    assert [line for line in lines if re.search(r"\s#", line)] == []
