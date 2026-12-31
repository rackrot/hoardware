<p align="center">
  <img src="assets/hoardware-logo.svg" alt="hoardware logo" width="160">
</p>

# hoardware

A Django web app that uses htmx for partial page updates and Tailwind CSS for styling, backed by SQLite (PostgreSQL in production).

> [!NOTE]
> Early development. The app is still being built; see [docs/PLAN.md](docs/PLAN.md).

## What exists

- **Parts**: categories with their own attributes, photos, stock per location, and a minimum that marks a part as low.
- **Tools**: things you keep rather than use up. Where each lives, who has it, its condition, maintenance jobs with the supplies they use, and contents checklists for kits.
- **Projects**: parts lists that reserve stock and consume it when the project is done.
- **Shopping list**: what projects, minimums and maintenance jobs need and you do not have.
- **Locations, labels and scanning**: nested storage places and printable QR labels.
- **Data**: CSV import and export, and an audit trail of changes with undo.
- **MCP endpoint** (`/mcp`, `mcp_endpoint/`) for AI assistants, authenticated with the API tokens you create in the app.

Built with Django 6.1 (`config/`; apps `core`, `accounts`, `inventory`, `projects`, `shopping`, `audit`), htmx 2.0.11 vendored under `core/static/core/` (no CDN) with `django-htmx`, and Tailwind CSS 4 via `django-tailwind` (`theme`). SQLite by default, PostgreSQL in production. Tests are pytest tests in each app and Playwright end-to-end tests in `tests/e2e/`.

## Requirements

[mise](https://mise.jdx.dev) pins Python 3.15.2, Node.js 26 and uv 0.13.7 (see `mise.toml`, locked in `mise.lock`; run `mise lock` after changing a pin). ruff is a dev dependency installed by `uv sync`. Node.js and npm are needed to build the CSS.

## Quick start

```sh
mise trust && mise install
export DJANGO_DEBUG=true   # debug is off by default; local development only
uv sync
uv run python manage.py tailwind install
uv run python manage.py tailwind build
uv run python manage.py migrate
uv run python manage.py createsuperuser
uv run uvicorn config.asgi:application --reload   # not runserver: it has no /mcp
```

Open <http://127.0.0.1:8000/> and log in. While editing templates, run `mise run css` in a second terminal to rebuild the CSS on change.

To connect an AI assistant over MCP, create a token under **Tokens**; that page shows the command and settings to use.

## Configuration

Settings read these environment variables; `.env.example` lists them. Django does not load `.env` itself, so export the variables in your shell.

| Variable | Default | Purpose |
| :- | :- | :- |
| `DJANGO_DEBUG` | `false` | Debug mode. Set `true` for local development only. |
| `DJANGO_SECRET_KEY` | none | Required unless `DJANGO_DEBUG=true` (which falls back to an insecure dev key). |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1,[::1]` | Comma-separated host names. |
| `DJANGO_DB_HOST` | empty | Set it to use PostgreSQL; empty means SQLite. |
| `DJANGO_DB_PORT`, `DJANGO_DB_USER`, `DJANGO_DB_PASSWORD` | empty | PostgreSQL connection (CloudNativePG app secret keys `port`, `user`, `password`; `host` and `dbname` feed `DJANGO_DB_HOST` and `DJANGO_DB_NAME`). |
| `DJANGO_DB_NAME` | `db.sqlite3` | SQLite file, relative to the repo root; with `DJANGO_DB_HOST`, the database name (required). |
| `DJANGO_MEDIA_ROOT` | `media` | Uploaded photos, relative to the repo root (absolute overrides). |
| `HOARDWARE_BASE_URL` | empty | Public base URL printed into QR labels and into the MCP photo upload link (which does not work without it). Set it for real use: when empty, labels use the request host, and with a wildcard `ALLOWED_HOSTS` a forged Host header would end up in printed codes. Phone cameras open the label URL directly (`/s/<code>/`), so the phone must reach this address. |
| `HOARDWARE_CURRENCY` | `USD` | Currency for part prices. |
| `HOARDWARE_PHOTO_*` | see `.env.example` | Photo size, count and purge limits. |
| `SENTRY_DSN` | empty | Sentry error monitoring; empty disables it. |
| `SENTRY_ENVIRONMENT`, `SENTRY_RELEASE` | SDK default, `hoardware@<version>` | Tags on Sentry events. |
| `SENTRY_TRACES_SAMPLE_RATE` | `0.1` | Share of requests traced. |

## Deploy notes

- Run `uv run python manage.py collectstatic --noinput` on every deploy; WhiteNoise serves only `STATIC_ROOT`.
- Set a request body limit on the reverse proxy (for example `client_max_body_size 12m` in nginx). Under ASGI, Django buffers the whole upload before the photo size check runs.
- Serve with `uv run uvicorn config.asgi:application` (required for `/mcp`; `runserver` is WSGI only).
- Back up the database and `DJANGO_MEDIA_ROOT` together. With PostgreSQL, back up the database first and the media after it, so every photo row in the backup has its file.
- Give the app a 2Gi memory limit: large PNG and WebP photos need it to process.
- Set `DJANGO_MEDIA_ROOT` (and, on SQLite, `DJANGO_DB_NAME`) to persistent paths.
- With `SENTRY_DSN` set, allow egress to `sentry.homelab.monster:443`.

### Container image

A release publishes `git.voidrot.dev/rackrot/hoardware:vX.Y.Z` (scanned and signed) and opens a pull request on `homelab/hoardware-deploy` that pins its digest; merging it deploys. It serves <https://hoardware.homelab.monster> (LAN only) from the manifests in that repo.

- The image runs uvicorn on port 8000 as uid 1000; static files are already collected. Migrate in an initContainer: `python manage.py migrate --noinput`.
- With a read-only root filesystem, mount writable `/data/media` (uploaded photos, persistent), `/app/var` (CSV previews) and `/tmp`.
- Set `HOARDWARE_BASE_URL` to the https URL (it also makes the session and CSRF cookies `Secure`), and `FORWARDED_ALLOW_IPS` to cover the gateway's addresses; otherwise logins fail the CSRF origin check.
- Probes: `GET /accounts/login/` with a `Host` header from `DJANGO_ALLOWED_HOSTS`.

## Development

| Task | Command |
| :- | :- |
| Dev server | `mise run dev` |
| CSS watcher | `mise run css` |
| Unit tests | `mise run test` |
| E2E tests | `mise run e2e` (first run `uv run playwright install chromium`) |
| Lint and format check | `mise run lint` |
| Format and autofix | `mise run fmt` |

See [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.

## Project files

[CHANGELOG](CHANGELOG.md) | [Contributing](CONTRIBUTING.md) | [Code of conduct](CODE_OF_CONDUCT.md) | [Security](SECURITY.md) | [Support](SUPPORT.md)

## License

GPL-3.0-or-later. See [LICENSE](LICENSE). Copyright (C) Buck Brady.
