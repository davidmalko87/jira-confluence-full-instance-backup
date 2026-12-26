"""
Configuration: environment variables are the source of truth, optionally
hydrated from a .env file (real env always wins over .env).

The interactive menu can persist values back to .env (chmod 600). .env is
gitignored and must never be committed. No third-party deps — a small parser
handles .env so we don't pull in python-dotenv.

Author: David Malko. Version: see backup.__version__ (history: CHANGELOG.md).
"""
import os
import sys
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path

from . import naming, ui

# field name, env var, is_secret, default
SPEC = [
    ("site_jira",            "SITE_JIRA",                        False, ""),
    ("site_confluence",      "SITE_CONFLUENCE",                  False, ""),
    ("atl_email",            "ATL_EMAIL",                        False, ""),
    ("atl_token",            "ATL_TOKEN",                        True,  ""),
    ("jira_cookies",         "JIRA_COOKIES",                     True,  ""),
    ("archive_password",     "ARCHIVE_PASSWORD",                 True,  ""),
    ("product_name_template","PRODUCT_NAME_TEMPLATE",            False, naming.DEFAULT_PRODUCT_TEMPLATE),
    ("archive_name_template","ARCHIVE_NAME_TEMPLATE",            False, naming.DEFAULT_ARCHIVE_TEMPLATE),
    ("archive_compression",  "ARCHIVE_COMPRESSION",              False, "5"),
    ("archive_mode",         "ARCHIVE_MODE",                     False, "per-product"),
    ("backup_cron",          "BACKUP_CRON",                      False, "H 2 * * 4"),
    ("poll_timeout",         "POLL_TIMEOUT",                     False, "21600"),
    ("failure_policy",       "FAILURE_POLICY",                   False, "balanced"),
    ("jira_cooldown_action", "JIRA_COOLDOWN_ACTION",             False, "download-existing"),
    ("on_cooldown",          "ON_COOLDOWN",                      False, "default"),
    ("on_credentials",       "ON_CREDENTIALS",                   False, "default"),
    ("on_backup_error",      "ON_BACKUP_ERROR",                  False, "default"),
    ("on_no_backup",         "ON_NO_BACKUP",                     False, "default"),
    ("on_upload_failure",    "ON_UPLOAD_FAILURE",                False, "default"),
    ("python_bin",           "PYTHON_BIN",                       False, ""),
    ("jenkins_repo_url",     "JENKINS_REPO_URL",                 False, ""),
    ("jenkins_branch",       "JENKINS_BRANCH",                   False, ""),
    ("jenkins_repo_credentials_id", "JENKINS_REPO_CREDENTIALS_ID", False, ""),
    ("storage_provider",     "STORAGE_PROVIDER",                 False, "local"),
    ("storage_dest",         "STORAGE_DEST",                     False, ""),
    ("storage_layout",       "STORAGE_LAYOUT",                   False, "year-month"),
    ("gcp_credentials",      "GOOGLE_APPLICATION_CREDENTIALS",   False, ""),
    ("s3_endpoint_url",      "S3_ENDPOINT_URL",                  False, ""),
    ("aws_access_key_id",    "AWS_ACCESS_KEY_ID",                True,  ""),
    ("aws_secret_access_key","AWS_SECRET_ACCESS_KEY",            True,  ""),
    ("aws_default_region",   "AWS_DEFAULT_REGION",               False, ""),
    ("azure_conn",           "AZURE_STORAGE_CONNECTION_STRING",  True,  ""),
    ("notify_channels",      "NOTIFY_CHANNELS",                  False, ""),
    ("notify_webhook_url",   "NOTIFY_WEBHOOK_URL",               True,  ""),
    ("notify_subject_template", "NOTIFY_SUBJECT_TEMPLATE",       False, ""),
    ("notify_body_template",    "NOTIFY_BODY_TEMPLATE",          False, ""),
    ("smtp_host",            "SMTP_HOST",                        False, ""),
    ("smtp_port",            "SMTP_PORT",                        False, "587"),
    ("smtp_starttls",        "SMTP_STARTTLS",                    False, "true"),
    ("smtp_tls_verify",      "SMTP_TLS_VERIFY",                  False, "true"),
    ("smtp_user",            "SMTP_USER",                        False, ""),
    ("smtp_password",        "SMTP_PASSWORD",                    True,  ""),
    ("smtp_from",            "SMTP_FROM",                        False, ""),
    ("smtp_to",              "SMTP_TO",                          False, ""),
]
_ENV = {name: env for name, env, _, _ in SPEC}
_SECRET = {name for name, _, secret, _ in SPEC if secret}


@dataclass
class Config:
    site_jira: str = ""
    site_confluence: str = ""
    atl_email: str = ""
    atl_token: str = ""
    jira_cookies: str = ""
    archive_password: str = ""
    product_name_template: str = naming.DEFAULT_PRODUCT_TEMPLATE
    archive_name_template: str = naming.DEFAULT_ARCHIVE_TEMPLATE
    archive_compression: str = "5"
    archive_mode: str = "per-product"
    backup_cron: str = "H 2 * * 4"
    poll_timeout: str = "21600"
    failure_policy: str = "balanced"
    jira_cooldown_action: str = "download-existing"
    on_cooldown: str = "default"
    on_credentials: str = "default"
    on_backup_error: str = "default"
    on_no_backup: str = "default"
    on_upload_failure: str = "default"
    python_bin: str = ""
    jenkins_repo_url: str = ""
    jenkins_branch: str = ""
    jenkins_repo_credentials_id: str = ""
    storage_provider: str = "local"
    storage_dest: str = ""
    storage_layout: str = "year-month"
    gcp_credentials: str = ""
    s3_endpoint_url: str = ""
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    aws_default_region: str = ""
    azure_conn: str = ""
    notify_channels: str = ""
    notify_webhook_url: str = ""
    notify_subject_template: str = ""
    notify_body_template: str = ""
    smtp_host: str = ""
    smtp_port: str = "587"
    smtp_starttls: str = "true"
    smtp_tls_verify: str = "true"
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_to: str = ""
    # Where load() read from and save_env() writes to; not a setting itself.
    env_file: Path = field(default=Path(".env"), compare=False, repr=False)


def as_int(name: str, value: str | None, default: int, minimum: int = 1,
           maximum: int = sys.maxsize) -> int:
    """`value` of the setting `name` as a whole number; `default` if it is blank or unusable.

    A typo in a tunable must not stop a backup, so it only costs a warning.
    """
    text = (value or "").strip()
    if not text:
        return default
    try:
        number = int(text)
    except ValueError:
        number = minimum - 1
    if not minimum <= number <= maximum:
        ui.warn(f"{name}={text!r} is not usable - using {default}")
        return default
    return number


def env_int(name: str, default: int, minimum: int = 1, maximum: int = sys.maxsize) -> int:
    """The environment variable `name` as a whole number (see as_int)."""
    return as_int(name, os.environ.get(name), default, minimum, maximum)


def _env_lines(path: Path) -> list[str]:
    """The lines of an .env file; utf-8-sig also reads one with a byte order mark."""
    return path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []


def _env_key(line: str) -> str | None:
    """The key a line of an .env file sets, None for blanks and comments."""
    line = line.strip()
    if line.startswith("#") or "=" not in line:
        return None
    return line.partition("=")[0].strip() or None


def _env_value(raw: str) -> str:
    """The value behind the '=' of a line: without outer blanks and one pair of quotes."""
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
        val = val[1:-1]
    return val


def parse_env_file(path: Path) -> dict[str, str]:
    """Minimal KEY=VALUE .env parser. Ignores blanks/comments, strips quotes."""
    return {key: _env_value(line.partition("=")[2])
            for line in _env_lines(path) if (key := _env_key(line)) is not None}


def load(env_file: Path | None = None) -> Config:
    """Load .env (if present) into the process env without clobbering real env,
    then build a Config from the environment."""
    path = env_file or Path(".env")
    for key, val in parse_env_file(path).items():
        os.environ.setdefault(key, val)            # real env wins over .env
    values = {name: os.environ.get(env, default) for name, env, _, default in SPEC}
    return Config(**values, env_file=path)


def activate(cfg: Config) -> None:
    """Make the values in `cfg` those of the running process.

    The cloud SDKs, the mail sender and the cookie warning read os.environ, which
    load() filled at start-up: without this they keep using what was set before.
    """
    for name, env, _, _ in SPEC:
        val = getattr(cfg, name)
        if val:
            os.environ[env] = val
        else:
            os.environ.pop(env, None)


def save_env(cfg: Config, path: Path | None = None, *,
             only: Collection[str] | None = None) -> Path:
    """Write the config to the .env file it was loaded from (chmod 600).

    An existing file is updated in place: comments and keys that are not in SPEC
    stay as they are, and unchanged defaults are not added to it. `only` limits the
    update to some fields of Config.
    """
    path = path or cfg.env_file
    old = _env_lines(path)
    pending: dict[str, str] = {}
    defaults: dict[str, str] = {}
    for name, env, _, default in SPEC:
        val = getattr(cfg, name)
        if only is not None and name not in only:
            continue
        if val != "".join(val.splitlines()):
            ui.warn(f"{env} has a line break, which {path} cannot hold - not saved there")
            continue
        # Quoted where the parser would otherwise strip quotes or blanks off the value.
        pending[env] = val if _env_value(val) == val else f'"{val}"'
        defaults[env] = default

    written: list[str] = []
    done: set[str] = set()
    for line in old or ["# Written by Configure. Gitignored - never commit."]:
        key = _env_key(line)
        if key in done:
            continue                               # a second copy would win over ours
        if key in pending:
            done.add(key)
            line = f"{key}={pending.pop(key)}"
        written.append(line)
    written += [f"{key}={val}" for key, val in pending.items()
                if val and not (old and val == defaults[key])]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(written) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)                          # best-effort; no-op semantics on Windows
    except OSError:
        pass
    return path


def mask(value: str) -> str:
    if not value:
        return "(not set)"
    if len(value) < 20:             # five known characters are too much of a password
        return "***"
    return f"{value[:3]}...{value[-2:]} ({len(value)} chars)"


def display_rows(cfg: Config) -> list[tuple[str, str]]:
    """Key/value rows for showing config — secrets masked."""
    rows = []
    for name, env, secret, _ in SPEC:
        val = getattr(cfg, name)
        shown = mask(val) if secret else (val or "(not set)")
        rows.append((env, shown))
    return rows
