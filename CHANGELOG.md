# Changelog

## [0.9.1] - 2026-12-31

### Bug fixes

- *(mcp)* Record CSV imports as mcp
- *(mcp)* Don't block writes during a CSV preview
- *(mcp)* Apply a retried stock change only once

### Refactor

- *(mcp)* Give the request hash serialiser a fallback
## [0.9.0] - 2026-12-31

### Features

- Edit parts, categories and locations over MCP
- Add part photos over MCP
- Add a part photo from a web address
- Manage projects and the shopping list over MCP
- Import CSV over MCP

### Refactor

- *(mcp)* Tighten the new edit tools
- *(mcp)* Tighten the new photo tools
- *(mcp)* Say why the ticket upload is safe without CSRF
- *(mcp)* Size the request limit from the CSV cap
## [0.8.0] - 2026-12-31

### Features

- Add length, weight, volume, pair and pack units
- Accept amounts typed in another unit
- Change a part's unit and convert its amounts
- Track containers such as bottles
- List containers to buy on the shopping list

### Bug fixes

- Keep a part's unit while a project lists it
- Keep the page usable when the database is busy

### Refactor

- Close gaps in the container limits
## [0.7.0] - 2026-12-30

### Features

- Add contents checklists to tool kits

### Documentation

- Describe tool tracking and what the app does now
## [0.6.0] - 2026-12-30

### Features

- Add a tool flag and a Tools page
- Track maintenance jobs and their supplies
- Take tools out, return them and record condition
## [0.5.0] - 2026-12-30

### Features

- Show how to connect an AI assistant on the tokens page

### Documentation

- Make the README quick start work from a fresh clone
## [0.4.0] - 2026-12-30

### Features

- Show pcs and describe stock activity in sentences
- Flag parts as low on available stock and show it on the dashboard
- Add the new Hoardware design tokens, components and fonts
- Replace the top bar with a side menu and a phone tab bar
- Tick items off the shopping list
- Show project readiness and held lines
- Print 70 x 30 mm labels that show where the part lives
- Restyle the dashboard, locations, audit, login, tokens and data pages
- Restyle the parts pages and give each part a picture mark
- Use or add stock with one tap and show the neighbouring bins
- Offer undo right after a stock change
- Add loading states, page motion and focus handling to the new screens
- Finish the part page and tidy the remaining wording and layout gaps

### Bug fixes

- Keep quick key presses on new buttons from reloading the page

### Refactor

- Drop redundant table cell roles and label the checkbox
## [0.3.2] - 2026-12-29

### Bug fixes

- Keep the grey levels of 16-bit PNG photos
- Accept multi-picture (MPF) JPEG photos
- Reuse locations that differ only in case on stock import
- Import an untouched parts export after adding a required attribute
- Import stock exports of locations nested more than 10 deep
- Refuse part notes too long to import again
- Keep the success message after a photo action
- Make the stock import do what its preview showed
- *(labels)* Printed QR codes are no longer cropped and unscannable
- *(audit)* Refuse undos that would break location, part, attribute or photo rules
- *(photos)* Keep a thumbnail after undoing a part's first upload
- *(audit)* Only refuse an undo for problems it would itself introduce
- Show the full location path on stock rows, stock selects and label choices
- Hide emptied stock rows from locations, part pages and the location filter
- Keep the serial or note on a second receive and on a move
- Let MCP adjust_stock find the only row that still has stock
- Tell MCP callers to name the tracked item when removing stock by location
- Report short_lines from MCP check_project_availability
- Keep the note of an emptied lot when labelled stock refills it
- Show the scanned stock row even when it is empty
- Send an expired session to a working login page
- Let the admin delete a user who has created an API token
- Show BOM quantities in the part unit in the activity log
- Do not log an activity entry when a BOM quantity is unchanged
- Show the price in plain digits on the part edit form
- List categories by name
- Explain duplicate names instead of naming the database constraint
- Reach a working login page with Back after the session expired

### Documentation

- Note the memory limit large photos need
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
