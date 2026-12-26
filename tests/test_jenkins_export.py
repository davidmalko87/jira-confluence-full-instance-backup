"""
Offline tests for backup.jenkins_export — and for its contract with the Jenkinsfile.

The export creates credentials and global variables, the Jenkinsfile and the
modules use them by name: a rename on one side breaks every scheduled build.
"""
import base64
import re
from pathlib import Path

import pytest

from backup import config, jenkins_export

REPO = Path(__file__).resolve().parents[1]
JENKINSFILE = (REPO / "Jenkinsfile").read_text(encoding="utf-8")


@pytest.fixture
def everything(tmp_path):
    """A Config in which each setting has a value of its own and every feature is on."""
    cfg = config.Config(**{name: f"value-of-{name}" for name, _, _, _ in config.SPEC})
    key = tmp_path / "sa-key.json"
    key.write_text("{}", encoding="utf-8")
    cfg.storage_provider, cfg.storage_dest = "gcs,s3,azure,local", "b1,b2,c1,/srv/backups"
    cfg.notify_channels, cfg.gcp_credentials = "slack,email", str(key)
    return cfg


def _credentials(groovy):
    return set(re.findall(r'CredentialsImpl\(CredentialsScope\.GLOBAL, "([^"]+)"', groovy))


def _variables(groovy):
    return {name: base64.b64decode(blob).decode("utf-8")
            for name, blob in re.findall(r"ev\.put\(\"(\w+)\", b64d\('([^']*)'\)\)", groovy)}


def test_every_setting_reaches_jenkins(everything):
    groovy, _ = jenkins_export.build(everything)
    texts = [base64.b64decode(b).decode("utf-8") for b in re.findall(r"b64d\('([^']*)'\)", groovy)]
    missing = [env for name, env, _, _ in config.SPEC
               if getattr(everything, name) not in texts and getattr(everything, name) not in groovy
               and name != "gcp_credentials"]              # carried as a file, not as its path
    assert missing == []


def test_credential_ids_match_the_jenkinsfile(everything):
    groovy, _ = jenkins_export.build(everything)
    used = set(re.findall(r"credentialsId: '([^']+)'", JENKINSFILE))
    assert _credentials(groovy) == used


def test_exported_variables_are_used(everything):
    groovy, _ = jenkins_export.build(everything)
    known = JENKINSFILE + "".join(p.read_text(encoding="utf-8")
                                  for p in (REPO / "backup").glob("*.py")
                                  if p.name not in ("config.py", "jenkins_export.py"))
    assert [name for name in _variables(groovy) if name not in known] == []


def test_mail_settings_come_along():
    cfg = config.Config(notify_channels="email", smtp_host="smtp.example.test", smtp_port="465",
                        smtp_starttls="false", smtp_tls_verify="false")
    exported = _variables(jenkins_export.build(cfg)[0])
    assert exported["SMTP_PORT"] == "465"
    assert exported["SMTP_STARTTLS"] == "false"
    assert exported["SMTP_TLS_VERIFY"] == "false"
    assert "SMTP_PORT" not in _variables(jenkins_export.build(config.Config())[0])


def test_summary_names_no_secret(everything):
    _, summary = jenkins_export.build(everything)
    shown = "\n".join(summary)
    for name, _, secret, _ in config.SPEC:
        if secret:
            assert getattr(everything, name) not in shown


def test_values_cannot_break_out_of_the_script(everything):
    everything.jira_cookies = "a=1'; println(\"x\") //\n; b=\u00fc"
    groovy, _ = jenkins_export.build(everything)
    assert "println(\"x\")" not in groovy
    script = jenkins_export.build_cookie_update(everything)
    blob = re.search(r"b64d\('([^']*)'\)", script)[1]
    assert base64.b64decode(blob).decode("utf-8") == everything.jira_cookies


# ---- Jenkinsfile (static: no Jenkins here) ----

def _block(start):
    """The Groovy block that begins at `start`, up to its closing brace."""
    at = JENKINSFILE.index(start)
    depth = 0
    for pos in range(JENKINSFILE.index("{", at), len(JENKINSFILE)):
        depth += {"{": 1, "}": -1}.get(JENKINSFILE[pos], 0)
        if depth == 0:
            return JENKINSFILE[at:pos + 1]
    raise AssertionError(f"unbalanced braces after {start}")


@pytest.mark.parametrize("condition", ["failure", "aborted"])
def test_failed_and_aborted_builds_notify(condition):
    assert "runNotify('failure')" in _block(f"        {condition} {{")


@pytest.mark.parametrize("stage,outcome", [("Archive", "nobackup"), ("Upload", "upload")])
def test_continue_stays_green(stage, outcome):
    # unstable() ran for every action but "abort", so "continue" turned the build yellow.
    block = _block(f"stage('{stage}')")
    assert f"policyFor('{outcome}')" in block
    before = block[:block.index("unstable(")]
    assert before.rstrip().endswith("else if (action == 'unstable') {")
