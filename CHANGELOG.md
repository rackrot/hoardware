# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project aims to follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Django project scaffold with a `core` app, an htmx example partial, and Tailwind CSS through `django-tailwind`.
- Unit tests, Playwright end-to-end smoke tests and a Forgejo Actions CI workflow.
- Settings split into `config/settings/` with `django-split-settings` (base, environment, optional git-ignored `local.py`).
