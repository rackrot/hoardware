# Contributing

Thanks for helping with hoardware. By taking part you agree to the [Code of Conduct](CODE_OF_CONDUCT.md). Contributions are licensed under GPL-3.0-or-later, the project license.

## Set up

```sh
mise install
uv sync
uv run python manage.py tailwind install
uv run python manage.py tailwind build
uv run playwright install chromium
```

## Before you open a pull request

```sh
mise run fmt     # ruff format and autofix
mise run lint    # ruff check and format check
mise run test    # unit tests
mise run e2e     # builds the CSS, then runs the Playwright tests
uv run python manage.py makemigrations --check
```

CI (`.forgejo/workflows/ci.yml`) runs the same checks.

## Guidelines

- Keep a pull request to one change, and describe what it does and why.
- Add or update tests for behavior changes. Test behavior and data, not copy, labels, layout or CSS classes.
- Use `feat:` or `fix:` for user-visible changes. The release PR (git-cliff) builds [CHANGELOG.md](CHANGELOG.md) and bumps the version from the commit types; do not edit either by hand.
- Use [Conventional Commits](https://www.conventionalcommits.org/) for commit messages.
- Commit `uv.lock` when you change dependencies, and do not edit it by hand.

## Reporting problems

Use the issue templates in `.forgejo/ISSUE_TEMPLATE/`. Report security problems privately, as described in [SECURITY.md](SECURITY.md).
