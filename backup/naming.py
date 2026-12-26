"""
Render backup/archive filenames from a user template.

Templates use {token} placeholders. Available tokens:

  {product}    jira | confluence | atlassian        (what is being backed up)
  {site}       site slug derived from the URL        (e.g. "acme" from acme.atlassian.net)
  {date}       UTC date                              YYYY-MM-DD
  {time}       UTC time                              HHMMSS
  {datetime}   UTC date+time                         YYYY-MM-DD_HHMMSS
  {timestamp}  UTC epoch seconds                     1748222400
  {year} {month} {day}                               zero-padded components

Defaults reproduce the original names:
  per-product : "{product}-{date}"        -> jira-2026-05-26.zip
  archive     : "atlassian-backup-{date}" -> atlassian-backup-2026-05-26.7z

Author: David Malko. Version: see backup.__version__ (history: CHANGELOG.md).
"""
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_PRODUCT_TEMPLATE = "{product}-{date}"
DEFAULT_ARCHIVE_TEMPLATE = "atlassian-backup-{date}"

_VALID_TOKENS = (
    "product", "site", "date", "time", "datetime", "timestamp",
    "year", "month", "day",
)


def site_slug(site: str | None) -> str:
    """'https://acme.atlassian.net/wiki' -> 'acme'. Empty/placeholder -> 'site'."""
    if not site:
        return "site"
    host = urlparse(site).netloc or site
    host = host.split(":")[0]                      # drop any port
    label = host.split(".")[0]                     # first DNS label
    label = label.strip("<>").strip()              # tolerate <YOUR_SITE> placeholder
    return label or "site"


def render_name(template: str, product: str, *, ext: str = "",
                site: str | None = None, dt: datetime | None = None) -> str:
    """Render a template into a filename. A blank one means the default for `ext`.
    Raises ValueError on unknown tokens and on characters that cannot be part of a
    file name."""
    if not template.strip():
        template = DEFAULT_ARCHIVE_TEMPLATE if ext == ".7z" else DEFAULT_PRODUCT_TEMPLATE
    dt = dt or datetime.now(timezone.utc)
    values = {
        "product": product,
        "site": site_slug(site),
        "date": dt.strftime("%Y-%m-%d"),
        "time": dt.strftime("%H%M%S"),
        "datetime": dt.strftime("%Y-%m-%d_%H%M%S"),
        "timestamp": str(int(dt.timestamp())),
        "year": dt.strftime("%Y"),
        "month": dt.strftime("%m"),
        "day": dt.strftime("%d"),
    }
    try:
        name = template.format(**values)
    except (KeyError, IndexError) as exc:
        raise ValueError(
            f"Unknown token {exc} in name template '{template}'. "
            f"Valid tokens: {', '.join('{' + t + '}' for t in _VALID_TOKENS)}"
        ) from exc
    # On Windows a colon would not even fail: it opens a hidden stream of a shorter name.
    bad = [c for c in ('\\/:*?"<>|' if os.name == "nt" else "/") if c in name]
    if bad:
        raise ValueError(f"Name template '{template}' gives '{name}': "
                         f"{' '.join(bad)} cannot be part of a file name")
    return f"{name}{ext}"


def check_export_name(template: str, product: str, out_dir: Path, *,
                      site: str | None = None) -> None:
    """Find a template that cannot work before an export is started, not hours later.

    Raises ValueError for what render_name() refuses, and when the export would replace
    a file that can be the other product's: without {product} both get the same name.
    """
    now = datetime.now(timezone.utc)
    name, other = (render_name(template, p, ext=".zip", site=site, dt=now)
                   for p in (product, "other"))
    if name == other and (out_dir / name).exists():
        raise ValueError(f"{out_dir / name} is there already and can be the backup of the other "
                         f"product - add {{product}} to the name template '{template}'")
