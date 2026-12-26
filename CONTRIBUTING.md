# Contributing

## Versioning

This project uses [Semantic Versioning](https://semver.org/) (`MAJOR.MINOR.PATCH`):

| Change type | Bump | Example |
|---|---|---|
| Backward-incompatible change | MAJOR | `0.x.x` → `1.0.0` |
| New backward-compatible feature | MINOR | `0.1.x` → `0.2.0` |
| Bug fix or small improvement | PATCH | `0.1.0` → `0.1.1` |

### How to bump the version

1. **Edit `backup/__init__.py`** — the single source of truth:
   ```python
   __version__ = "0.1.1"   # update this line
   ```
   `pyproject.toml` reads the version dynamically from this attribute, so it is
   the only place to change it.

2. **Add an entry to `CHANGELOG.md`** at the top of the file:
   ```markdown
   ## [0.1.1] - YYYY-MM-DD

   ### Fixed
   - Short description of the change.
   ```
   and its link at the end of the file:
   `[0.1.1]: https://github.com/davidmalko87/jira-confluence-full-instance-backup/releases/tag/v0.1.1`

Both files must be updated together in the same commit as the change that
warrants the bump.

---

## Publishing a Release

Follow these steps in order every time a new version is ready:

### 1. Bump the version and update docs
- `backup/__init__.py` — update `__version__`
- `CHANGELOG.md` — add a new entry at the top

### 2. Commit and push
```bash
git add backup/__init__.py CHANGELOG.md
git commit -m "Bump version to X.Y.Z"
git push
```

### 3. Create a GitHub Release
- Go to **Releases → Draft a new release**
- Tag: `vX.Y.Z`
- Title: `vX.Y.Z`
- Body: paste the new section from `CHANGELOG.md`
- Click **Publish release**

### 4. PyPI publishes automatically
Pushing the `vX.Y.Z` tag triggers the **Publish to PyPI** workflow
(`.github/workflows/publish.yml`), which builds the sdist + wheel and uploads
them to PyPI via **Trusted Publishing** (OIDC — no API token in the repo).
Watch the run under the **Actions** tab; the first run may ask a maintainer to
approve the `pypi` environment.

---

## Development

```bash
pip install -e ".[dev]"                # core (requests, py7zr) + ruff and pytest, as in CI
pip install -r requirements-ui.txt     # optional: rich (nicer menu output)
ruff check .                           # rules: [tool.ruff.lint] in pyproject.toml
pytest -q
python -m backup --help
python main.py --help
```

### Ground rules

- **No secrets, ever.** Never commit real cookies, API tokens, emails, site
  URLs, or bucket/container names. Use placeholders and `.env.example`; `.env`
  is gitignored.
- **Keep core dependencies minimal** (stdlib + `requests` + `py7zr`). New cloud providers
  go in their own `requirements-<provider>.txt` and import lazily.
- **ASCII-only console output.** `rich` is optional and used for color only;
  never emit non-ASCII glyphs (they crash the legacy Windows console).
  `tests/test_source_rules.py` checks this.
- **No secrets in messages.** Text that comes from outside (response bodies,
  redirect targets, exceptions) goes through `ui.redact()` before it is printed;
  the `ui.*` functions do that themselves.
- **Tests are offline.** `tests/conftest.py` has a local web server and fakes of
  the Jira and Confluence endpoints; cloud SDKs are replaced by fake modules.
- **Jira auth uses a browser UI session** (cookies + headers). Do **not** switch
  it to API-token Basic auth — Atlassian gates that endpoint and returns
  `403 "This feature is only accessible from the UI."` See the README
  "Auth model" section.
- **Test backup/auth changes against a non-prod Atlassian instance first.**
  Atlassian's error responses are inconsistent (400 sometimes surfaces as 403).

### Exit-code convention

Backup modules run by the Jenkinsfile (`python -m backup.jira` / `backup.confluence`):

- `0` — success
- `1` — generic failure
- `2` — human action needed (refresh cookies, fix credentials)
- `3` — Jira cooldown / nothing downloaded (the Jenkinsfile's `cooldown` outcome)

The `jira-confluence-backup` console script returns only `0` (success, including a
cooldown skip) or `1` (any failure), plus `2` for a usage error (argparse, flags that
cannot be combined, and modifiers without an action flag that the menu would ignore).

---

## Adding a provider or channel

- **Storage backend:** add a function to the `BACKENDS` registry in
  `backup/upload.py` and a `requirements-<provider>.txt`. Keep the SDK import
  lazy so it stays optional, and raise on errors instead of exiting: the other
  targets and the notification still have to run.
- **Notification channel:** add a renderer to the `CHANNELS` registry in
  `backup/notify.py`. Webhook-based channels need no new dependency; email uses
  the stdlib.
