#!/usr/bin/env python3
"""
Atlassian full-instance backup — dual-mode entrypoint.

Interactive (run on a VM):
    python main.py

Automation (Jenkins / cron):
    python main.py --all
    python main.py --backup jira,confluence --archive --upload --notify
    python main.py --all --dry-run            # preview, no API calls / no cooldown burn
    python main.py --backup jira --skip-existing
    python main.py --validate                 # check the archive against its manifest
    python main.py --cleanup --keep-days 28   # remove incomplete + old local backups
    python main.py --test-connection
    python main.py --show-config
    python main.py --configure

Config comes from environment variables, optionally hydrated from a .env file
(see .env.example). Exit codes: 0 success, 1 failure (expired cookies included),
2 usage error.

Author: David Malko. Version: see backup.__version__ (history: CHANGELOG.md).
"""
import argparse
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import (archive, config, confluence, jenkins_export, jira, manifest,
               naming, notify, ui, upload)

DEFAULT_OUT = Path("out")
DEFAULT_ARCHIVE = Path("archive")
PRODUCTS = ("jira", "confluence")
WEBHOOK_CHANNEL_HINTS = ("chat", "slack", "discord", "teams", "webhook")

# Strings that look like .env.example placeholders — never offered as a default.
_PLACEHOLDER_BITS = ("<", ">", "example.com", "YOUR_")


def _pref(value: str) -> str | None:
    """Default to show in a prompt — hides obvious placeholder values so the
    Configure flow doesn't look pre-filled with example junk. Not for secrets: they
    have no placeholder in .env.example, and a password may well contain a "<"."""
    if not value or any(bit in value for bit in _PLACEHOLDER_BITS):
        return None
    return value


def _normalize_site(url: str) -> str:
    """Add https:// if the user typed a bare host; trim trailing slash."""
    url = (url or "").strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url


def _cookie_names(cookies: dict) -> str:
    """The names in a paste, for the user to compare. Only what looks like a cookie
    name: in a wrong paste the text before a "=" can be a token."""
    names = [n for n in sorted(cookies)
             if re.fullmatch(r"[\w.-]{1,64}", n) and not n.startswith("eyJ")]
    return ", ".join(names) or "(none - paste did not register)"


def _prompt_jira_cookies(cfg: config.Config) -> bool:
    """Prompt for the Jira cookie blob (cURL auto-extracted), validate, retry.

    cfg changes only when the required cookies are there. Returns True when cfg
    holds a usable set afterwards.
    """
    ui.section("Jira session cookies")
    ui.info("Jira's backup endpoint is UI-gated - it needs your logged-in session")
    ui.info("cookies (at minimum: tenant.session.token and atlassian.xsrf.token).")
    ui.info("Easiest way to grab them:")
    ui.info("  1. Log in, open  <your-site>/secure/admin/CloudExport.jspa")
    ui.info("  2. F12 -> Network tab, reload (Ctrl+R), click the 'CloudExport.jspa'")
    ui.info("     request (or a /rest/backup/1/export/... one)")
    ui.info("  3. Right-click -> Copy -> Copy as cURL (bash), and paste it ALL below")
    ui.info("Cookies are auto-extracted; a plain 'name=value; ...' blob also works.")
    while True:
        raw = ui.prompt("Paste cURL or cookie blob", cfg.jira_cookies, secret="paste")
        if not raw:
            return False  # nothing set, nothing entered
        blob = jira.extract_cookie_blob(raw)
        cks = jira.cookies_from_blob(blob)
        missing = jira.missing_cookies(cks)
        if not missing:
            cfg.jira_cookies = blob
            days = jira.session_token_days_left(cks)
            extra = f"; session token ~{days:.0f} days left" if days is not None else ""
            ui.ok(f"captured {len(cks)} cookie(s); required present{extra}")
            return True
        # Safe to show cookie NAMES (not values) so the user sees what came through.
        ui.warn(f"MISSING required cookie(s): {missing}")
        ui.info(f"got {len(cks)}: {_cookie_names(cks)}")
        ui.info("Copy as cURL from a logged-in request - the blob must include")
        ui.info("tenant.session.token and atlassian.xsrf.token.")
        if not ui.confirm("Try pasting again?", default=True):
            ui.warn("Jira cookies not changed - the Jira stage needs a valid set.")
            return False


# ─────────────────────────── orchestration steps ───────────────────────────

def _reason(exc: BaseException) -> str:
    """Why a product failed. A module that exits has already printed its reason."""
    return f"see above (exit code {exc.code})" if isinstance(exc, SystemExit) else str(exc)


def do_backup(cfg: config.Config, products: list[str], out_dir: Path,
              archive_dir: Path, *, skip_existing: bool = False,
              dry_run: bool = False, download_existing: bool = False) -> list[str]:
    """Run the requested product backups. Returns list of products that failed.

    `download_existing` (Jira only) skips triggering a new backup and downloads
    the most recent existing one — useful on cooldown / reruns.
    """
    errors = []
    poll_timeout = config.as_int("POLL_TIMEOUT", cfg.poll_timeout, 21600)

    if "jira" in products:
        ui.section("Jira backup")
        if skip_existing and manifest.has_complete_today(archive_dir, "jira"):
            ui.info("Skipping Jira - complete backup already exists today")
        elif dry_run:
            ui.info(f"[DRY] would trigger Jira backup on {cfg.site_jira}")
        else:
            cookies = jira.cookies_from_blob(cfg.jira_cookies)
            missing = jira.missing_cookies(cookies)
            if not cfg.jira_cookies or missing:
                ui.error(f"Jira cookies missing/invalid: {missing or 'JIRA_COOKIES not set'}")
                errors.append("jira")
            else:
                # Isolate Jira from Confluence: a failure here must not skip the
                # Confluence backup (mirrors the independent Jenkins stages).
                try:
                    jira.run_backup(cfg.site_jira, cookies, out_dir,
                                    name_template=cfg.product_name_template,
                                    poll_timeout=poll_timeout,
                                    download_existing=download_existing,
                                    cooldown_action=cfg.jira_cooldown_action)
                except (Exception, SystemExit) as exc:  # noqa: BLE001
                    ui.error(f"Jira backup failed: {_reason(exc)}")
                    errors.append("jira")

    if "confluence" in products:
        ui.section("Confluence backup")
        if skip_existing and manifest.has_complete_today(archive_dir, "confluence"):
            ui.info("Skipping Confluence - complete backup already exists today")
        elif dry_run:
            ui.info(f"[DRY] would trigger Confluence backup on {cfg.site_confluence}")
        elif not (cfg.atl_email and cfg.atl_token):
            ui.error("ATL_EMAIL / ATL_TOKEN not set")
            errors.append("confluence")
        else:
            try:
                confluence.run_backup(cfg.site_confluence, cfg.atl_email, cfg.atl_token,
                                      out_dir, name_template=cfg.product_name_template,
                                      poll_timeout=poll_timeout)
            except (Exception, SystemExit) as exc:  # noqa: BLE001
                ui.error(f"Confluence backup failed: {_reason(exc)}")
                errors.append("confluence")
    return errors


def _nothing_new(products: list[str], out_dir: Path, archive_dir: Path) -> bool:
    """After --skip-existing: every product has its backup of today and ./out no export."""
    return (not any(out_dir.glob("*.zip"))
            and all(manifest.has_complete_today(archive_dir, p) for p in products))


def do_archive(cfg: config.Config, out_dir: Path, archive_dir: Path, *,
               dry_run: bool = False, no_encrypt: bool = False) -> list[Path] | None:
    ui.section("Archive (7z)")
    try:
        level = int(cfg.archive_compression)
        if not 0 <= level <= 9:
            level = archive.DEFAULT_COMPRESSION
    except (TypeError, ValueError):
        level = archive.DEFAULT_COMPRESSION
    password = "" if no_encrypt else cfg.archive_password
    mode = cfg.archive_mode or "per-product"

    if dry_run:
        if mode == "combined":
            name = naming.render_name(cfg.archive_name_template, "atlassian",
                                      ext=".7z", site=cfg.site_jira)
            ui.info(f"[DRY] would archive {out_dir} -> {archive_dir / name} "
                    f"(combined, mx={level}, {'AES-256' if password else 'unencrypted'}, + manifest)")
        else:
            n = len(list(out_dir.glob("*.zip"))) if out_dir.exists() else 0
            ui.info(f"[DRY] would archive {n} product backup(s) in {out_dir} -> "
                    f"per-product .7z + manifest each (mx={level}, "
                    f"{'AES-256' if password else 'unencrypted'})")
        return None
    return archive.run_archive(out_dir, archive_dir, password,
                               name_template=cfg.archive_name_template,
                               site=cfg.site_jira, level=level, mode=mode)


def do_upload(cfg: config.Config, archive_dir: Path, *, dry_run: bool = False) -> None:
    ui.section(f"Upload ({cfg.storage_provider or 'not set'})")
    targets = upload.parse_targets(cfg.storage_provider, cfg.storage_dest)  # validates 1:1
    if dry_run:
        n = len(list(archive_dir.glob("*.7z"))) if archive_dir.exists() else 0
        where = ", ".join(f"{p}:{d}" for p, d in targets)
        ui.info(f"[DRY] would upload {n} archive(s) + manifest to {where}")
        return
    upload.run_upload_multi(cfg.storage_provider, cfg.storage_dest, archive_dir,
                            prefix=upload._layout_prefix(cfg.storage_layout),
                            endpoint_url=cfg.s3_endpoint_url or None,
                            region=cfg.aws_default_region or None)


def do_notify(cfg: config.Config, status: str, archive_dir: Path,
              build_url: str = "", *, dry_run: bool = False) -> None:
    ui.section("Notify")
    if dry_run:
        ui.info(f"[DRY] would notify channels={cfg.notify_channels} status={status}")
        return
    channels = [c.strip() for c in cfg.notify_channels.split(",") if c.strip()]
    if not channels:
        ui.info("No notification channels configured - skipping.")
        return
    report = notify.build_report(status, archive_dir, build_url)
    failures = notify.dispatch(channels, report, cfg.notify_webhook_url)
    if failures:
        ui.warn(f"{failures} channel(s) failed")


def do_validate(archive_dir: Path) -> bool:
    ui.section("Validate backup")
    ok, issues = manifest.validate(archive_dir)
    if ok:
        ui.ok("Backup valid: manifest complete and archive checksum matches")
    else:
        for issue in issues:
            ui.error(issue)
    for path in manifest.unlisted_archives(archive_dir):
        if manifest.is_finished_archive(path):
            ui.warn(f"Not checked, no manifest: {path.name}")
    return ok


def do_cleanup(out_dir: Path, archive_dir: Path, keep_days: int | None, *,
               dry_run: bool = False) -> None:
    ui.section("Cleanup backups")
    removed = manifest.cleanup(out_dir, archive_dir, keep_days, dry_run=dry_run)
    for path in removed:
        ui.info(f"[DRY] would remove {path}" if dry_run else f"removed {path}")
    if not removed:
        ui.info("Nothing to clean")
    elif dry_run:
        ui.info(f"[DRY] {len(removed)} item(s), nothing was removed")
    else:
        ui.ok(f"Cleaned {len(removed)} item(s)")


def do_test(cfg: config.Config) -> bool:
    ui.section("Connection test")
    ok_j, msg_j = (jira.test_connection(cfg.site_jira, cfg.jira_cookies)
                   if cfg.jira_cookies else (False, "JIRA_COOKIES not set"))
    (ui.ok if ok_j else ui.error)(f"Jira: {msg_j}")
    ok_c, msg_c = confluence.test_connection(cfg.site_confluence, cfg.atl_email, cfg.atl_token)
    (ui.ok if ok_c else ui.error)(f"Confluence: {msg_c}")
    try:
        targets = upload.parse_targets(cfg.storage_provider, cfg.storage_dest)
    except RuntimeError as exc:
        ui.error(f"Storage: {exc}")
        return False
    ok_s = True
    for prov, dest in targets:
        ok1, msg1 = upload.test_storage(prov, dest,
                                        endpoint_url=cfg.s3_endpoint_url or None,
                                        region=cfg.aws_default_region or None)
        (ui.ok if ok1 else ui.error)(f"Storage ({prov}:{dest}): {msg1}")
        ok_s = ok_s and ok1
    return ok_j and ok_c and ok_s


def do_show(cfg: config.Config) -> None:
    ui.section("Configuration")
    ui.table("Current config (secrets masked)", config.display_rows(cfg))


def do_export_jenkins(cfg: config.Config, out: Path = Path("jenkins-setup.groovy")) -> None:
    ui.section("Export Jenkins setup")
    path, summary = jenkins_export.write(cfg, out)
    ui.ok(f"Wrote {path}")
    ui.info("It will create:")
    for item in summary:
        ui.info(f"  - {item}")
    ui.info("Next: open Jenkins -> Manage Jenkins -> Script Console, paste the file's")
    ui.info("contents, and click Run. It creates the credentials + the pipeline job.")
    ui.warn("This file contains your real secrets (base64) - it is gitignored; "
            "delete it after importing.")


def do_refresh_cookies(cfg: config.Config,
                       out: Path = Path("update-jira-cookies.groovy")) -> bool:
    """Monthly refresh: paste a fresh cURL, validate it, save .env, and write a
    one-credential Groovy that updates just jira-cookies in Jenkins. Returns False,
    with nothing written, when there is no valid set of cookies."""
    ui.section("Refresh Jira cookies")
    previous = cfg.jira_cookies
    if not _prompt_jira_cookies(cfg):
        ui.warn("No valid cookies - nothing was saved or written.")
        return False

    if cfg.site_jira and ui.confirm("Test the new cookies against Jira now?", default=True):
        ok, msg = jira.test_connection(cfg.site_jira, cfg.jira_cookies)
        (ui.ok if ok else ui.error)(f"Jira: {msg}")
        if not ok and not ui.confirm("Test failed - save and export anyway?", default=False):
            cfg.jira_cookies = previous
            ui.warn("Aborted; cookies not saved.")
            return False
    config.activate(cfg)

    if ui.confirm(f"Save updated cookies to {cfg.env_file}?", default=True):
        config.save_env(cfg, only=("jira_cookies",))
        ui.ok(f"Updated {cfg.env_file}")

    path = jenkins_export.write_cookie_update(cfg, out)
    ui.ok(f"Wrote {path}")
    ui.info("Paste it into Jenkins -> Manage Jenkins -> Script Console -> Run to update")
    ui.info("the 'jira-cookies' credential in place. Then delete the file (it holds the cookie).")
    return True


def do_list(out_dir: Path, archive_dir: Path) -> None:
    ui.section("Local backups")
    mans = manifest.read_all(archive_dir)
    if mans:
        ui.table("Manifests", [
            (str(man["archive"].get("name", "?")), ", ".join((
                "complete" if man.get("complete") else "INCOMPLETE",
                "+".join(man.get("products", [])) or "?",
                f"{(man['archive'].get('size') or 0) / (1024 * 1024):.1f} MB",
                f"created {man.get('created_utc', '?')}")))
            for man in mans])
    else:
        ui.info("No manifest in archive dir (no complete backup yet)")

    files = []
    for d in (out_dir, archive_dir):
        if d.exists():
            for f in sorted(d.glob("*")):
                if f.is_file():
                    files.append((str(f), f"{f.stat().st_size / (1024 * 1024):.1f} MB"))
    ui.table("Files", files) if files else ui.info("No local backup files found")


def do_configure(cfg: config.Config) -> None:
    ui.section(f"Configure credentials -> {cfg.env_file}")
    ui.info("Enter values; press Enter to accept the [default] / keep current.")
    ui.info("Secrets (token, cookies, passwords) are entered HIDDEN - paste, then Enter.")
    ui.info("Minimum to back up: Jira needs site + cookies; Confluence needs email + token.")

    # ── Atlassian site & Confluence auth ──
    ui.section("Atlassian")
    cfg.site_jira = _normalize_site(ui.prompt(
        "Jira site URL (e.g. https://acme.atlassian.net)", _pref(cfg.site_jira)))
    conf_default = _pref(cfg.site_confluence) or (f"{cfg.site_jira}/wiki" if cfg.site_jira else None)
    cfg.site_confluence = _normalize_site(ui.prompt(
        "Confluence site URL (usually the Jira URL + /wiki)", conf_default))
    cfg.atl_email = ui.prompt("Atlassian account email", _pref(cfg.atl_email))
    ui.info("API token: create one at https://id.atlassian.com/manage-api-tokens")
    cfg.atl_token = ui.prompt("Atlassian API token (for Confluence)",
                              cfg.atl_token, secret=True)

    _prompt_jira_cookies(cfg)

    # ── Archive ──
    ui.section("Archive")
    cfg.archive_password = ui.prompt("Archive password (blank = no encryption)",
                                     cfg.archive_password, secret=True)
    cfg.archive_compression = ui.prompt("Compression 0-9 (0=fastest, 9=smallest)",
                                        cfg.archive_compression or "5")
    ui.info("Archive layout:")
    ui.info("  per-product - one .7z per product (jira-<date>.7z, confluence-<date>.7z),")
    ui.info("                each with its own manifest  [recommended]")
    ui.info("  combined    - a single .7z bundling both products + one manifest")
    am = (ui.prompt("Archive mode [per-product/combined]",
                    cfg.archive_mode or "per-product") or "per-product").lower()
    cfg.archive_mode = am if am in ("per-product", "combined") else "per-product"
    cfg.product_name_template = ui.prompt(
        "Per-product filename template", cfg.product_name_template or naming.DEFAULT_PRODUCT_TEMPLATE)
    cfg.archive_name_template = ui.prompt(
        "Archive (.7z) filename template", cfg.archive_name_template or naming.DEFAULT_ARCHIVE_TEMPLATE)
    cfg.backup_cron = ui.prompt(
        "Jenkins schedule (cron) - e.g. 'H 2 * * 4' = Thursday ~02:00",
        cfg.backup_cron or "H 2 * * 4")
    cfg.python_bin = ui.prompt(
        "Python executable for the Jenkins agent (blank = auto-detect; set a full "
        "path like C:\\...\\python.exe if 'python' isn't on the service PATH)",
        _pref(cfg.python_bin))

    # ── Jenkins job source (advanced) ──
    ui.section("Jenkins job source (advanced)")
    ui.info("Where Jenkins pulls THIS tool's code from each build. Blank = the public")
    ui.info("GitHub repo on master. Override to decouple the build from GitHub:")
    ui.info("  - private mirror:   https://gitlab.yourco/team/atlassian-backup.git")
    ui.info("  - download once / offline: file:///srv/jenkins/atlassian-backup (a local clone)")
    ui.info("  - pin a version:    set the ref below to e.g. refs/tags/v1.3.3")
    cfg.jenkins_repo_url = ui.prompt("Repo URL (blank = built-in GitHub repo)",
                                     _pref(cfg.jenkins_repo_url))
    if cfg.jenkins_repo_url:
        cfg.jenkins_branch = ui.prompt(
            "Branch / ref (e.g. */master, */main, or refs/tags/v1.3.3)",
            cfg.jenkins_branch or "*/master")
        if not cfg.jenkins_repo_url.lower().startswith("file:"):
            cfg.jenkins_repo_credentials_id = ui.prompt(
                "Jenkins credentials ID for a PRIVATE mirror (blank = public/anonymous)",
                _pref(cfg.jenkins_repo_credentials_id))

    # ── Pipeline behaviour ──
    ui.section("Pipeline behaviour")
    ui.info("How the Jenkins pipeline reacts to each outcome:")
    ui.info("  balanced  - stop on expired credentials / backup error / no-backup;")
    ui.info("              keep going (UNSTABLE) on cooldown + upload failures  [recommended]")
    ui.info("  resilient - never stop the build, only mark it UNSTABLE")
    ui.info("  strict    - stop the build on any problem")
    fp = (ui.prompt("Failure policy [balanced/resilient/strict]",
                    cfg.failure_policy or "balanced") or "balanced").lower()
    cfg.failure_policy = fp if fp in ("balanced", "resilient", "strict") else "balanced"

    ui.info("Jira allows a new backup only every 48h. When that cooldown is active:")
    ui.info("  download-existing - ship the most recent EXISTING backup so the run still")
    ui.info("                      produces an archive  [recommended]")
    ui.info("  skip              - skip Jira this run (mark UNSTABLE), produce nothing")
    ca = (ui.prompt("On Jira cooldown [download-existing/skip]",
                    cfg.jira_cooldown_action or "download-existing") or "download-existing").lower()
    cfg.jira_cooldown_action = ca if ca in ("download-existing", "skip") else "download-existing"

    # ── Storage ──
    ui.section("Storage")
    ui.info("Where to upload backups:")
    ui.info("  local - a folder / mounted drive (no account, simplest)")
    ui.info("  gcs   - Google Cloud Storage      s3    - AWS S3 or S3-compatible (R2/B2/MinIO)")
    ui.info("  azure - Azure Blob Storage")
    cfg.storage_provider = (ui.prompt("Storage provider [local/gcs/s3/azure]",
                                      cfg.storage_provider or "local") or "local").lower()
    dest_hint = {
        "local": "a folder on this machine (created if missing) - e.g. ./backups or D:\\backups",
        "gcs":   "the GCS bucket NAME you created (no gs:// prefix) - e.g. acme-atlassian-backups",
        "s3":    "the S3 bucket NAME you created - e.g. acme-atlassian-backups",
        "azure": "the Blob container NAME you created - e.g. atlassian-backups",
    }.get(cfg.storage_provider, "bucket / container / folder")
    if cfg.storage_provider != "local":
        ui.info("The bucket/container must already exist - this tool uploads into it, "
                "it does not create it. Enter just the name, not a URL.")
    cfg.storage_dest = ui.prompt(f"Storage destination = {dest_hint}", _pref(cfg.storage_dest))
    if cfg.storage_provider == "gcs":
        cfg.gcp_credentials = ui.prompt("Path to GCP service-account JSON key",
                                        _pref(cfg.gcp_credentials) or "./sa-key.json")
    elif cfg.storage_provider == "s3":
        ui.info("Leave endpoint blank for AWS; set it for R2 / B2 / MinIO / Spaces.")
        cfg.aws_access_key_id = ui.prompt("AWS access key id",
                                          cfg.aws_access_key_id, secret=True)
        cfg.aws_secret_access_key = ui.prompt("AWS secret access key",
                                              cfg.aws_secret_access_key, secret=True)
        cfg.aws_default_region = ui.prompt("AWS region",
                                           _pref(cfg.aws_default_region) or "us-east-1")
        cfg.s3_endpoint_url = ui.prompt("S3 endpoint URL (blank for AWS)",
                                        _pref(cfg.s3_endpoint_url))
    elif cfg.storage_provider == "azure":
        cfg.azure_conn = ui.prompt("Azure Storage connection string",
                                   cfg.azure_conn, secret=True)
    ui.info("Folder layout in storage (the filename already carries the date; "
            "retention is ~30 days):")
    ui.info("  year-month (2026/05/) [recommended]   year (2026/)   "
            "year-month-day (2026/05/27/)   flat (no folder)")
    sl = (ui.prompt("Folder layout [year-month/year/year-month-day/flat]",
                    cfg.storage_layout or "year-month") or "year-month").lower()
    cfg.storage_layout = sl if sl in ("year-month", "year", "year-month-day", "flat") \
        else "year-month"

    # ── Notifications ──
    ui.section("Notifications")
    ui.info("Optional. Comma-separated, or leave blank for none. Choices:")
    ui.info("  slack  discord  teams  google-chat  -> share one webhook URL")
    ui.info("  email  -> SMTP settings             webhook -> raw JSON POST to your own URL")
    cfg.notify_channels = ui.prompt("Notify channels (blank = none)", _pref(cfg.notify_channels))
    if any(h in cfg.notify_channels for h in WEBHOOK_CHANNEL_HINTS):
        cfg.notify_webhook_url = ui.prompt("Webhook URL (for slack/discord/teams/chat/webhook)",
                                           cfg.notify_webhook_url, secret=True)
    if "email" in cfg.notify_channels:
        cfg.smtp_host = ui.prompt("SMTP host", _pref(cfg.smtp_host))
        cfg.smtp_port = ui.prompt("SMTP port (465 = SSL, 587 = STARTTLS)", cfg.smtp_port or "587")
        cfg.smtp_user = ui.prompt("SMTP username", _pref(cfg.smtp_user))
        cfg.smtp_password = ui.prompt("SMTP password", cfg.smtp_password, secret=True)
        cfg.smtp_from = ui.prompt("From address", _pref(cfg.smtp_from))
        cfg.smtp_to = ui.prompt("To address(es), comma-separated", _pref(cfg.smtp_to))

    config.activate(cfg)        # the SDKs and the mail sender read the environment
    ui.section("Save")
    if ui.confirm(f"Save to {cfg.env_file}?", default=True):
        path = config.save_env(cfg)
        ui.ok(f"Saved {path} (chmod 600 where supported)")
    else:
        ui.warn("Not saved.")


def full_run(cfg: config.Config, out_dir: Path, archive_dir: Path,
             do_notify_step: bool, build_url: str = "", *,
             dry_run: bool = False, skip_existing: bool = False,
             no_encrypt: bool = False) -> int:
    """Backup both → archive → upload → (notify). Returns process exit code."""
    status = "success"
    try:
        errors = do_backup(cfg, list(PRODUCTS), out_dir, archive_dir,
                           skip_existing=skip_existing, dry_run=dry_run)
        if errors:
            raise RuntimeError(f"backup failed: {', '.join(errors)}")
        if skip_existing and _nothing_new(list(PRODUCTS), out_dir, archive_dir):
            ui.info("Nothing new to archive - today's backups are complete")
        else:
            do_archive(cfg, out_dir, archive_dir, dry_run=dry_run, no_encrypt=no_encrypt)
        do_upload(cfg, archive_dir, dry_run=dry_run)
    except Exception as exc:
        status = "failure"
        ui.error(str(exc))
    if do_notify_step:
        try:
            do_notify(cfg, status, archive_dir, build_url, dry_run=dry_run)
        except Exception as exc:
            ui.warn(f"notify failed: {exc}")
    return 0 if status == "success" else 1


# ─────────────────────────── interactive menu ───────────────────────────

def _safe(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
    """Run a menu action, keeping the menu alive on any error."""
    try:
        fn(*args, **kwargs)
    except SystemExit as exc:
        ui.error(f"Aborted (exit {exc.code}).")
    except KeyboardInterrupt:
        ui.warn("Cancelled.")
    except Exception as exc:  # menu must survive
        ui.error(str(exc))


def _menu_cleanup(out_dir: Path, archive_dir: Path) -> None:
    ui.info(f"Removes unfinished archives and, once there is a complete one, all of {out_dir}.")
    raw = ui.prompt("Also delete archives older than N days? (blank = no)", "")
    keep_days = int(raw) if raw.strip().isdigit() else None
    do_cleanup(out_dir, archive_dir, keep_days)


def menu(cfg: config.Config, out_dir: Path, archive_dir: Path) -> None:
    while True:
        ui.section("Atlassian Full-Instance Backup")
        ui.table("", [
            ("Jira",    cfg.site_jira or "(not set)"),
            ("Storage", f"{cfg.storage_provider}:{cfg.storage_dest or '(not set)'}"),
            ("Notify",  cfg.notify_channels or "(none)"),
        ])
        print("  Backup")
        print("     1) Jira          2) Confluence     3) Both")
        print("     4) Full run (backup -> archive -> upload -> notify)")
        print("     5) Fetch existing Jira backup (no new trigger)")
        print("  Pipeline steps")
        print("     6) Archive ./out      7) Upload ./archive")
        print("  Verify & manage")
        print("     8) Test connections   9) Validate backup")
        print("    10) Cleanup backups   11) List local backups")
        print("  Configuration")
        print("    12) Show config       13) Configure credentials")
        print("    14) Refresh cookies   15) Export Jenkins setup")
        print("     0) Exit")
        choice = ui.prompt("Select").strip()

        if choice == "1":
            _safe(do_backup, cfg, ["jira"], out_dir, archive_dir)
        elif choice == "2":
            _safe(do_backup, cfg, ["confluence"], out_dir, archive_dir)
        elif choice == "3":
            _safe(do_backup, cfg, ["jira", "confluence"], out_dir, archive_dir)
        elif choice == "4":
            _safe(full_run, cfg, out_dir, archive_dir, True)
        elif choice == "5":
            _safe(do_backup, cfg, ["jira"], out_dir, archive_dir, download_existing=True)
        elif choice == "6":
            _safe(do_archive, cfg, out_dir, archive_dir)
        elif choice == "7":
            _safe(do_upload, cfg, archive_dir)
        elif choice == "8":
            _safe(do_test, cfg)
        elif choice == "9":
            _safe(do_validate, archive_dir)
        elif choice == "10":
            _safe(_menu_cleanup, out_dir, archive_dir)
        elif choice == "11":
            _safe(do_list, out_dir, archive_dir)
        elif choice == "12":
            _safe(do_show, cfg)
        elif choice == "13":
            _safe(do_configure, cfg)
        elif choice == "14":
            _safe(do_refresh_cookies, cfg)
        elif choice == "15":
            _safe(do_export_jenkins, cfg)
        elif choice in ("0", "q", "exit", "quit"):
            return
        else:
            ui.warn("Unknown choice.")


# ─────────────────────────── CLI ───────────────────────────

def _product_list(value: str) -> list[str]:
    """argparse type of --backup: product names in any letter case, or 'all'."""
    names = {x.strip().lower() for x in value.split(",") if x.strip()}
    unknown = sorted(names - {*PRODUCTS, "all"})
    if unknown or not names:
        raise argparse.ArgumentTypeError(
            f"{'unknown product ' + ', '.join(unknown) if unknown else 'no product given'} "
            f"- choose from jira, confluence, all")
    return [p for p in PRODUCTS if p in names or "all" in names]


def _day_count(value: str) -> int:
    """argparse type of --keep-days. A negative number would make every archive "old"."""
    if not value.strip().isdecimal():
        raise argparse.ArgumentTypeError(f"'{value}' is not a number of days")
    return int(value)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Atlassian full-instance backup (menu + CLI)",
        epilog="--backup, --archive, --upload and --notify can be combined and run in this "
               "order; every other action runs on its own. Without an action the interactive "
               "menu opens. Of the other flags only --out, --archive-dir, --env-file and "
               "--compression work there.")
    p.add_argument("--backup", metavar="LIST", type=_product_list,
                   help="Comma list: jira,confluence (or 'all')")
    p.add_argument("--archive", action="store_true", help="Archive ./out into .7z")
    p.add_argument("--upload", action="store_true", help="Upload ./archive to storage")
    p.add_argument("--notify", action="store_true", help="Send notifications")
    p.add_argument("--all", action="store_true",
                   help="Full run: backup both -> archive -> upload -> notify")
    p.add_argument("--validate", action="store_true",
                   help="Verify the archive against its manifest (sha256)")
    p.add_argument("--cleanup", action="store_true",
                   help="Remove unfinished archives and, once there is a complete one, every "
                        "file in ./out; with --keep-days also old archives")
    p.add_argument("--keep-days", type=_day_count, default=None, metavar="N",
                   help="With --cleanup: also delete archives older than N days")
    p.add_argument("--dry-run", action="store_true",
                   help="Preview steps without API calls / archiving / uploading / deleting")
    p.add_argument("--skip-existing", action="store_true",
                   help="Skip a product that already has a complete backup today")
    p.add_argument("--download-existing", action="store_true",
                   help="Jira: download the most recent existing backup instead of "
                        "triggering a new one (useful on cooldown / reruns)")
    p.add_argument("--compression", type=int, choices=range(0, 10), metavar="0-9",
                   default=None, help="7z compression level 0-9 (overrides config)")
    p.add_argument("--no-encrypt", action="store_true",
                   help="Create an unencrypted archive (ignore the archive password)")
    p.add_argument("--test-connection", action="store_true",
                   help="Test access to Jira, Confluence and the storage")
    p.add_argument("--show-config", action="store_true", help="Print config (secrets masked)")
    p.add_argument("--configure", action="store_true", help="Guided .env setup")
    p.add_argument("--export-jenkins", action="store_true",
                   help="Write jenkins-setup.groovy (Script Console: creates creds + job)")
    p.add_argument("--refresh-cookies", action="store_true",
                   help="Refresh Jira cookies + write update-jira-cookies.groovy")
    p.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Backup download dir")
    p.add_argument("--archive-dir", type=Path, default=DEFAULT_ARCHIVE, help="Archive dir")
    p.add_argument("--build-url", default="", help="Build URL for notifications")
    p.add_argument("--env-file", type=Path, default=None, help="Path to .env (default ./.env)")
    return p


# Modifiers the menu would ignore, each with an example of its use. If several were given, the
# message shows the example listed first, and always with --dry-run if that was one of them:
# whoever copies the example must not delete files instead of seeing a preview.
_NOT_IN_MENU = {
    "keep_days": "--cleanup --keep-days {keep_days}",
    "download_existing": "--backup jira --download-existing",
    "skip_existing": "--all --skip-existing",
    "no_encrypt": "--archive --no-encrypt",
    "build_url": "--all --build-url URL",
    "dry_run": "--all --dry-run",
}


def _refuse_dropped_flags(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Usage error for flags that would be dropped without a word.

    "--all --cleanup" used to clean up, take no backup and exit 0. "--dry-run" alone opened
    the menu, where files were deleted and backups started for real.
    """
    solo = [f for f in ("configure", "export_jenkins", "refresh_cookies", "show_config",
                        "test_connection", "validate", "cleanup") if getattr(args, f)]
    steps = [f for f in ("all", "backup", "archive", "upload", "notify") if getattr(args, f)]
    if solo and len(solo) + len(steps) > 1:
        flags = ", ".join(f"--{f.replace('_', '-')}" for f in steps + solo)
        parser.error(f"{flags} cannot be combined - run them one after the other")
    if args.dry_run and solo and solo[0] in ("configure", "export_jenkins", "refresh_cookies",
                                             "test_connection"):
        parser.error(f"--{solo[0].replace('_', '-')} has no --dry-run")
    ignored = [f for f in _NOT_IN_MENU if getattr(args, f) != parser.get_default(f)]
    if ignored and not solo and not steps:
        flags = ", ".join(f"--{f.replace('_', '-')}" for f in ignored)
        example = _NOT_IN_MENU[ignored[0]].format(keep_days=args.keep_days)
        if args.dry_run and "--dry-run" not in example:
            example += " --dry-run"
        parser.error(f"{flags} cannot be used in the menu - add an action flag, e.g. {example}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _refuse_dropped_flags(parser, args)
    if args.env_file and not args.env_file.exists() and not args.configure:
        ui.warn(f"{args.env_file} does not exist - using environment variables only")
    cfg = config.load(args.env_file)
    if args.compression is not None:
        cfg.archive_compression = str(args.compression)

    actionable = (args.backup or args.archive or args.upload or args.notify or
                  args.all or args.validate or args.cleanup or args.test_connection or
                  args.show_config or args.configure or args.export_jenkins or
                  args.refresh_cookies)
    if not actionable:
        menu(cfg, args.out, args.archive_dir)        # interactive
        return 0

    if args.configure:
        do_configure(cfg)
        return 0
    if args.export_jenkins:
        do_export_jenkins(cfg)
        return 0
    if args.refresh_cookies:
        return 0 if do_refresh_cookies(cfg) else 1
    if args.show_config:
        do_show(cfg)
        return 0
    if args.test_connection:
        return 0 if do_test(cfg) else 1
    if args.validate:
        return 0 if do_validate(args.archive_dir) else 1
    if args.cleanup:
        do_cleanup(args.out, args.archive_dir, args.keep_days, dry_run=args.dry_run)
        return 0
    if args.all:
        if args.backup and args.backup != list(PRODUCTS):
            ui.warn("--backup is ignored: --all backs up Jira and Confluence")
        return full_run(cfg, args.out, args.archive_dir, do_notify_step=True,
                        build_url=args.build_url, dry_run=args.dry_run,
                        skip_existing=args.skip_existing, no_encrypt=args.no_encrypt)

    # Granular step composition for pipelines.
    status = "success"
    try:
        if args.backup:
            errors = do_backup(cfg, args.backup, args.out, args.archive_dir,
                               skip_existing=args.skip_existing, dry_run=args.dry_run,
                               download_existing=args.download_existing)
            if errors:
                raise RuntimeError(f"backup failed: {', '.join(errors)}")
        if args.archive and args.backup and args.skip_existing and _nothing_new(
                args.backup, args.out, args.archive_dir):
            ui.info("Nothing new to archive - today's backups are complete")
        elif args.archive:
            do_archive(cfg, args.out, args.archive_dir, dry_run=args.dry_run,
                       no_encrypt=args.no_encrypt)
        if args.upload:
            do_upload(cfg, args.archive_dir, dry_run=args.dry_run)
    except Exception as exc:
        status = "failure"
        ui.error(str(exc))
    if args.notify:
        do_notify(cfg, status, args.archive_dir, args.build_url, dry_run=args.dry_run)
    return 0 if status == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
