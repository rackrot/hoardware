# Changelog

## [0.3.1] - 2026-12-28

### Bug fixes

- Open the locations page from the empty dashboard
## [0.3.0] - 2026-12-28

### Features

- Report errors to Sentry when SENTRY_DSN is set
## [0.2.0] - 2026-12-28

### Features

- Support PostgreSQL

### Bug fixes

- Send session and CSRF cookies only over https behind an https base URL

### Documentation

- Describe the container deployment
## [0.1.0] - 2026-12-18

### Features

- Scaffold Django project with htmx, Tailwind and Playwright e2e
- Serve static files with WhiteNoise
- Add project foundation slice S0
- Add API tokens (S3)
- Add MCP transport spike (S4)
- Add audit recorder and middleware (S2)
- Add inventory and project models (S1)
- Add photo processing, service and purge command (S18)
- Add catalog and location services (S5)
- Add stock service and verify_stock command (S6)
- Add project lifecycle, reservations and availability (S7)
- Let htmx swap validation, conflict and busy responses
- Add projects UI (S10)
- Add photo serving and gallery UI (S19)
- Add locations UI (S9)
- Add catalog UI (S8)
- Add dashboard (S15)
- Add shopping list (S11)
- Add QR labels and scan page (S13)
- Add CSV import and export (S12)
- Add audit log UI and undo (S14)
- Add MCP tools and real token auth (S16)

### Bug fixes

- Reject lone-surrogate token input instead of raising
- Harden MCP write guard and add transport tests (S4)
- Derive audit changes from the database at exit (S2)
- Bound decimal attributes and quantity columns (S1)
- Harden photo processing and purge (S18)
- Tighten catalog and location service edge cases (S5)
- Bound adjust deltas and validate after write check (S6)
- Simplify line updates and add update_project (S7)
- Icons, alerts and coverage for projects UI (S10)
- Enforce upload cap before parsing and fix thumb caching (S19)
- Clearer location pickers and htmx error handling (S9)
- Htmx errors, location labels and filter robustness (S8)
- Neutralize CSV formulas behind leading blanks
- Align dashboard low-stock rule with plan (S15)
- Dashboard attention ordering and test coverage (S15)
- Shopping list labels, sorting and export (S11)
- Label ids parsing, camera cleanup and real routes (S13)
- Import confirm race, invertible escaping, row cap and codeless rows (S12)
- Audit filters, undo hardening and fidelity (S14)
- Stop part picker load from replacing the project BOM
- MCP import order, add_part summary and strict inputs (S16)
- Default DEBUG off and tighten CI
- *(ci)* Add ruff to the dev dependency group
- *(ci)* Install the Playwright browser without --with-deps
- *(ci)* Run e2e in the Playwright container image on dind
- *(ci)* Use the Playwright node image for the e2e container
- Update Django to 6.1.4 for CVE-2026-132092

### Documentation

- Add license, community files and issue and PR templates
- Add project vision and build plan
- Add part photos slices and approved packages to plan
- Add initial design standard
- Record S1 quantity bounds in plan
- Note proxy body limit for photo uploads
- Anchor stock rows and note QR base URL
- Record as-built deviations and known limits in plan
- Add AGENTS.md for coding agents
- CHANGELOG.md and the version now come from the release PR
- Describe models and API-token auth in README
