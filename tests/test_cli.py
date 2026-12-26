"""
Offline tests for backup.cli — flags, exit codes and what a run leaves behind.

Complete runs go against a fake Jira + Confluence on localhost, with local storage
and a local webhook, so they show what an unattended run ships and reports.
"""
import json
import os
import re
import shlex
from pathlib import Path

import pytest

from backup import archive, cli, config, confluence, jira, manifest, ui, upload

REPO = Path(__file__).resolve().parents[1]
COOKIES = "atlassian.xsrf.token=XSRFVALUE; tenant.session.token=SESSION.JWT.VALUE"


def _exit_code(argv):
    """The process exit code of a command line, usage errors included."""
    try:
        return cli.main(argv)
    except SystemExit as exc:
        return exc.code


@pytest.fixture
def steps(monkeypatch):
    """Replace every action by a recorder; returns the list of what ran."""
    ran = []

    def record(name, result):
        def step(*args, **kwargs):
            ran.append((name, args, kwargs))
            return result
        monkeypatch.setattr(cli, name, step)
    for name, result in (("do_backup", []), ("do_archive", []), ("do_upload", None),
                         ("do_notify", None), ("do_cleanup", None), ("do_validate", True),
                         ("do_show", None), ("do_test", True), ("do_configure", None),
                         ("do_export_jenkins", None), ("do_refresh_cookies", True),
                         ("menu", None)):
        record(name, result)
    return ran


# ---- flags ----

@pytest.mark.parametrize("argv", [
    "--all --cleanup --keep-days 28", "--all --show-config", "--all --validate",
    "--backup jira --cleanup", "--archive --upload --test-connection", "--notify --validate",
    "--show-config --test-connection", "--validate --cleanup",
])
def test_flags_that_were_dropped_are_refused(steps, argv, capsys):
    # A nightly "--all --cleanup" only cleaned up: no backup, exit 0.
    assert _exit_code(argv.split()) == 2
    assert steps == []
    assert "cannot be combined" in capsys.readouterr().err


@pytest.mark.parametrize("value,products", [
    ("jira", ["jira"]), ("Jira", ["jira"]), ("CONFLUENCE, jira", ["jira", "confluence"]),
    ("all", ["jira", "confluence"]), ("All,jira", ["jira", "confluence"]),
])
def test_backup_names_in_any_case(steps, value, products):
    assert _exit_code(["--backup", value]) == 0
    assert [args[1] for name, args, _ in steps] == [products]


@pytest.mark.parametrize("value", ["jra", "jira,conflunce", "", ","])
def test_unknown_backup_names_are_refused(steps, value):
    # "--backup jra --notify" reported success without having backed up anything.
    assert _exit_code(["--backup", value, "--notify"]) == 2
    assert steps == []


def test_steps_still_combine(steps):
    assert _exit_code("--backup jira,confluence --archive --upload --notify".split()) == 0
    assert [name for name, _, _ in steps] == ["do_backup", "do_archive", "do_upload", "do_notify"]


@pytest.mark.parametrize("extra", ["--notify", "--archive --upload", "--backup all"])
def test_all_with_a_redundant_step_keeps_working(steps, extra, capsys):
    assert _exit_code(["--all", *extra.split()]) == 0
    assert [name for name, _, _ in steps] == ["do_backup", "do_archive", "do_upload", "do_notify"]
    assert "WARN" not in capsys.readouterr().out


def test_all_says_when_it_ignores_backup(steps, capsys):
    assert _exit_code(["--all", "--backup", "jira"]) == 0
    assert steps[0][1][1] == ["jira", "confluence"]
    assert "--backup is ignored" in capsys.readouterr().out


def test_negative_keep_days_is_refused(tmp_path):
    # -1 days made every archive "old" and deleted them all.
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "manifest.json").write_text("{}", encoding="utf-8")
    assert _exit_code(["--cleanup", "--keep-days", "-1"]) == 2
    assert (arc / "manifest.json").exists()


@pytest.mark.parametrize("flag", ["--configure", "--refresh-cookies", "--export-jenkins",
                                  "--test-connection"])
def test_dry_run_is_refused_where_it_does_not_exist(steps, flag):
    assert _exit_code([flag, "--dry-run"]) == 2
    assert steps == []


@pytest.mark.parametrize("argv", [
    "--dry-run", "--skip-existing", "--download-existing", "--no-encrypt", "--keep-days 28",
    "--keep-days 0", "--build-url https://ci.example.test/7", "--dry-run --keep-days 365",
    "--dry-run --skip-existing", "--dry-run --download-existing", "--dry-run --no-encrypt",
    "--dry-run --build-url https://ci.example.test/7",
])
def test_modifiers_the_menu_ignores_are_refused(steps, argv, capsys):
    # "--dry-run" alone opened the menu, where Cleanup deleted files and Backup was a real one.
    assert _exit_code(argv.split()) == 2
    assert steps == []
    message, example = capsys.readouterr().err.splitlines()[-1].split("e.g. ")
    given = [word for word in argv.split() if word.startswith("--")]
    assert all(flag in message for flag in given)
    # Whoever copies the example must not lose the preview or another number of days.
    assert all(flag in example.split() for flag in given)
    assert "--keep-days" not in given or argv.split()[-1] in example.split()
    assert _exit_code(example.split()) == 0 and steps[0][0] != "menu"     # the advice works


def test_the_menu_opens_only_with_modifiers_it_uses(steps):
    # A new modifier has to be handed to the menu or be refused without an action flag.
    opened = set()
    for name, default in vars(cli.build_parser().parse_args([])).items():
        flag = f"--{name.replace('_', '-')}"
        steps.clear()
        _exit_code([flag] if default is False else [flag, "1"])
        if [step for step, _, _ in steps] == ["menu"]:
            opened.add(flag)
    assert opened == {"--out", "--archive-dir", "--env-file", "--compression"}


def test_menu_gets_the_modifiers_it_uses(steps):
    assert _exit_code("--out o --archive-dir a --env-file x.env --compression 9".split()) == 0
    [(step, (cfg, out, arc), _)] = steps
    assert (step, out, arc) == ("menu", Path("o"), Path("a"))
    assert (cfg.env_file, cfg.archive_compression) == (Path("x.env"), "9")


def test_missing_env_file_is_mentioned(steps, capsys):
    assert _exit_code(["--show-config", "--env-file", "nope.env"]) == 0
    assert "nope.env does not exist" in capsys.readouterr().out


def test_every_documented_command_line_is_accepted(steps):
    text = "".join((REPO / name).read_text(encoding="utf-8") for name in
                   ("README.md", "docs/JENKINS_SETUP.md", "docs/TROUBLESHOOTING.md"))
    lines = {m.strip() for m in re.findall(
        r"(?:jira-confluence-backup|python main\.py)((?: +--[\w-]+(?: (?!-)[\w./,-]+)?)+)", text)}
    lines = {line for line in lines if "--help" not in line}
    assert len(lines) > 10
    for line in lines:
        assert _exit_code(shlex.split(line)) == 0, line


# ---- dry run ----

def test_dry_run_leaves_no_trace(tmp_path, capsys):
    before = set(tmp_path.rglob("*"))
    (tmp_path / ".env").write_text("STORAGE_DEST=./backups\nNOTIFY_CHANNELS=slack\n",
                                   encoding="utf-8")
    assert _exit_code(["--all", "--dry-run"]) == 0
    assert {p for p in tmp_path.rglob("*") if p.name != ".env"} == before


def test_cleanup_dry_run_deletes_nothing(tmp_path, make_export, capsys):
    out, arc = tmp_path / "out", tmp_path / "archive"
    out.mkdir()
    (out / "jira-2026-12-24.zip").write_bytes(make_export("jira"))
    archive.run_archive(out, arc, level=0)
    (arc / "orphan-2026-12-01.7z").write_bytes(b"half an archive")
    before = sorted(tmp_path.rglob("*"))
    assert _exit_code(["--cleanup", "--dry-run"]) == 0
    assert sorted(tmp_path.rglob("*")) == before
    shown = capsys.readouterr().out
    assert "[DRY] would remove" in shown and "Cleaned" not in shown
    assert _exit_code(["--cleanup"]) == 0
    assert sorted(p.name for p in tmp_path.rglob("*") if p.is_file()) == [
        "jira-2026-12-24.7z", "jira-2026-12-24.manifest.json"]


# ---- backup options ----

@pytest.mark.parametrize("value,seconds", [("900", 900), ("", 21600), ("six hours", 21600)])
def test_poll_timeout_reaches_both_products(tmp_path, monkeypatch, value, seconds):
    seen = {}
    monkeypatch.setattr(jira, "run_backup", lambda *a, **k: seen.update(jira=k["poll_timeout"]))
    monkeypatch.setattr(confluence, "run_backup",
                        lambda *a, **k: seen.update(confluence=k["poll_timeout"]))
    cfg = config.Config(site_jira="https://acme.example.test", jira_cookies=COOKIES,
                        atl_email="a@example.test", atl_token="t", poll_timeout=value)
    assert cli.do_backup(cfg, ["jira", "confluence"], tmp_path / "out", tmp_path / "archive") == []
    assert seen == {"jira": seconds, "confluence": seconds}


def test_product_that_exits_is_explained(tmp_path, monkeypatch, capsys):
    def rejected(*args, **kwargs):
        raise SystemExit(2)
    monkeypatch.setattr(jira, "run_backup", rejected)
    cfg = config.Config(site_jira="https://acme.example.test", jira_cookies=COOKIES)
    assert cli.do_backup(cfg, ["jira"], tmp_path / "out", tmp_path / "archive") == ["jira"]
    assert "exit code 2" in capsys.readouterr().err          # it used to say just "failed: 2"


# ---- complete runs ----

@pytest.fixture
def cloud(web, reply, fake_jira, fake_confluence, tmp_path, no_waiting):
    """A site with both products, a webhook and local storage; run(argv) -> exit code."""
    hooks = []

    def handler(request):
        if request.path.startswith("/hook"):
            hooks.append(json.loads(request.body))
            return reply(200, b"{}")
        return (fake_confluence if request.path.startswith("/wiki") else fake_jira)(request)
    site = web(handler)
    (tmp_path / ".env").write_text(
        f"SITE_JIRA={site.url}\nSITE_CONFLUENCE={site.url}/wiki\n"
        f"ATL_EMAIL=admin@example.test\nATL_TOKEN=TOKENVALUE\nJIRA_COOKIES={COOKIES}\n"
        "STORAGE_PROVIDER=local\nSTORAGE_DEST=./store\nSTORAGE_LAYOUT=flat\n"
        f"NOTIFY_CHANNELS=webhook\nNOTIFY_WEBHOOK_URL={site.url}/hook\n"
        "PRODUCT_NAME_TEMPLATE={product}\n", encoding="utf-8")

    class Cloud:
        jira, confluence, notified = fake_jira, fake_confluence, hooks

        @staticmethod
        def stored():
            store = tmp_path / "store"
            return sorted(p.name for p in store.rglob("*")) if store.exists() else []
    return Cloud


def test_full_run(cloud, tmp_path):
    assert _exit_code(["--all"]) == 0
    assert cloud.stored() == ["confluence.7z", "confluence.manifest.json",
                              "jira.7z", "jira.manifest.json"]
    assert [n["status"] for n in cloud.notified] == ["success"]
    assert manifest.validate(tmp_path / "archive") == (True, [])


def test_broken_download_is_not_shipped_as_a_backup(cloud, tmp_path, monkeypatch):
    # The scenario of the audit: Jira on cooldown, the link drops on every attempt. The run
    # ended with exit 0, "success" and half an export in storage, marked complete.
    monkeypatch.setenv("BACKUP_DOWNLOAD_MAX_ATTEMPTS", "2")
    cloud.jira.runbackup = [cloud.jira.reply(412, b"Backup frequency is limited.")]
    cloud.jira.download = cloud.jira.reply(200, cloud.jira.export, cut_after=40)
    assert _exit_code(["--all"]) == 1
    assert [n["status"] for n in cloud.notified] == ["failure"]
    assert cloud.stored() == []
    # What the README advises next ships the good half only.
    assert _exit_code(["--archive", "--upload"]) == 0
    assert cloud.stored() == ["confluence.7z", "confluence.manifest.json"]


def test_one_file_name_for_both_products_is_refused(cloud, tmp_path, monkeypatch, capsys):
    # Without {product} the Confluence export replaced Jira's: "success", and no Jira backup.
    monkeypatch.setenv("PRODUCT_NAME_TEMPLATE", "backup-{date}")
    assert _exit_code(["--all"]) == 1
    assert [n["status"] for n in cloud.notified] == ["failure"]
    exports = list((tmp_path / "out").iterdir())
    assert [path.read_bytes() for path in exports] == [cloud.jira.export]
    assert cloud.confluence.calls == []                       # found before the trigger
    assert "{product}" in capsys.readouterr().err


def test_same_day_rerun(cloud, tmp_path):
    assert _exit_code(["--backup", "all"]) == 0
    assert _exit_code(["--all"]) == 0                         # HTTP 416 before


def test_skip_existing_after_a_cleanup(cloud, tmp_path):
    # Everything is backed up and ./out is empty: "nothing to archive" was a failure.
    assert _exit_code(["--all"]) == 0
    assert _exit_code(["--cleanup"]) == 0
    assert _exit_code(["--all", "--skip-existing"]) == 0
    assert _exit_code("--backup jira --archive --upload --skip-existing".split()) == 0
    assert [n["status"] for n in cloud.notified] == ["success", "success"]
    assert cloud.jira.calls.count("runbackup") == 1


def test_skip_existing_archives_what_is_in_out(cloud, tmp_path, make_export):
    assert _exit_code(["--all"]) == 0
    (tmp_path / "out" / "jira-late.zip").write_bytes(make_export())
    assert _exit_code(["--all", "--skip-existing"]) == 0
    assert "jira-late.7z" in cloud.stored()


def test_skip_existing_wants_every_product(cloud, tmp_path):
    # Confluence is done, Jira is on cooldown without a backup to fetch: that is not "complete".
    assert _exit_code("--backup confluence --archive".split()) == 0
    assert _exit_code(["--cleanup"]) == 0
    cloud.jira.runbackup = [cloud.jira.reply(412, b"Backup frequency is limited.")]
    cloud.jira.last_task = [cloud.jira.reply(204)]
    assert _exit_code(["--all", "--skip-existing"]) == 1
    assert [n["status"] for n in cloud.notified] == ["failure"]


@pytest.mark.parametrize("argv", [["--all"], ["--upload", "--notify"]])
def test_missing_sdk_still_notifies(cloud, tmp_path, monkeypatch, argv, make_export):
    # _missing_sdk() ended the process before the notification step.
    monkeypatch.setitem(__import__("sys").modules, "boto3", None)
    monkeypatch.setenv("STORAGE_PROVIDER", "s3,local")
    monkeypatch.setenv("STORAGE_DEST", "bucket,./store")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "old.zip").write_bytes(make_export())
    archive.run_archive(tmp_path / "out", tmp_path / "archive", level=0)
    assert _exit_code(argv) == 1
    assert [n["status"] for n in cloud.notified] == ["failure"]
    assert "old.7z" in cloud.stored()                         # the other target got its copy


def test_nothing_secret_in_the_output_of_a_run(cloud, capsys):
    cloud.jira.progress = [cloud.jira.done(
        mediaUrl="https://media.example.test/file/x/binary?token=SIGNEDTOKEN&client=TENANT")]
    assert _exit_code(["--all"]) == 0
    shown = "".join(capsys.readouterr())
    for secret in ("SIGNEDTOKEN", "SESSION.JWT.VALUE", "XSRFVALUE", "TOKENVALUE", "TENANT"):
        assert secret not in shown


# ---- list ----

@pytest.mark.parametrize("mode", ["per-product", "combined"])
def test_list_shows_every_manifest(tmp_path, make_export, capsys, mode):
    out, arc = tmp_path / "out", tmp_path / "archive"
    out.mkdir()
    for product in ("jira", "confluence"):
        (out / f"{product}-2026-12-25.zip").write_bytes(make_export(product))
    archive.run_archive(out, arc, level=0, mode=mode)
    capsys.readouterr()
    cli.do_list(out, arc)
    shown = capsys.readouterr().out
    assert "no complete backup yet" not in shown
    for name in (p.name for p in arc.glob("*.7z")):
        assert re.search(rf"{name}.*complete.*(jira|confluence).*MB.*created", shown)


def test_list_without_any_backup(tmp_path, capsys):
    cli.do_list(tmp_path / "out", tmp_path / "archive")
    assert "no complete backup yet" in capsys.readouterr().out


# ---- validate ----

def test_validate_mentions_an_archive_without_manifest(tmp_path, make_export, capsys):
    out, arc = tmp_path / "out", tmp_path / "archive"
    out.mkdir()
    for day in ("24", "25"):
        (out / f"jira-2026-12-{day}.zip").write_bytes(make_export())
    archive.run_archive(out, arc, level=0)
    (arc / "jira-2026-12-24.manifest.json").unlink()
    assert _exit_code(["--validate"]) == 0
    assert re.search("no manifest.*jira-2026-12-24.7z", capsys.readouterr().out)


def test_validate_fails_on_an_unfinished_archive(tmp_path, make_export, capsys):
    # Killed while it packed Jira, after Confluence was done: "Backup valid", exit 0.
    out, arc = tmp_path / "out", tmp_path / "archive"
    out.mkdir()
    (out / "confluence-2026-12-25.zip").write_bytes(make_export("confluence"))
    archive.run_archive(out, arc, level=0)
    (arc / "jira-2026-12-25.7z.1a2b3c4d.part").write_bytes(b"7z\xbc\xaf\x27\x1c" + bytes(200))
    assert _exit_code(["--validate"]) == 1
    shown = capsys.readouterr()
    assert "jira-2026-12-25.7z.1a2b3c4d.part" in shown.err
    assert "Backup valid" not in shown.out


# ---- cookies and Configure ----

CURL = f"""curl 'https://acme.example.test/secure/admin/CloudExport.jspa' \\
  -H 'accept-language: en-US,en;q=0.9' \\
  -b '{COOKIES}' \\
  -H 'user-agent: Mozilla/5.0'"""


@pytest.fixture
def answers(monkeypatch):
    """Scripted prompts: answers["label start"] = value; anything else takes its default."""
    given = {}
    asked = []

    def prompt(label, default=None, secret=False):
        asked.append(label)
        for start, value in given.items():
            if label.startswith(start):
                return value
        return default or ""

    def confirm(label, default=False):
        asked.append(label)
        for start, value in given.items():
            if label.startswith(start):
                return value
        return default
    monkeypatch.setattr(ui, "prompt", prompt)
    monkeypatch.setattr(ui, "confirm", confirm)
    given["asked"] = asked
    return given


def test_refresh_saves_to_the_env_file_in_use(tmp_path, answers, monkeypatch):
    monkeypatch.setenv("ATL_TOKEN", "from-the-shell")            # has no business in the file
    env = tmp_path / "etc" / "prod.env"
    env.parent.mkdir()
    env.write_text("# prod\nMIN_FREE_DISK_MB=2000\nJIRA_COOKIES=old\n", encoding="utf-8")
    answers["Paste cURL"] = CURL
    assert _exit_code(["--refresh-cookies", "--env-file", str(env)]) == 0
    assert env.read_text(encoding="utf-8") == (
        f"# prod\nMIN_FREE_DISK_MB=2000\nJIRA_COOKIES={COOKIES}\n")
    assert not (tmp_path / ".env").exists()
    assert (tmp_path / "update-jira-cookies.groovy").exists()
    assert os.environ["JIRA_COOKIES"] == COOKIES                 # the expiry warning reads it


def test_refresh_without_valid_cookies_writes_nothing(tmp_path, answers, capsys):
    env = tmp_path / ".env"
    env.write_text("JIRA_COOKIES=old=1\n", encoding="utf-8")
    answers["Paste cURL"] = "curl 'https://acme.example.test/?token=PASTEDSECRET'"
    answers["Try pasting"] = False
    assert _exit_code(["--refresh-cookies"]) == 1
    assert env.read_text(encoding="utf-8") == "JIRA_COOKIES=old=1\n"
    assert not (tmp_path / "update-jira-cookies.groovy").exists()
    assert "PASTEDSECRET" not in "".join(capsys.readouterr())


def test_refresh_aborted_after_a_failed_test_keeps_the_old_cookies(answers, monkeypatch):
    monkeypatch.setattr(jira, "test_connection", lambda *a: (False, "HTTP 403"))
    answers["Paste cURL"] = CURL
    cfg = config.Config(site_jira="https://acme.example.test", jira_cookies="old")
    assert cli.do_refresh_cookies(cfg) is False
    assert cfg.jira_cookies == "old"


def test_configure_with_a_multiline_paste(tmp_path, monkeypatch):
    # Line 1 was taken for the cookies; the next lines became archive password, compression...
    lines = iter([*CURL.splitlines()])

    def getpass_(question=""):
        if "Archive password" in question or "token" in question:
            return ""
        return next(lines)
    monkeypatch.setattr("getpass.getpass", getpass_)
    monkeypatch.setattr("builtins.input", lambda question="": "")
    cfg = config.load()
    cli.do_configure(cfg)
    assert cfg.jira_cookies == COOKIES
    assert cfg.archive_password == "" and cfg.archive_compression == "5"
    assert next(lines, None) is None


def test_configure_keeps_the_cookies_when_a_paste_has_none(tmp_path, answers):
    # The junk replaced the working cookies and was saved with everything else.
    answers.update({"Paste cURL": "curl 'https://acme.example.test/' \\", "Try pasting": False})
    cfg = config.Config(jira_cookies=COOKIES, env_file=tmp_path / "x.env")
    cli.do_configure(cfg)
    assert cfg.jira_cookies == COOKIES
    assert config.parse_env_file(cfg.env_file)["JIRA_COOKIES"] == COOKIES


@pytest.mark.parametrize("provider", ["s3", "azure"])
def test_configure_keeps_secrets_that_look_like_a_placeholder(tmp_path, answers, provider):
    # Enter keeps the current value - but "<" or ">" in it counted as "<YOUR_...>" from
    # .env.example, so the archive password was erased and later archives not encrypted.
    secrets = {"atl_token": "T<1>", "jira_cookies": f"{COOKIES}; x=<y>",
               "archive_password": "p<q>r",
               "notify_webhook_url": "https://hooks.example.com/x", "smtp_password": "<s>",
               **({"aws_access_key_id": "<a>", "aws_secret_access_key": "<b>"}
                  if provider == "s3" else {"azure_conn": "AccountKey=<k>"})}
    cfg = config.Config(storage_provider=provider, notify_channels="slack,email", **secrets,
                        site_jira="https://<YOUR_SITE>.atlassian.net", env_file=tmp_path / "x.env")
    cli.do_configure(cfg)
    assert {name: getattr(cfg, name) for name in secrets} == secrets
    assert cfg.site_jira == ""                             # a real placeholder is not offered


def test_configure_applies_to_the_running_session(tmp_path, answers, monkeypatch):
    # Upload and mail read os.environ, which still held the values from start-up.
    answers.update({"Storage provider": "azure", "Storage destination": "container",
                    "Azure Storage connection string": "FAKE-CONNECTION-STRING",
                    "Notify channels": "email", "SMTP host": "smtp.example.test",
                    "From address": "a@example.test", "To address": "b@example.test"})
    used = {}

    def backend(dest, src, key, **kwargs):
        used["connection"] = __import__("os").environ.get("AZURE_STORAGE_CONNECTION_STRING")
        return 1
    monkeypatch.setitem(upload.BACKENDS, "azure", backend)

    class Mail:
        def __init__(self, host, port, **kwargs):
            used["mail"] = (host, port)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def starttls(self, **kwargs):
            pass

        def send_message(self, message):
            used["to"] = message["To"]
    monkeypatch.setattr("smtplib.SMTP", Mail)
    cfg = config.load()
    cli.do_configure(cfg)
    assert upload.test_storage(cfg.storage_provider, cfg.storage_dest)[0] is True
    cli.do_notify(cfg, "success", tmp_path / "archive")
    assert used == {"connection": "FAKE-CONNECTION-STRING", "to": "b@example.test",
                    "mail": ("smtp.example.test", 587)}


# ---- menu ----

def test_menu_survives_errors_and_ends(monkeypatch, capsys):
    choices = iter(["9", "7", "nonsense", "0"])
    monkeypatch.setattr("builtins.input", lambda question="": next(choices))
    assert _exit_code([]) == 0
    shown = capsys.readouterr()
    assert "Unknown choice." in shown.out
    assert "No manifest found" in shown.err and "mismatch" in shown.err
