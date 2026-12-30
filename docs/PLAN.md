# hoardware build plan

Source of truth for product decisions: `docs/VISION.md` (not re-litigated here). Stack is fixed: Django 6.1, SQLite (production uses PostgreSQL: owner decision, supersedes "SQLite only", see 2.4), htmx (vendored 2.0.11), django-tailwind, pytest + pytest-playwright, Python 3.15.

Scaffold today (read this session): `config/settings/{base,environment}.py` via django-split-settings (apps: contenttypes, whitenoise.runserver_nostatic, staticfiles, tailwind, theme, django_htmx, core; **no** auth, sessions, messages or admin yet; WhiteNoise middleware, `STATIC_ROOT = BASE_DIR / "staticfiles"` and `STORAGES` with `FileSystemStorage` as `default` are already in place, and WhiteNoise serves static files only, never uploads), `core` (home view plus an example htmx partial), `theme/templates/base.html`, `tests/e2e` (live_server smoke tests, `DJANGO_ALLOW_ASYNC_UNSAFE`), CI (`checks` runs `pytest core` only; `e2e` runs `pytest tests/e2e`), `mise.toml` tasks, ruff rules `E F I UP B DJ S SIM`.

## 1. Outcome and definition of done

A logged-in maker can catalog parts with per-category attributes and photos, hold stock in a nested location tree, build projects with a bill of materials (BOM), reserve stock, see shortfalls and a shopping list, complete or cancel projects, import/export CSV, print and scan QR labels, review and undo changes in the audit log, mint revocable per-user API tokens, and drive the same workflows from an MCP client over HTTP.

Done when all of these hold:

- `uv run ruff check`, `ruff format --check`, `manage.py check`, `makemigrations --check --dry-run`, `pytest -m "not e2e"` and `pytest tests/e2e` pass in CI.
- The invariants in 2.4 hold under the concurrency test (threads, file-backed SQLite) and the randomized `verify_stock` property test.
- Every state-changing service call writes exactly one `AuditEvent` with before/after values, and undo restores prior state or refuses with a conflict list.
- A read-only token cannot change anything through MCP, enforced at the tool layer and again in the service layer.
- Every VISION.md section maps to a slice below (map in section 5).

Testing taste (from the owner's rules, applies to every slice): test behavior, persisted data, validation, authorization and side effects. Never assert copy, labels, layout, element order or CSS classes. Browser tests select by `data-testid`.

## 2. Architecture and data model

### 2.1 Django apps

| App | Owns |
| --- | --- |
| `core` (exists) | Dashboard, base nav, htmx helpers, shared template tags, quantity form field/widget |
| `accounts` | Login/logout (Django built-ins), `ApiToken` model, token create/revoke UI, token verification function |
| `inventory` | `Category`, `AttributeDefinition`, `PartType`, `PartPhoto`, `Location`, `StockItem`; services `catalog`, `stock`, `locations`, `photos`; units; CSV; labels/scan; photo serving; catalog and location UI |
| `projects` | `Project`, `ProjectLine` (BOM + hold + consumed), `Consumption`; services for lifecycle, reservations, availability; project UI |
| `shopping` | `ShoppingTick` only. Computed shopping list (service + view) with shared ticks |
| `audit` | `AuditEvent`, `AuditChange`, actor context, recorder, undo engine, audit UI |
| `mcp_endpoint` | MCP server, token-auth ASGI wrapper, tools. (Named to avoid shadowing the SDK package `mcp`.) |

Rules: views and MCP tools never write models directly. All writes go through `inventory/services/*` and `projects/services/*`, which run in a transaction and record audit changes. Admin is **fully read-only** for `inventory`, `projects`, `audit` and `accounts.ApiToken` (no add, change or delete, no inlines), because any admin write would bypass the invariants and the audit log; it stays editable only for users and groups. Categories, attribute definitions and everything else are edited through the web UI and services.

### 2.2 Models

Quantities are **integers in base units** (see 2.3). Every model has `id` (BigAutoField default) and `created_at`/`updated_at` unless noted.

`inventory`

- `Category`: `name` (unique, CI via `UniqueConstraint(Lower("name"))`), `description`.
- `AttributeDefinition`: `category` FK (CASCADE), `key` (slug, immutable after create), `label`, `type` in {text, integer, decimal, choice, bool}, `choices` JSON list (only for choice), `required` bool, `position` int. Unique `(category, key)`.
- `PartType`: `category` FK (PROTECT), `name`, `unit` in {count, g, m}, `tracked_individually` bool (spools, boards: one `StockItem` per physical thing; locked once stock exists), `attributes` JSONField (default `dict`), `min_stock` BigInteger null, `notes`, `supplier_url` URL null (http/https only), `price_micros` BigInteger null (price per one display unit: 1 piece, 1 g or 1 m, in millionths of the currency in `settings.HOARDWARE_CURRENCY`), `on_hand` BigInteger default 0, `reserved` BigInteger default 0, `code` (label code, 2.2 note). Unique `(category, name)` case-insensitive.
  - CHECKs: `on_hand >= 0`, `reserved >= 0`, `reserved <= on_hand`, `on_hand <= MAX_TOTAL`, `min_stock IS NULL OR min_stock >= 0`. (`MAX_TOTAL = 10**17`, `MAX_QUANTITY = 10**15`, both in `inventory/units.py`. SQLite silently turns integer overflow past 2^63 into REAL, so the upper-bound CHECK is what keeps the counters exact integers; inputs above `MAX_QUANTITY` are rejected at parse time.) As built (S1): the same bound applies as a CHECK to `ProjectLine.quantity` and `Consumption.quantity` (1 to `MAX_QUANTITY`), `min_stock`, `initial_quantity` and `price_micros` (null or 0 to `MAX_QUANTITY`); decimal attributes are limited to 30 digits and an exponent of about 1e30.
- `PartPhoto` (details in 2.7): `part_type` FK (CASCADE), `file` and `thumb` (`FileField`, storage-relative names), `sha256`, `bytes`, `width`, `height`, `caption` (max 200, blank), `position` int, `is_primary` bool, `removed_at` null (soft delete), `created_at`. Partial `UniqueConstraint(fields=["part_type"], condition=Q(is_primary=True, removed_at__isnull=True))` allows at most one live primary, and `UniqueConstraint(part_type, sha256, condition=Q(removed_at__isnull=True))` rejects a duplicate image on the same part. Photos belong to part types only (2.7).
- `Location`: `parent` FK self (PROTECT, null for roots), `name`, `path` (materialized `"/<id>/<id>/"`, set in `save()` after the id exists, rewritten for the subtree on move by the locations service), `code`. Unique `(parent, name)` plus a partial unique on `name` where `parent IS NULL`. A data migration creates the root `Unsorted` location; `StockItem.location` is non-null so unique-per-location rules do not hit SQLite's NULL-distinct behavior.
- `StockItem`: `part_type` FK (PROTECT), `location` FK (PROTECT), `quantity` BigInteger (remaining amount), `initial_quantity` BigInteger null (for instances: full spool), `label` text (free text, serial or note), `is_instance` bool (copied from `PartType.tracked_individually` on create, immutable), `code`.
  - CHECKs `quantity >= 0` and `quantity <= MAX_QUANTITY`. Partial `UniqueConstraint(part_type, location, condition=Q(is_instance=False))`: bulk stock is one lot per part per location, instances are many.
  - Depleted rows stay at `quantity=0` (hidden by default). Never deleted, so labels and undo stay valid.
- Label codes: `code` = prefix letter (`P`, `L`, `I`) + 8 chars of crypto-random base32, unique, generated at create. QR labels encode `{HOARDWARE_BASE_URL}/s/<code>/`. Codes survive CSV round trips.

`projects`

- `Project`: `name`, `description`, `status` in {planned, active, done, cancelled} (DB CHECK on the set), `completed_at` null.
- `ProjectLine`: `project` FK (CASCADE), `part_type` FK (PROTECT), `quantity` (needed, > 0), `reserved` (held now, >= 0), `consumed` (>= 0). Unique `(project, part_type)`. CHECKs: `reserved <= quantity`, `reserved + consumed <= quantity`.
  - Reservation is these two columns on the BOM line. A line's hold counts only while its project is planned or active (Done sets `reserved=0, consumed=n`; Cancelled sets `reserved=0`). Rejected: a separate `Reservation` table (more joins and a second row to keep in step, no extra capability).
- `Consumption`: `line` FK (CASCADE), `stock_item` FK (PROTECT), `quantity` > 0. Written when a project completes; records which physical items were drawn down.

`audit`

- `AuditEvent`: `at`, `user` FK null (SET_NULL), `username` text (snapshot), `token_id` BigInteger null and `token_name` text (plain fields, not an FK, so token deletion never touches history), `source` in {web, mcp, import, system}, `action` text (`stock.adjust`, `project.complete`, ...), `summary` text, `undoes` FK self null, `undone_at` null, `undone_by` FK self null.
- `AuditChange`: `event` FK, `seq`, `model` ("inventory.StockItem"), `object_id`, `op` in {create, update, delete}, `before` JSON null, `after` JSON null. `update` stores only the changed fields. `delete` stores the full row in `before`.

`accounts`

- `ApiToken`: `user` FK (CASCADE), `name`, `prefix` (8 chars, unique), `key_hash` (SHA-256 hex of the full token), `read_only` bool default False, `created_at`, `last_used_at` null, `expires_at` null, `revoked_at` null. Token format `hw_<prefix>_<43 urlsafe chars>`, shown once at creation. SHA-256 is correct here (tokens are 256-bit random, so a slow hash adds nothing). Verify by prefix lookup then `hmac.compare_digest`; reject revoked, expired and inactive users; update `last_used_at` at most once a minute (avoids a write per MCP read on SQLite).

### 2.3 Attributes, units, number types

**Attributes: JSONField on `PartType` plus `AttributeDefinition` rows per category (recommended).**

- Validation lives in `inventory/attributes.py` (`validate(category, raw) -> dict`): unknown keys rejected, required enforced, types coerced. Decimal attribute values are stored as strings (never floats). Used by forms, CSV and MCP so all three agree.
- Search/filter: Django JSONField lookups (`attributes__thread="M3"`) compile to `json_extract` on SQLite. A shop has thousands of rows, so a scan is fine. Add an expression index later only if measured slow.
- Schema change rules: keys are immutable (label is editable); a type change is refused while any part has a value for it; deleting a definition hides but does not strip stored values.
- Trade-off vs EAV: EAV gives typed columns and per-attribute indexes but turns every filter into a join, makes forms, CSV and audit snapshots clumsy, and buys nothing at this scale. A single free-form JSON blob with the schema also in JSON was rejected because the admin and UI forms are simpler with schema rows.

**Units and numbers: integer base units, never float or `DecimalField`.**

- `inventory/units.py`: `SCALE = {"count": 1, "g": 1000, "m": 1000}` (grams stored as milligrams, meters as millimeters). `parse_quantity(text|Decimal|int, unit) -> int` rejects floats, negatives where not allowed, values above `MAX_QUANTITY`, and more fractional digits than the scale allows. `format_quantity(int, unit) -> str` trims trailing zeros.
- Why: SQLite stores `DecimalField` as NUMERIC/REAL, so `SUM()` returns floats and CHECK constraints compare inexact values. Integers keep SUM and CHECK exact.
- All APIs (services, forms, CSV, MCP) take display decimals as strings and convert once at the boundary.

### 2.4 Stock accounting invariants

Definitions, per part type `P`:

- `on_hand(P) = SUM(StockItem.quantity)` (cached in `PartType.on_hand`).
- `reserved(P) = SUM(ProjectLine.reserved)` over lines of planned or active projects (cached in `PartType.reserved`).
- `available(P) = on_hand - reserved`.

Invariants:

1. `StockItem.quantity >= 0` (DB CHECK).
2. `PartType.on_hand == SUM(StockItem.quantity)` and `PartType.reserved == SUM(line.reserved)` for planned/active projects; lines of done/cancelled projects have `reserved == 0` (maintained only by services; verified by `manage.py verify_stock`, which exits non-zero on drift).
3. `0 <= reserved <= on_hand` (DB CHECK on `PartType`). Reserving beyond available, or lowering stock below the reserved amount, fails with an `IntegrityError` that the service maps to `InsufficientStock` / `ReservedStock` (error names the holding projects).
4. Per line: `reserved + consumed <= quantity`.
5. Stock removed from instances only via a service call that writes the same transaction's `PartType.on_hand` update and an audit change.

Reserving vs instances: a reservation holds an **amount against the part-type total**, never a specific spool or lot. Instances can be consumed, moved or recounted freely as long as invariant 3 holds.

What "consume" does (project Done, one transaction, all lines or none). Per line, with the part's counters read inside the transaction:

- `outstanding = line.quantity - line.consumed`; `held = line.reserved` (already counted in `PartType.reserved`); `missing_hold = outstanding - held`.
- `topup = missing_hold` if `missing_hold <= available(P)`; otherwise raise `ShortfallError([(part, missing_hold - available)])` unless `allow_partial=True`, in which case `topup = available(P)`. The top-up is never persisted as a reservation; it is consumed in the same step.
- `consume = held + topup` (may be less than `outstanding` only with `allow_partial`; skip the line when `consume == 0`).
- Allocate exactly `consume` across the part's `StockItem`s with `quantity > 0`, ordered `quantity ASC, id` (finish the partial spool or smallest lot first); decrement each and write one `Consumption(line, stock_item, quantity)` per touched item. The rows must sum to `consume`; assert it.
- Update the part with **one** statement `update(on_hand=F("on_hand")-consume, reserved=F("reserved")-held)`. After it, `reserved' <= on_hand'` holds because `topup <= available`, and the CHECK is never transiently violated.
- Set the line `reserved=0, consumed=consumed+consume`. The project becomes `done` with `completed_at`.

Cancelled: per line `PartType.reserved -= line.reserved` and `line.reserved = 0`; no stock moves.

Cancelled: set `reserved=0` on lines, `PartType.reserved -= held`. No stock moves.

Concurrency on SQLite:

- `DATABASES["default"]["OPTIONS"] = {"transaction_mode": "IMMEDIATE", "timeout": 20, "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;"}` (documented Django SQLite options; `ATOMIC_REQUESTS` stays off, which Django recommends with IMMEDIATE). `transaction.atomic()` then takes the write lock at `BEGIN`, so read-check-write sequences are serialized and never hit the deferred-upgrade `SQLITE_BUSY` deadlock.
- `select_for_update()` is a no-op on SQLite and is not relied on.
- Each service function is one short `transaction.atomic()` that re-reads the rows it checks inside the transaction. No network calls or template rendering inside.
- The CHECK constraints are the backstop if a service bug skips a check.
- `OperationalError: database is locked` after the timeout maps to HTTP 503 (web) or a tool error (MCP). No silent retry.
- Tests run on a file-backed SQLite test DB (`DATABASES["default"]["TEST"]["NAME"]`) so WAL and IMMEDIATE behave as in production.
- Deployment assumption: one host, one SQLite file, any number of worker processes. Superseded for production, see below.

Production runs on PostgreSQL (CloudNativePG, set by `DJANGO_DB_HOST`); SQLite stays for local development, agent pods and e2e. `config/postgresql` keeps the rule above: every outermost `transaction.atomic()` takes one transaction-scoped advisory lock at `BEGIN`, with the same 20 s timeout, so services need no change. Autocommit writes do not wait for that lock (SQLite's would): keep every read-check-write inside `atomic()`.

### 2.5 Project lifecycle

States Planned, Active, Done, Cancelled. Allowed: Planned to Active, Done or Cancelled; Active to Planned, Done or Cancelled. Done and Cancelled are terminal (reopen is only via audit undo). The BOM is editable only while planned or active; lowering a line's `quantity` below its `reserved` releases the excess in the same transaction. Reserving is an explicit action ("reserve all available" or per line); it never over-reserves and a short project simply holds less than it needs.

Availability check (read-only, `projects/services/availability.py`): per line, `shortfall = max(0, (quantity - consumed) - (line.reserved + available(P)))`, where `available(P)` already excludes every project's holds, this project's included (so this project's own hold is added back once).

Shopping list (`shopping/services.py`, computed; only ticks are stored): per part type, `demand = SUM(quantity - consumed - reserved)` over lines of planned/active projects; `to_buy = max(0, demand + (min_stock or 0) - available(P))`, with a per-project breakdown and an estimated cost from `price_micros`. A row can be ticked: `shopping.ShoppingTick(part, amount)`, shared by all users and not audited. It shows ticked only while `to_buy <= amount`, and arriving stock (receive, positive adjustment, import) deletes it. Low stock flag is `on_hand - reserved < min_stock` (dashboard, parts list and MCP `low_stock`).

### 2.6 Audit recording and undo

- `audit/context.py` (created in S0 so every slice shares one contract): frozen dataclass `ActorContext(user_id: int | None, username: str, token_id: int | None, token_name: str, source: str, read_only: bool)` (plain values, so the recorder never touches the ORM to learn the actor), a `ContextVar`, `actor()` (returns the current context or `ActorContext(None, "system", None, "", "system", False)`) and `use_actor(ctx)` context manager. Set by `audit.middleware.AuditContextMiddleware` (web) and by the MCP wrapper.
- `audit/recorder.py`: transaction-scoped. `with audit_action("stock.adjust", summary) as a:` joins an already-open action in the same thread (a `ContextVar` stack), so nested services (CSV import calling `stock.receive`, MCP `add_part` calling catalog then stock) produce **one** event; inner action names and summaries are ignored. Inside, `a.track(obj)` before mutating (first snapshot per `(model, pk)` wins), `a.created(obj)` after create, `a.deleted(obj)` before delete. Changes coalesce to one `AuditChange` per `(model, pk)` per event (first `before`, last `after`, op create+update stays create, create+delete cancels out). The outermost exit refreshes tracked objects, diffs changed fields only, writes the `AuditEvent` and `AuditChange` rows inside the caller's transaction, and writes nothing if nothing changed or if an exception is propagating. `a.require_write()` raises `PermissionDenied` when `actor().read_only`; every service entry point calls it first.
- `audit/undo.py`: `undo(event)` in one `transaction.atomic()`; it computes the full inverse first, then applies it, and any failure raises `UndoConflict` (listing rows) and rolls everything back.
  - Reversal rule is per model and field, not per field name. `DELTA_FIELDS = {"inventory.StockItem": {"quantity"}, "inventory.PartType": {"on_hand", "reserved"}, "projects.ProjectLine": {"reserved", "consumed"}}` revert by delta (`current - (after - before)`), so unrelated later changes to the same counter do not conflict. Every other field, including `ProjectLine.quantity` (BOM demand), reverts by compare-and-set (current must equal `after`, else conflict).
  - Each row is restored with one `UPDATE` setting all its changed fields together (delta fields as `F()` expressions), because SQLite CHECKs are immediate and per-row. Rows are processed in reverse order of first touch.
  - Undoing a `create` is allowed only if the row still equals its recorded `after` and `django.contrib.admin.utils.NestedObjects` collection of the row shows no related object that was not itself created by the same event (otherwise later work would be cascaded away: conflict). Undoing a `delete` re-creates the row with its original pk and full `before` values.
  - Success writes `AuditEvent(action="undo", undoes=event)` (through the same recorder, so the undo itself is auditable) and sets `undone_at`/`undone_by` on the original; a second undo of an event is refused. Undoing an undo event is allowed (it is an ordinary event).
- Admin edits are not audited because admin is read-only for audited models (2.1).
- Undo and files: before applying an inverse, `undo` checks that every `FileField` value on each row it will leave live (restored, re-created or updated) still exists in `default_storage`, and raises `UndoConflict` ("file missing") if not. This is generic (no photo-specific code in `audit`).
- Undo and service rules: `undo` raises `UndoConflict` for cached stock counter drift and for a unit or tracking revert once stock exists. It also raises it when applying would newly break one of these (violations already there do not block): a stored attribute value valid for its definition; the per-part live photo limit; every `Location.path` matching its parent's (which also rules out a cycle).

### 2.7 Part photos

Decision (from the owner): photos of parts, stored on local disk for now behind Django's `STORAGES["default"]` (`FileSystemStorage`), so S3-compatible storage is a settings swap later. All file access goes through `default_storage` (`save`, `open`, `delete`, `exists`), never `os.path` or `.path`.

Scope: part types only. Instances (spools, boards) show the part's photos. Per-instance photos would earn their keep only for visually distinct individual items; `PartPhoto` can grow a nullable `stock_item` FK in a later migration if wanted. Recommended: no for v1.

Limits (settings with defaults, defined in S0): upload at most `HOARDWARE_PHOTO_MAX_BYTES = 10 MiB`; at most `HOARDWARE_PHOTO_MAX_SIDE = 8000` px per side and `HOARDWARE_PHOTO_MAX_PIXELS = 50_000_000`; at most `HOARDWARE_PHOTO_MAX_PER_PART = 8` live photos (checked inside the write transaction, which `IMMEDIATE` serializes); caption at most 200 characters.

Processing (`inventory/photos.py`, pure functions, runs before any DB write):

1. Read at most `max_bytes + 1` bytes from the upload; more than `max_bytes` is rejected without decoding.
2. `PIL.Image.open` on the bytes, `Image.MAX_IMAGE_PIXELS = HOARDWARE_PHOTO_MAX_PIXELS`; `Image.DecompressionBombError` is a rejection. Format must be one of JPEG, PNG or WEBP by Pillow's detected `format` (the client filename and Content-Type are never trusted or stored); a multi-picture JPEG (`MPO`) counts as JPEG and only its first picture is kept. GIF, SVG, HEIC, animated images (`n_frames > 1`) and everything else are rejected (SVG in particular is a script vector).
3. `ImageOps.exif_transpose`, convert to RGB (or RGBA when the source has alpha), downscale so the long edge is at most `HOARDWARE_PHOTO_STORE_SIDE = 2048`, and **re-encode as WebP** (quality 85) into a fresh image object. Re-encoding drops all metadata, so EXIF, GPS and ICC blocks are stripped by construction. A thumbnail with long edge `HOARDWARE_PHOTO_THUMB_SIDE = 320` is encoded the same way. The original is not kept.
4. Output names are `photos/<uuid4 hex[0:2]>/<uuid4 hex>.webp` and `..._thumb.webp`, generated server side. Uploaded names never reach the storage, DB or headers.
5. `sha256` of the stored (re-encoded) bytes is saved for duplicate detection and ETags.

Serving (S19): `/photos/<id>/` and `/photos/<id>/thumb/` are normal Django views under the existing `LoginRequiredMiddleware`; no anonymous access. The view loads the live photo (removed photos are 404), opens the file through `default_storage.open`, and returns a `FileResponse` with `Content-Type: image/webp`, `X-Content-Type-Options: nosniff`, `Cache-Control: private, max-age=86400`, `ETag: "<sha256>-<variant>"` honoring `If-None-Match` with 304, and `Vary: Cookie`. `GET /photos/part/<part_id>/thumb/` serves the primary thumbnail or a static placeholder SVG so list pages never show a broken image. There is deliberately **no** `MEDIA_URL` route, no `static()` helper and no WhiteNoise for media: WhiteNoise serves only `STATIC_ROOT`, and uploads are reachable only through the authenticated views. Later option, not built: when an env setting such as `HOARDWARE_MEDIA_ACCEL_REDIRECT=/_protected_media/` is present, the view returns an empty response with `X-Accel-Redirect` (nginx) or `X-Sendfile` after the same auth check; with S3 storage the view would redirect to a short-lived presigned URL instead.

Config: `MEDIA_ROOT` is `BASE_DIR / os.environ.get("DJANGO_MEDIA_ROOT", "media")` (an absolute path in the env var overrides the base, same as `DJANGO_DB_NAME`), kept outside `STATIC_ROOT`, with `media/` git-ignored. Tests use a per-test temporary `MEDIA_ROOT` (autouse fixture from S0).

Audit and undo: photo add, remove, set-primary, reorder and caption edit go through `inventory/services/photos.py` inside `audit_action`, so each is one undoable event.

- Add: files are written to storage first (uuid names cannot collide), then one transaction creates the row and records the change. If the transaction fails, the new files are deleted in the error path.
- Remove is a **soft delete**: set `removed_at` (and promote the next live photo to primary, tracked in the same event). Files stay on disk, so undo is the generic compare-and-set on `removed_at` and restores the photo with no file work.
- Undoing an add deletes the row (a `create` revert) and leaves the files orphaned; undoing that undo re-creates the row, which the generic FileField existence check in `undo` allows only while the files still exist.
- `manage.py purge_photos [--days N]` (default `HOARDWARE_PHOTO_PURGE_DAYS = 30`) hard-deletes rows with `removed_at` older than N days together with their files, and deletes files under `photos/` that no row references and that are older than N days. It is manual or cron, not automatic; `--dry-run` lists what it would delete. The same N is used for both so an undo window of N days is guaranteed for removals and for undone adds.
- `delete_part_type` refuses with `InUse` while live photos exist (remove them first). Soft-removed rows cascade away with the part; their files fall to `purge_photos`.

CSV: photos are excluded from import and export (binary, and re-linking by filename would reopen the user-supplied-name problem). Part rows round-trip without photos; say so on the `/data/` page and in the README.

MCP: `get_part` returns photo metadata only (`id`, `caption`, `is_primary`, `width`, `height`, and the web path `/photos/<id>/` for a human). No image bytes and no upload tool in v1 (uploads need multipart or large base64 payloads, and an audit entry would carry no meaningful before/after). Possible later: a read tool returning a thumbnail as an MCP image content block.

Ops: the media directory is state. Back it up together with the SQLite file (`db.sqlite3`, its `-wal` file via `sqlite3 .backup` or by copying all three while idle) and restore both from the same moment; a DB restored without its media gives broken photo links that the views answer with 404 and the placeholder.

## 3. MCP endpoint design

SDK: the official `mcp` package, **2.3.0** (stable on PyPI; v2 renamed `FastMCP` to `MCPServer`, import `from mcp.server import MCPServer`). Sources checked: py.sdk.modelcontextprotocol.io v2 pages for ASGI mounting, authorization, tools and running. Context7 was not available in this session, so these are doc-site reads; slice S4 is a spike that proves each assumption below before any tool is written.

Transport and mounting:

- Streamable HTTP, `stateless_http=True`, `json_response=True` (one request, one JSON body, no session state, plain POSTs are testable with httpx). These options are passed to `mcp.streamable_http_app(...)` for a mounted app (v2 moved transport options off the constructor); S4 confirms the exact argument names against the installed package.
- Endpoint is `POST /mcp`. `config/asgi.py` becomes a small ASGI dispatcher: `lifespan` scope runs `mcp.session_manager.run()` (a mounted sub-app's own lifespan never runs, so the host must); http paths `/mcp` go to `token_auth(mcp_app)`; everything else goes to `get_asgi_application()`. In DEBUG wrap Django in `ASGIStaticFilesHandler`.
- Django's `runserver` is WSGI, so `/mcp` only exists under `uvicorn config.asgi:application` (new dev dependency `uvicorn`, new `mise run serve` task). Docs say so.
- `TransportSecuritySettings(allowed_hosts, allowed_origins)` is built in `mcp_endpoint/asgi.py` from settings: hosts are each `settings.ALLOWED_HOSTS` entry plus `<entry>:*`; origins are `http://<h>`, `https://<h>`, `http://<h>:*`, `https://<h>:*` per host plus `HOARDWARE_BASE_URL` when set (the SDK answers 421 otherwise).
- Tools are sync `def` functions (the SDK runs them in a worker thread). Django connections are per thread, so cleanup must happen in that same thread: the `@tool` wrapper in `registry.py` calls `django.db.close_old_connections()` in a `finally` around every tool body, and the token-verify call does the same inside the function handed to `sync_to_async`. The ASGI wrapper does not try to clean up for other threads.

Auth (own wrapper, not the SDK's OAuth plumbing): the SDK's `token_verifier` + `AuthSettings` require an OAuth `issuer_url` and advertise discovery metadata pointing at an authorization server we do not have, which would send MCP clients down an OAuth flow that cannot succeed. Instead `mcp_endpoint/auth.py` is a pure ASGI middleware: read `Authorization: Bearer <token>`, call `accounts.tokens.verify(token) -> ActorContext | None` (an actor with `source="mcp"`) via `sync_to_async`, answer `401` with `WWW-Authenticate: Bearer` on failure, otherwise wrap `await app(scope, receive, send)` in `use_actor(actor)`. One immutable `ActorContext` (2.6) is the only actor representation anywhere. Spike risk: the ContextVar must reach the worker thread that runs the tool. Stateless mode creates the transport inside the request task, so it should; S4 proves it with concurrent requests from two different tokens and, if it fails, falls back to passing the actor through the SDK's request context.

Read-only enforcement (three layers):

1. Each tool is declared with `@tool(write=False|True)` from `mcp_endpoint/registry.py`, which wraps `mcp.tool(annotations=ToolAnnotations(read_only_hint=not write))` and, for write tools, raises a tool error when `ActorContext.read_only` before calling the service.
2. Every service write entry calls `a.require_write()` (so a missing check in a tool still cannot write).
3. Tests call every write tool under a read-only context and assert zero rows changed and zero audit events.

Audit attribution: `ActorContext` carries user and token; the recorder stamps both on every `AuditEvent`, with `source="mcp"`.

Tool list (workflow level, 25 tools: 12 read, 13 write; quantities are display-decimal strings plus the unit, ids are returned everywhere). `search_parts` and `low_stock` leave tools out:

| Tool | Kind | Purpose |
| --- | --- | --- |
| `search_parts(query, category?, location?, low_stock_only?, limit)` | read | Find part types with on-hand, reserved, available, min, unit |
| `get_part(part_id)` | read | Attributes, stock per location and instance, holding projects, photo metadata (no bytes) |
| `list_categories()` | read | Categories with attribute schemas (needed before `add_part`) |
| `list_locations(parent_id?)` | read | Location tree with codes |
| `low_stock()` | read | Parts with available below minimum, with gap |
| `list_projects(status?)` | read | Projects with shortfall counts |
| `get_project(project_id)` | read | BOM, held, consumed, shortfall per line |
| `check_project_availability(project_id)` | read | Same shortfall data plus what to buy |
| `shopping_list()` | read | Computed list with supplier URL and estimated cost |
| `recent_changes(limit, source?)` | read | Audit events with before/after |
| `search_tools(query?, category?, location_id?, limit)` | read | Tools with where each lives, condition, who has it and kit contents |
| `list_jobs(part_id?, due_only?, limit)` | read | Maintenance jobs with their supplies and what is available |
| `add_part(category, name, unit, attributes, min_stock?, initial_quantity?, location_id?, is_tool?, tracked_individually?)` | write | Create part or tool type, optionally with first stock |
| `adjust_stock(part_id, delta or set_to, location_id?, stock_item_id?, reason?)` | write | Receive, remove or recount |
| `create_project(name, lines, status?)` | write | Project with BOM |
| `reserve_for_project(project_id, part_ids?)` / `release_reservations(project_id, part_ids?)` | write | Hold or release stock (two tools) |
| `set_project_status(project_id, status, allow_partial?)` | write | Done consumes, Cancelled releases |
| `save_job(name, supplies, job_id?, part_id?, stock_item_id?, every_days?, due_on?, notes?)` | write | Add or edit a maintenance job |
| `complete_job(job_id, done_on?, note?, amounts?)` | write | Record a job as done and take its supplies from stock |
| `take_out(part_id?, stock_item_id?, quantity?, project_id?, holder?)` / `return_tool(checkout_id, quantity?)` | write | Take a tool out, bring it back (two tools) |
| `write_off(reason, part_id?, stock_item_id?, quantity?, checkout_id?)` | write | Remove a lost or discarded tool from stock |
| `set_condition(condition, part_id?, stock_item_id?)` | write | OK, needs repair or broken |
| `set_kit(items, part_id?, stock_item_id?)` | write | Replace a kit's contents checklist |

Deliberately omitted from MCP v1 (web only): delete operations, location edits, CSV, labels, photo upload, tokens, and `undo` (undo stays a human action in the audit UI). Writes apply immediately, as VISION specifies. Errors come back as readable tool errors (`InsufficientStock`, `ShortfallError`, validation messages), never stack traces.

## 4. Slices

Conventions for every slice: tests live in `<app>/tests/`; run `uv run ruff check && uv run ruff format --check && uv run pytest <path>` before finishing; no slice edits files owned by another slice in the same wave. Agent: sonnet/medium for all slices (none are mechanical enough for haiku).

URL map (fixed here so slices do not collide; S0 creates empty `urlpatterns` stubs for each module so `config/urls.py` is written once):

`/` dashboard (core) · `/accounts/login|logout/`, `/accounts/tokens/` (accounts) · `/catalog/...` (`inventory.urls_catalog`) · `/locations/...` (`inventory.urls_locations`) · `/data/...` (`inventory.urls_data`) · `/labels/`, `/scan/`, `/s/<code>/` (`inventory.urls_labels`) · `/projects/...` (`projects.urls`) · `/shopping/` (`shopping.urls`) · `/audit/...` (`audit.urls`) · `/photos/...` (`inventory.urls_photos`: `/photos/<id>/`, `/photos/<id>/thumb/`, `/photos/part/<part_id>/thumb/`, `/photos/part/<part_id>/gallery/` and the upload/remove/reorder POSTs under it) · `/admin/` · `/mcp` (ASGI, not Django).

### Dependency graph and parallel waves

```
W1: S0
W2: S1 | S2 | S3 | S4          (parallel, disjoint files; S4 needs only S0, S2 needs only S0)
W3: S5 | S6 | S18               (parallel; all need S1+S2; S18 is photo processing and service)
W4: S7                          (needs S6)
W5: S8 | S9 | S10 | S11 | S12 | S13 | S14 | S15 | S19   (parallel, disjoint files; S8,S9,S12,S13 need S5+S6; S10,S11,S14,S15 need S7; S19 needs S18 and S0 stubs; S14 also needs S18 for its photo undo test)
W6: S16                         (needs S3,S4,S5,S6,S7,S11,S18)
W7: S17
```

Riskiest invariants are in W3/W4 (S6, S7) and the MCP unknowns in W2 (S4), before any UI is built.

### S0 Foundation (W1)

Goal: auth, SQLite tuning, test plumbing, app skeletons, nav, so later slices never touch shared files. Owns: `config/settings/*`, `config/urls.py`, `pyproject.toml`, `uv.lock`, `mise.toml`, `.forgejo/workflows/ci.yml`, `.gitignore`, `.env.example`, `theme/templates/base.html`, `core/templates/core/_nav.html`, `conftest.py` (root), `README.md` (deploy notes), `audit/context.py`, `core/csvsafe.py`, all new app skeleton dirs.

Steps:
1. Run `uv add "mcp>=2.3,<3" uvicorn segno Pillow django-filter` and `uv add --dev django-debug-toolbar`, then `uv sync`. WhiteNoise is already a dependency and is not re-added. If `mcp` (or its `pydantic-core`) or `Pillow` has no Python 3.15 wheel and the build fails, stop and report (trigger: change course on the MCP slice, or on photos S18/S19 respectively). Pillow wheels bundle libjpeg and libwebp, so CI needs no apt packages; S18 asserts `PIL.features.check("webp")`. `django-filter` (approved) is used by S8 and S14, `django-debug-toolbar` (approved) is dev only. Before committing the lockfile, run the `dependency-vetting` skill on `mcp`, `uvicorn`, `segno`, `Pillow`, `django-filter`, `django-debug-toolbar`.
2. Create app packages `accounts`, `inventory`, `projects`, `shopping`, `audit`, `mcp_endpoint` with `__init__.py`, `apps.py` (`AppConfig` with `name`), empty `migrations/__init__.py` (not for `shopping`, `mcp_endpoint`) and `tests/__init__.py`; also empty `inventory/services/__init__.py` and `projects/services/__init__.py` so later slices only add modules. Add `inventory/urls_catalog.py`, `urls_locations.py`, `urls_data.py`, `urls_labels.py`, `urls_photos.py`, `projects/urls.py`, `shopping/urls.py`, `audit/urls.py`, `accounts/urls.py`, each `app_name = "<app>"` and `urlpatterns = []`.
3. Edit `config/settings/base.py` (keep the existing WhiteNoise entries, `STATIC_ROOT` and `STORAGES`): add to `INSTALLED_APPS` `django.contrib.auth`, `admin`, `sessions`, `messages`, `django_filters` and the six new apps (after `core`); add middleware `SessionMiddleware`, `AuthenticationMiddleware`, `LoginRequiredMiddleware`, `MessageMiddleware` in the standard order (session before auth, `LoginRequiredMiddleware` after auth); add `django.contrib.auth.context_processors.auth` and `messages` context processors; set `LOGIN_URL = "/accounts/login/"`, `LOGIN_REDIRECT_URL = "/"`, `HOARDWARE_CURRENCY = "USD"`, `HOARDWARE_BASE_URL = ""`, `HOARDWARE_IMPORT_DIR = BASE_DIR / "var" / "imports"`; append `var/` to `.gitignore`.
4. Edit `config/settings/base.py` `DATABASES`: add `OPTIONS` exactly as in section 2.4 and `TEST = {"NAME": BASE_DIR / "test_db.sqlite3"}`. `*.sqlite3` is already git-ignored.
5. Edit `config/settings/environment.py`: read `HOARDWARE_BASE_URL` and `HOARDWARE_CURRENCY` from env (`os.environ.get`); add both to `.env.example` with comments. Following the `DJANGO_DB_NAME` pattern, add `MEDIA_ROOT = BASE_DIR / os.environ.get("DJANGO_MEDIA_ROOT", "media")` (no `MEDIA_URL`, no media route: see 2.7) and the photo limits from 2.7 as settings with those defaults (`HOARDWARE_PHOTO_MAX_BYTES`, `_MAX_SIDE`, `_MAX_PIXELS`, `_MAX_PER_PART`, `_STORE_SIDE`, `_THUMB_SIDE`, `_PURGE_DAYS`, each overridable from an env var of the same name). Document `DJANGO_MEDIA_ROOT` in `.env.example` with the backup note from 2.7. Append `media/` to `.gitignore`.
6. Wire debug toolbar (dev only): in `environment.py` after `DEBUG` is resolved, `if DEBUG and importlib.util.find_spec("debug_toolbar"):` append `"debug_toolbar"` to `INSTALLED_APPS`, insert `"debug_toolbar.middleware.DebugToolbarMiddleware"` right after the WhiteNoise middleware, and set `INTERNAL_IPS = ["127.0.0.1"]`. In `config/urls.py` add `path("__debug__/", include("debug_toolbar.urls"))` only when `"debug_toolbar" in settings.INSTALLED_APPS`. Confirm the toolbar never renders in tests (pytest-django forces `DEBUG=False`) by running the e2e smoke test.
7. Write `config/urls.py`: `admin/`, `accounts/` (include `accounts.urls`), `catalog/`, `locations/`, `data/`, `labels` module included at `""` for `labels/`, `scan/`, `s/` (its urlpatterns will declare those prefixes), `photos/` (include `inventory.urls_photos`), `projects/`, `shopping/`, `audit/`, and `core.urls` at `""`. As built: the five `inventory/urls_*.py` modules are included through one `include((inventory_urls, "inventory"))` over their combined `urlpatterns` lists (a string include of each module triggers `urls.W005`). Later slices only append to their module's `urlpatterns`, and route names must be unique across all five.
8. Write `accounts/urls.py` with `LoginView` (template `accounts/login.html`) and `LogoutView` (POST), and the template extending `base.html`. Verify with a test that anonymous GET of `/` redirects to login and anonymous GET of the login page returns 200 (Django 5.1+ exempts `LoginView` from `LoginRequiredMiddleware`; if not, decorate with `login_not_required`).
9. Rewrite `theme/templates/base.html`: add a `<nav>` include `core/_nav.html` with literal `href`s from the URL map (no `{% url %}` tags, so it works before the targets exist), a messages block, and `<body hx-headers='{"X-CSRFToken": "{{ csrf_token }}"}'>` so htmx POSTs pass CSRF. Add `data-testid` to nav links.
10. Write `audit/context.py` (the shared actor contract, spec in 2.6): frozen dataclass `ActorContext`, a module-level `ContextVar`, `actor()`, `use_actor(ctx)`. Add `audit/tests/test_context.py`: default actor is `system`, `use_actor` nests and restores.
11. Write `core/csvsafe.py` with `safe_cell(value) -> str`: `str(value)`, prefixed with `'` when it starts with `=`, `+`, `-`, `@`, tab or carriage return. Add `core/tests/test_csvsafe.py` covering each trigger character and a plain value.
12. Add root `conftest.py` with fixtures `user` (create_user), `client_logged_in`, and `admin_user` usage via pytest-django, plus an autouse fixture `_media_root(settings, tmp_path)` that sets `settings.MEDIA_ROOT = tmp_path / "media"` so no test writes into the repo's `media/`.
13. Edit `pyproject.toml` `testpaths` to `["core","accounts","audit","inventory","projects","shopping","mcp_endpoint","tests"]`; edit `mise.toml`: `test` to `uv run pytest -m "not e2e"`, add task `serve = "uv run uvicorn config.asgi:application --reload"`, and in the `e2e` task add `uv run python manage.py collectstatic --noinput` after `tailwind build` (live-server tests run with `DEBUG=False`, where WhiteNoise serves only what `collectstatic` put in `STATIC_ROOT`); edit `ci.yml`: `checks` last step to `uv run pytest -m "not e2e"`, and in the `e2e` job add `- run: uv run python manage.py collectstatic --noinput` between the `tailwind build` and `playwright install` steps. `uv sync --frozen` already installs Pillow (a normal dependency), so the e2e job needs no extra step for it.
14. Add a "Deploy notes" section to `README.md`: run `uv run python manage.py collectstatic --noinput` on every deploy (WhiteNoise serves only `STATIC_ROOT`); serve with `uvicorn config.asgi:application` (required for `/mcp`); back up `DJANGO_MEDIA_ROOT` together with the SQLite DB (2.7); set `DJANGO_MEDIA_ROOT` and `DJANGO_DB_NAME` to persistent paths.
15. Run `uv run python manage.py makemigrations --check --dry-run` and `uv run pytest -m "not e2e"`; fix the existing `core` tests for login (use `client_logged_in`).

Acceptance: anonymous requests redirect to login; logged-in `/` renders; `pytest -m "not e2e"` and the existing e2e smoke test (update it to log in via a fixture) pass; `manage.py check` clean.

### S1 Models and admin (W2)

Goal: schema for inventory and projects with DB constraints. Owns: `inventory/models.py`, `inventory/units.py`, `inventory/attributes.py`, `inventory/admin.py`, `inventory/migrations/*`, `projects/models.py`, `projects/admin.py`, `projects/migrations/*`, their tests. Depends on S0.

Steps:
1. Write `inventory/units.py` with `SCALE`, `MAX_QUANTITY = 10**15`, `MAX_TOTAL = 10**17`, `parse_quantity`, `format_quantity` (2.3). Tests: `"1.5"` grams gives 1500; `"0.0001"` meters rejected; float input rejected; count rejects fractions; value above `MAX_QUANTITY` rejected; round trip.
2. Write models in `inventory/models.py` exactly as in 2.2 (`Category`, `AttributeDefinition`, `PartType`, `PartPhoto`, `Location`, `StockItem`; `PartPhoto.file`/`thumb` are plain `FileField`s with no `upload_to` because the photo service sets the names) with the named constraints (`CheckConstraint(condition=...)`, `UniqueConstraint`), a `code` generator `make_code(prefix)` using `secrets.token_bytes` + base32, and `Location.save()` setting `path`.
3. Write `inventory/attributes.py`: `validate(category, raw: dict) -> dict` (rules in 2.3). Tests per type, required, unknown key, choice membership.
4. Write models in `projects/models.py` (`Project`, `ProjectLine`, `Consumption`) with constraints from 2.2.
5. Run `uv run python manage.py makemigrations inventory projects`; hand-add a `RunPython` in `inventory` creating root `Location(name="Unsorted")`.
6. Write `admin.py` for both apps with a shared `ReadOnlyAdmin` base (`has_add_permission`, `has_change_permission`, `has_delete_permission` all return `False`, `has_view_permission` true for staff); register every model with it, no inlines (2.1).
7. Write tests in `inventory/tests/test_constraints.py`: each CHECK and unique constraint rejects bad rows via `IntegrityError` (`reserved > on_hand`, negative quantity, duplicate lot, case-insensitive duplicate part name, `on_hand` above `MAX_TOTAL`, and `F("on_hand") + 2**62` repeated until it passes `2**63` is rejected instead of silently becoming a float, two live primary photos on one part, the same `sha256` twice on one part while a removed duplicate is allowed); `test_models.py`: `Location.path` correct for nested create, codes unique and prefixed; `test_admin.py`: a superuser gets no add/change/delete permission on any registered inventory or projects model.

Verify: `uv run pytest inventory projects` passes; `makemigrations --check --dry-run` clean.

### S2 Audit core (W2)

Goal: recorder with the nested-join contract (no UI, no undo yet). Owns: `audit/models.py`, `audit/recorder.py`, `audit/middleware.py`, `audit/migrations/*`, `audit/tests/test_recorder.py`, `audit/tests/test_middleware.py`, and the one-line middleware edit in `config/settings/base.py` (S2 is the only W2 slice editing settings, see step 5). Depends on S0 (`audit/context.py` already exists).

Steps:
1. Write `audit/models.py` with `AuditEvent`, `AuditChange` per 2.2 (`AuditEvent.user_id`, `username`, `token_id`, `token_name`, `source` are filled from `actor()`).
2. Write `audit/recorder.py`: `audit_action(action, summary)` context manager and `AuditAction` with `track`, `created`, `deleted`, `require_write` per 2.6, including the thread-local open-action stack so a nested `audit_action` returns the outer action and coalescing per `(model, pk)`. Snapshot helper `snapshot(obj) -> dict` over concrete fields with JSON-safe values (ints, strings, bools, None, ISO datetimes, FK ids).
3. Write `audit/middleware.py` `AuditContextMiddleware`: build `ActorContext(user_id=request.user.pk, username=request.user.get_username(), token_id=None, token_name="", source="web", read_only=False)` for authenticated users, wrap `get_response` in `use_actor` (resets in `finally`).
4. Run `uv run python manage.py makemigrations audit`.
5. Add `audit.middleware.AuditContextMiddleware` to `MIDDLEWARE` after `AuthenticationMiddleware` in `config/settings/base.py` (one line).
6. Write tests with `django.contrib.auth.models.Group` as the tracked model: update writes one event with only changed fields; no-op writes no event; create and delete recorded; create then update in one action is a single `create` change with final values; create then delete cancels out; nested `audit_action` calls produce exactly one event with all changes; an exception inside the action writes no event; read-only context makes `require_write` raise; user, token and source are stamped from `actor()` with no extra queries (`django_assert_num_queries`).

Verify: `uv run pytest audit` passes.

### S3 API tokens (W2)

Goal: per-user tokens, read-only scope, revocation, UI. Owns: `accounts/models.py`, `accounts/tokens.py`, `accounts/views.py`, `accounts/urls.py` (adds token routes), `accounts/templates/accounts/tokens*.html`, `accounts/admin.py`, `accounts/migrations/*`, `accounts/tests/`. Depends on S0.

Steps:
1. Write `ApiToken` per 2.2 and `makemigrations accounts`.
2. Write `accounts/tokens.py`: `create_token(user, name, read_only=False, expires_at=None) -> tuple[ApiToken, str]` (secret returned once), `verify(raw) -> ActorContext | None` (build `audit.context.ActorContext(user_id, username, token_id, token_name, source="mcp", read_only)`; parse `hw_<prefix>_<secret>`, lookup by prefix, `hmac.compare_digest` on SHA-256, reject revoked/expired/inactive user, throttle `last_used_at` to once per minute with `filter(...).update`), `revoke(token)`.
3. Write views and routes `/accounts/tokens/` (list the user's own tokens, create form with name + read-only checkbox + optional expiry date, show the secret once on the response to the POST, revoke via POST). Users only see and revoke their own tokens (staff manage others in admin).
4. Write `accounts/admin.py` registering `ApiToken` fully read-only (no add, change or delete permission), excluding `key_hash` from the displayed fields.
5. Tests: wrong secret, revoked, expired, inactive user, malformed string all return `None`; secret never stored (DB row does not contain it); another user's token cannot be revoked through the view (404); `last_used_at` throttle.

Verify: `uv run pytest accounts`.

### S4 MCP spike (W2)

Goal: prove mount, lifespan, auth wrapper, ContextVar propagation, per-thread connection cleanup and the read-only path with test-only stub tools, before real tools. Owns: `config/asgi.py`, `mcp_endpoint/{server.py,auth.py,registry.py,asgi.py}`, `mcp_endpoint/tests/{conftest.py,test_transport.py,test_auth.py,test_readonly.py}`. Depends on S0 only (`audit.context` ships there); no dependency on S2 because the spike touches no audit tables. S16 owns `mcp_endpoint/tests/test_tools.py` and does not edit the S4 files.

Steps:
1. Write `mcp_endpoint/registry.py`: `make_tool_decorator(server)` returning `tool(write: bool)`. It wraps the function so that it (a) for write tools raises the SDK's tool error (find the class name in the installed package, expected `ToolError`) when `audit.context.actor().read_only`, (b) runs the body, (c) calls `django.db.close_old_connections()` in a `finally`, then registers it with `server.tool(annotations=ToolAnnotations(read_only_hint=not write))`. Export `tool = make_tool_decorator(server)`.
2. Write `mcp_endpoint/server.py`: `server = MCPServer("hoardware", instructions="Workshop inventory: search stock, check project availability, adjust stock.")` and nothing else (no tools yet; S16 adds them).
3. Write `mcp_endpoint/auth.py`: pure ASGI class `BearerAuth(app, verify)`; `verify` is a sync callable `(raw: str) -> ActorContext | None`. Run it through `asgiref.sync.sync_to_async` using a small function that calls `verify` then `close_old_connections()` in `finally`. Missing or invalid header gives `401`, `WWW-Authenticate: Bearer`, JSON body `{"error": "unauthorized"}`; on success `with use_actor(actor): await app(scope, receive, send)`.
4. Write `mcp_endpoint/asgi.py`: `build_app(django_app, verify, mcp_server=server) -> ASGI callable`, the dispatcher in section 3: handle the `lifespan` scope by entering `mcp_server.session_manager.run()` on `lifespan.startup` and exiting it on `lifespan.shutdown` (send the matching `.complete` messages); http scope with path `/mcp` goes to `BearerAuth(mcp_server.streamable_http_app(stateless_http=True, json_response=True, transport_security=settings_from_django()), verify)` (build it once at `build_app` time, because `session_manager` exists only after that call); anything else goes to `django_app`. First run `uv run python -c "import inspect; from mcp.server import MCPServer; print(inspect.signature(MCPServer.streamable_http_app))"` and adjust argument names to what is installed; record the result in a comment in `asgi.py`.
5. Rewrite `config/asgi.py`: `django_app = get_asgi_application()` (wrapped in `ASGIStaticFilesHandler` when `settings.DEBUG`), then `application = build_app(django_app, verify=lambda raw: None)` (reject-all placeholder until S16 swaps in `accounts.tokens.verify`). Keep `os.environ.setdefault("DJANGO_SETTINGS_MODULE", ...)` and call `get_asgi_application()` before importing `mcp_endpoint` modules.
6. Write tests with `starlette.testclient.TestClient(build_app(django_stub, fake_verify, mcp_server=test_server))` used as a context manager (this runs the real dispatcher lifespan; `test_server` is a fresh `MCPServer` built in `conftest.py` with stub tools registered through `make_tool_decorator(test_server)`: `whoami` (read, returns `actor().username`), `mutate` (write, increments a module counter)). Use `@pytest.mark.django_db(transaction=True)` only where the DB is touched. Cases: `/mcp` without token gives 401; `tools/list` and `tools/call` over plain JSON-RPC POST with `Accept: application/json, text/event-stream` work in stateless mode (add `initialize` first only if the SDK demands it); a non-`/mcp` path reaches the Django stub; lifespan startup and shutdown run once; ten concurrent calls from a `ThreadPoolExecutor` alternating tokens A and B each return their own username from `whoami`; a read-only actor calling `mutate` gets a tool error and the counter stays 0; a write actor's `mutate` increments it; each tool call runs `close_old_connections` exactly once (monkeypatch `mcp_endpoint.registry.close_old_connections` with a counting wrapper, make 5 calls, assert the count is 5).
7. If `whoami` does not see the right actor under concurrency, record the failure in the slice report and change `BearerAuth` to also stash the actor in `scope["state"]`, then read it from the SDK request context in `make_tool_decorator` before running the body; re-run step 6.

Verify: `uv run pytest mcp_endpoint`. Manual (human, once): `mise run serve`, then in another shell `curl -s -o /dev/null -w '%{http_code}\n' localhost:8000/mcp -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -d '{}'` prints `401`.

### S5 Catalog service (W3)

Goal: audited writes for categories, attribute definitions, part types and locations (the location service lives here so CSV import and the UI both depend on it). Owns: `inventory/services/catalog.py`, `inventory/services/locations.py`, `inventory/tests/test_catalog_service.py`, `inventory/tests/test_locations_service.py`. Depends on S1, S2.

Steps:
1. Define `CatalogError(Exception)` with subclasses `LockedField`, `InUse`, `InvalidMove` at the top of `inventory/services/catalog.py` (`locations.py` imports them from there).
2. Write `catalog.py` functions, each `@transaction.atomic`, calling `a.require_write()` first inside `audit_action`: `create_category(name, description="")`, `update_category(cat, name=None, description=None)`, `delete_category(cat)` (refused with `InUse` if part types exist), `add_attribute(category, key, label, type, choices=None, required=False)`, `update_attribute(defn, label=None, choices=None, required=None)` (type change refused with `LockedField` when any part has a value for the key), `delete_attribute(defn)` (stored values stay in `PartType.attributes`, hidden, per 2.3), `create_part_type(category, name, unit, attributes, *, tracked_individually=False, min_stock=None, supplier_url=None, price_micros=None, notes="")` (validates via `inventory.attributes.validate`; `supplier_url` scheme must be http or https), `update_part_type(part, **fields)` (`unit` and `tracked_individually` locked once any `StockItem` exists), `delete_part_type(part)` (refused with `InUse` if stock rows, BOM lines or live `PartPhoto` rows exist; soft-removed photo rows cascade with the part).
3. Write `locations.py`: `create_location(name, parent=None)`, `rename_location(loc, name)`, `move_location(loc, new_parent)` (refuse a move into its own subtree with `InvalidMove`; rewrite the subtree's `path` with one `update(path=Concat(Value(new_prefix), Substr("path", len(old_prefix)+1)))` over `path__startswith=old_prefix`, tracking every affected row in the audit action), `delete_location(loc)` (refused with `InUse` if it has children or any `StockItem` rows, including zero-quantity ones), `ensure_path(names: list[str]) -> Location` (get-or-create down a name path, used by CSV import; returns the existing node when present).
4. Tests: one audit event per call; invalid attributes rejected with no event; unit and instance-flag locks; non-http supplier URL rejected; category and part deletes refused when in use (including a part with a live photo, allowed once the photo is soft-removed); read-only context refused by every function; location cycle move refused; subtree `path` values correct after a move; delete refused with children or stock; `ensure_path` idempotent.

Verify: `uv run pytest inventory/tests/test_catalog_service.py inventory/tests/test_locations_service.py`.

### S6 Stock service (W3, risky: invariants 1 to 3, 5)

Goal: the only code that changes `StockItem.quantity` and `PartType.on_hand`. Owns: `inventory/services/stock.py`, `inventory/management/commands/verify_stock.py`, `inventory/tests/test_stock_service.py`, `inventory/tests/test_stock_concurrency.py`. Depends on S1, S2.

Steps:
1. Define in `stock.py`: `class StockError(Exception)`, `InsufficientStock(StockError)`, `ReservedStock(StockError)` (message lists holding projects by name via `ProjectLine`), plus `available(part) -> int`.
2. Write `receive(part, location, quantity, *, label="", initial_quantity=None) -> StockItem`: `quantity > 0`; for a bulk part `get_or_create` the lot for `(part, location)` and add; for a tracked part always create a new instance row. Update `PartType.on_hand` with `F("on_hand") + quantity` in the same transaction. Audit action `stock.receive`.
3. Write `adjust(item, delta, *, reason="") -> StockItem` (delta nonzero) and `set_quantity(item, new, *, reason="")` (computes delta). Negative result raises `InsufficientStock`; if the `PartType` update violates `reserved <= on_hand`, catch `IntegrityError` and raise `ReservedStock`. Audit action `stock.adjust`.
4. Write `move(item, to_location, quantity=None) -> StockItem`: instance moves whole; lot moves `quantity` (default all), merging into or creating the destination lot, source row stays at its remainder; no change to `on_hand`. Audit action `stock.move`.
5. Write `recompute(part)` helper returning `(on_hand, reserved)` from rows, and the management command `verify_stock` (checks invariant 2 including that lines of done/cancelled projects have `reserved == 0`) printing each drifted part and exiting 1 on any drift (`--fix` is not offered; drift is a bug to investigate).
6. Wrap every public function in `transaction.atomic()` and call `a.require_write()` first; re-read rows inside the transaction.
7. Tests (`test_stock_service.py`): receive merges bulk lots and creates separate instances; adjust below zero refused; moving partial lot merges destination and keeps `on_hand`; every call writes one audit event with before/after; after a randomized sequence of 200 operations (seeded) `verify_stock` reports no drift.
8. Test (`test_stock_concurrency.py`, `@pytest.mark.django_db(transaction=True)`): build a consistent fixture first: a bulk part with one lot of 10, a planned `Project` with a `ProjectLine(quantity=5, reserved=5)` and `PartType.reserved=5`, `on_hand=10`; assert `verify_stock` is clean before starting. Then start 8 threads released together by a `threading.Barrier(8)` (each closes its Django connection at exit) that each call `adjust(item, -3)`; assert exactly one succeeds (5 available, 3 removed leaves 2 available, a second would need 6), `quantity == 7`, the other seven raise `ReservedStock`, and `verify_stock` is clean. A second test: 8 barrier-released threads each `receive(part, loc, 1)` into the same lot; assert `on_hand == 8` and the lot quantity is 8 (no lost updates). A third test (in `test_stock_service.py`): `receive` of `MAX_QUANTITY` into one lot then another receive raises `StockError` instead of storing an inexact number.

Verify: `uv run pytest inventory/tests/test_stock_service.py inventory/tests/test_stock_concurrency.py`; run the concurrency file 20 times in a loop (`for i in $(seq 20); do uv run pytest inventory/tests/test_stock_concurrency.py -q || break; done`) with no failure.

### S7 Reservations, lifecycle, availability (W4, risky: invariants 3 and 4, consume semantics)

Goal: project state machine, holds, consume, availability. Owns: `projects/services/{projects,reservations,availability}.py`, `projects/tests/test_reservations.py`, `test_lifecycle.py`, `test_availability.py`, `test_concurrency.py`. Depends on S6.

Steps:
1. Write `projects/services/projects.py`: `create_project(name, lines, description="", status="planned")` (lines are `(part, quantity)` pairs), `set_line(project, part, quantity)` (create or update, refused for done/cancelled, auto-release excess reserve if lowered), `remove_line(project, part)` (releases its hold), audit action prefix `project.`.
2. Write `reservations.py`: `reserve(project, part=None, quantity=None) -> dict` (no part: reserve `min(line.quantity - line.consumed - line.reserved, available)` for every line; with part and quantity: exactly that or raise `InsufficientStock`), `release(project, part=None, quantity=None)`. Only for planned/active projects. Each updates `ProjectLine.reserved` and `PartType.reserved` with `F()` in one transaction; `IntegrityError` maps to `InsufficientStock`.
3. Write `set_status(project, new_status, *, allow_partial=False)` with the transition table from 2.5; `done` implements the consume algorithm in 2.4 with its named variables (`outstanding`, `held`, `missing_hold`, `topup`, `consume`), collecting all shortfalls across lines before raising so the error lists every missing part and nothing is written; `cancelled` releases holds; invalid transition raises `InvalidTransition`. `ShortfallError` carries `[(part, missing)]`.
4. Write `availability.py`: `check(project) -> list[LineStatus]` with `needed, held, available, shortfall` per 2.5; pure reads, no writes, no audit.
5. Tests: reserve never exceeds available across two projects competing for one part; release frees for another project; Done consumes from instances in the documented order and writes `Consumption` rows summing to `consume`; Done on a fully reserved part (`on_hand == reserved`) succeeds with no CHECK violation and leaves `on_hand == reserved == 0` for that project's share; Done with a shortfall on the second of two lines raises, lists it, and the first line is unchanged (all-or-nothing); Done with zero stock for a line and `allow_partial` skips that line; `allow_partial` consumes `held + available`; Cancel restores `available`; lowering a BOM line releases excess; terminal states refuse edits; `verify_stock` clean after each scenario.
6. Concurrency test (`transaction=True`): two projects each want 8 of a part with 10 on hand, 8 threads alternate `reserve`; total reserved never exceeds 10 and `verify_stock` is clean. A second test: concurrent `set_status(done)` on one project and `adjust(-n)` on its part never yields `reserved > on_hand`.

Verify: `uv run pytest projects`; loop the concurrency file 20 times as in S6.

### S8 Catalog UI (W5)

Owns: `inventory/views_catalog.py`, `inventory/forms_catalog.py`, `inventory/filters.py`, `inventory/urls_catalog.py`, `inventory/templates/inventory/catalog/*`, `inventory/tests/test_views_catalog.py`. Depends on S5, S6.

Steps:
1. Write `inventory/filters.py` with `PartTypeFilter(django_filters.FilterSet)` on `PartType`: `q` (`CharFilter(method=...)` matching `name__icontains` or `category__name__icontains`), `category` (`ModelChoiceFilter`), `location` (`ModelChoiceFilter`, method filtering parts with a `StockItem` under that location's `path__startswith`), `low_stock` (`BooleanFilter(method=...)`, `on_hand - reserved < min_stock` with `min_stock` not null). Attribute filters are not part of the FilterSet in v1.
2. Write `inventory/forms_catalog.py`: `PartTypeForm` builds attribute fields dynamically from `AttributeDefinition` rows of the chosen category (`__init__(category)`), converts the cleaned values with `inventory.attributes.validate`; `QuantityField` (a `CharField` whose `clean` calls `parse_quantity` with the part unit).
3. Write views in `views_catalog.py`: list (`/catalog/` using `PartTypeFilter`, htmx fragment on `HX-Request` for search/category/location/low-stock, input `hx-get` with `hx-trigger="input changed delay:300ms"`; each row shows `<img src="/photos/part/{{ part.pk }}/thumb/" loading="lazy" alt="">` as a literal path, served by S19 with a placeholder when there is no photo), detail (`/catalog/parts/<id>/` with stock rows, reserved/available, holders, and a `<div data-testid="gallery" hx-get="/photos/part/{{ part.pk }}/gallery/" hx-trigger="load, photos-changed from:body"></div>` that S19 fills), create and edit, category and attribute definition management (`/catalog/categories/`), receive/adjust/set forms posting via htmx and returning the refreshed stock table fragment. All writes call `inventory.services.*`; map `StockError`/`CatalogError` to an inline form error, `OperationalError` to 503.
4. Write templates; every actionable element has a `data-testid`.
5. Fill `urls_catalog.py` (names `inventory:catalog_list`, `part_detail`, `part_create`, ...).
6. Tests: list filters by category, search text, location subtree and `low_stock` through the FilterSet; htmx request returns a fragment, direct visit a full page; creating a part with invalid attributes shows an error and persists nothing; adjust below available shows the error and leaves quantity unchanged; anonymous user redirected.

Verify: `uv run pytest inventory/tests/test_views_catalog.py`.

### S9 Locations UI (W5)

Owns: `inventory/views_locations.py`, `inventory/urls_locations.py`, `inventory/templates/inventory/locations/*`, `inventory/tests/test_views_locations.py`. Depends on S5 (`inventory/services/locations.py`), S6 (`stock.move`).

Steps:
1. Write views: tree page `/locations/` (nested `<ul>`, subtree on-hand per location via `path__startswith`), detail with stock lots/instances, create/rename/move/delete forms calling the S5 location service (map `InUse`, `InvalidMove` to inline errors), and a "move stock here" htmx action calling `stock.move`.
2. Fill `urls_locations.py` (names `inventory:location_tree`, `location_detail`, ...).
3. Tests: moving a location into its own child shows an error and changes nothing; delete of a location with stock is refused; a part split over two locations shows separate rows and the combined total on the part page; anonymous redirected.

Verify: `uv run pytest inventory/tests/test_views_locations.py`.

### S10 Projects UI (W5)

Owns: `projects/views.py`, `projects/forms.py`, `projects/urls.py`, `projects/templates/projects/*`, `projects/tests/test_views.py`. Depends on S7.

Steps:
1. Write views: list (status filter), create, detail (`/projects/<id>/`) showing the BOM with `held`, `consumed`, `shortfall` from `availability.check`; htmx actions for add/edit/remove line (part picker via a search endpoint returning option fragments), reserve all, release all, per-line reserve/release, and status transitions (Done shows a confirm step listing shortfalls with an "allow partial" button).
2. Map `ShortfallError`, `InsufficientStock`, `InvalidTransition` to messages; no 500s.
3. Add a link from the detail page to `/shopping/` filtered by this project (query param `project`, consumed by S11).
4. Tests: create project with BOM; reserve all reduces the part's available; Done lowers `on_hand`; Cancel restores available; short Done keeps project active and shows shortfall; anonymous redirected.

Verify: `uv run pytest projects/tests/test_views.py`.

### S11 Shopping list (W5)

Owns: `shopping/services.py`, `shopping/views.py`, `shopping/urls.py`, `shopping/templates/shopping/*`, `shopping/tests/`. Depends on S7.

Steps:
1. Write `services.py`: `build(project=None) -> list[ShoppingRow]` with `part, to_buy (base units), reasons (list of (project_or_"minimum", amount)), supplier_url, estimated_cost_micros` using the formula in 2.5 in one aggregate query per table (no per-part queries); optional `project` filter restricts demand to that project and omits the minimum.
2. Write the view `/shopping/` (grouped by category, shows total estimated cost, plain `<a href>` to the supplier URL with `rel="noopener noreferrer"`) and a CSV download `/shopping/export/` whose cells go through `core.csvsafe.safe_cell` (created in S0).
3. Tests: demand from two projects exceeding stock; reserved stock not double counted; minimum stock adds the gap; part with nothing missing excluded; filter by project; cost from `price_micros`; CSV export guards formulas.

Verify: `uv run pytest shopping`.

### S12 CSV import and export (W5)

Owns: `inventory/csvio.py`, `inventory/views_data.py`, `inventory/urls_data.py`, `inventory/templates/inventory/data/*`, `inventory/tests/test_csvio.py`, `test_views_data.py`. Depends on S5 (catalog and `ensure_path`), S6, S2. Photos are out of scope for CSV (2.7): no photo columns, and the `/data/` page states that photos are not imported or exported.

Steps:
1. Define formats in `csvio.py`. `parts.csv` columns: `category,name,unit,mark,tracked_individually,min_stock,supplier_url,price,notes,attr:<key>...`. `stock.csv` columns: `category,part,location_path,quantity,label,code` (`location_path` like `Shop > Shelf 2 > Bin A3`). Quantities are display decimals. `utf-8-sig`, size limit 5 MB and 20,000 rows.
2. Write exporters returning an iterator of rows; every cell goes through `core.csvsafe.safe_cell` (S0).
3. Write `plan_import(data: bytes, kind) -> ImportPlan` (pure parse and validation against current DB state, no writes, collects errors with line numbers, counts creates/updates) and `apply_import(data: bytes, kind, *, expected_sha256)` which, inside **one** `transaction.atomic` and **one** `audit_action("import", ..., )` run with `ActorContext.source` overridden to `import` via `use_actor`, re-runs `plan_import` against the now-locked DB (revalidation), aborts with `ImportConflict` if errors appear, then applies via the S5 `catalog`/`locations` and S6 `stock` services. Rules: upsert parts by `(category, name)`; a stock row with a known `code` sets that item to the stated quantity via `stock.set_quantity`, rows without a code create or merge through `stock.receive`; unknown categories and `attr:` keys are created (category with text attributes); missing location paths via `locations.ensure_path`.
4. Write the preview store in `views_data.py`: on upload, write the bytes to `settings.HOARDWARE_IMPORT_DIR / <uuid4>.csv` (S0 defines the setting, default `BASE_DIR / "var" / "imports"`, and git-ignores `var/`; create the directory with `mkdir(parents=True, exist_ok=True)`), store `{"id": uuid, "kind": kind, "sha256": ..., "user_id": ..., "expires": now+30min}` in the session, and delete import files older than 1 hour on every upload. Confirm reads the file named in the session, checks sha256, owner and expiry, calls `apply_import`, then deletes the file and pops the session key (so a replayed confirm fails with a message and does nothing).
5. Write views `/data/` (links, upload form), `/data/import/` (POST: preview page with counts and per-row errors, nothing written), `/data/import/confirm/` (POST as in step 4), exports `/data/export/parts.csv`, `/data/export/stock.csv`, `/data/export/projects.csv` (BOM lines).
6. Tests: round trip export then import into an empty DB reproduces parts, locations and quantities; a bad row rejects the whole import with its line number and writes nothing; re-import with `code` column is idempotent; formula cells are prefixed; oversize file refused; import writes a single audit event with `source="import"`; confirm replay is refused; confirm after the data changed under the preview (a referenced category deleted) aborts with no writes; another user's session cannot confirm the first user's preview; a `parts.csv` round trip leaves existing parts' photos untouched.

Verify: `uv run pytest inventory/tests/test_csvio.py inventory/tests/test_views_data.py`.

### S13 QR labels and scan (W5)

Owns: `inventory/labels.py`, `inventory/views_labels.py`, `inventory/urls_labels.py`, `inventory/templates/inventory/labels/*`, `inventory/static/inventory/scan.js`, `inventory/tests/test_labels.py`. Depends on S5, S6.

Steps:
1. Write `labels.py`: `qr_svg(url) -> str` using `segno` (`segno.make(url, error="m").svg_inline(scale=4, omitsize=True)`), `scan_url(request, code)` = `settings.HOARDWARE_BASE_URL or request.build_absolute_uri("/")` + `s/<code>/`.
2. Write `/s/<code>/` resolver: prefix `P` redirects to the part page, `L` to the location page, `I` to the stock item page (which is the part page anchored to the instance); unknown code 404. The target pages already offer receive/adjust forms (S8), so scanning needs no separate adjust UI.
3. Write `/labels/` printable sheet: query `?kind=location|part|item&ids=1,2,3` (cap 200) renders a CSS grid of labels (QR SVG, name, location path) with `@media print` page breaks and a "print" button (`window.print()`); with no ids it shows a picker listing locations and parts.
4. Write `/scan/` page: `scan.js` uses `BarcodeDetector` + `getUserMedia` when available and otherwise shows a text input; on a code containing `/s/<code>/` it navigates there. Document in README that phone cameras can open the URL directly.
5. Tests: resolver redirects for each prefix, unknown 404, anonymous redirected to login; `qr_svg(url)` returns an `<svg` string and equals `segno.make(url, error="m").svg_inline(scale=4, omitsize=True)` for the same URL; labels page requires login, caps ids at 200 and ignores ids that do not exist.

Verify: `uv run pytest inventory/tests/test_labels.py`.

### S14 Audit UI and undo (W5)

Owns: `audit/undo.py`, `audit/filters.py`, `audit/views.py`, `audit/urls.py`, `audit/templates/audit/*`, `audit/tests/test_undo.py`, `test_views.py`. Depends on S7 (needs real services to undo), S2, S18 (photo service for the file-undo test).

Steps:
1. Write `undo.py` per 2.6 with `UndoConflict`, `AlreadyUndone`, and `DELTA_FIELDS` keyed by model label exactly as in 2.6 (not by field name); resolve models by `apps.get_model(label)`; build the whole inverse (per row: delta `F()` expressions plus compare-and-set values) before applying; apply one `UPDATE` per row in reverse order of first touch; for undoing a `create`, run `django.contrib.admin.utils.NestedObjects(using="default").collect([obj])` and conflict if it contains any object not created by the same event; wrap `IntegrityError` and `ProtectedError` in `UndoConflict`; write the undo event through `audit_action("undo", ...)`.
2. In `undo.py` add the generic file check from 2.6: for each row the inverse leaves live, every `FileField` value on it (read from the model's `_meta` fields) must satisfy `default_storage.exists(name)`; otherwise raise `UndoConflict` naming the missing file.
3. Write `audit/filters.py` with `AuditEventFilter(django_filters.FilterSet)`: `user` (`ModelChoiceFilter`), `source` (`ChoiceFilter`), `action` (`CharFilter(lookup_expr="startswith")`, so `stock.` or `project.` work), `date` (`DateFromToRangeFilter` on `at`).
4. Write views `/audit/` (uses `AuditEventFilter`; paginate 50; each row shows summary, user, token name, time), `/audit/<id>/` (before/after table per change, Undo button POST), `/audit/<id>/undo/` (calls `undo`, then redirects with a message; `UndoConflict` renders the conflict list).
5. Tests (use real services): filters narrow `/audit/` by source, action prefix and date range; undo of a photo remove (`photos.remove_photo`) restores the photo with its files untouched; undo of a photo add followed by deleting the file from storage and then undoing the undo raises `UndoConflict` and re-creates no row; undo of `stock.adjust` restores quantity and `on_hand` (verify_stock clean); undo of project Done restores stock, `Consumption` rows removed, line back to reserved, project back to active, including the fully reserved case (`on_hand == reserved` before Done); undo after an unrelated later adjustment of the same item succeeds via delta reversal; undo of a BOM `set_line` 10 to 5 after a later edit to 8 reports a conflict (compare-and-set), not 13; undo of a project create after lines were added later reports a conflict and deletes nothing; undo of a project create with only the lines created in the same event succeeds; undo conflicts when a later change used up the stock (CHECK fails, nothing partially applied); second undo refused; undo itself writes an `undo` event; views require login.

Verify: `uv run pytest audit`.

### S15 Dashboard (W5)

Owns: `core/views.py`, `core/urls.py`, `core/templates/core/home.html`, `core/templates/core/partials/*`, `core/tests/`. Depends on S7. Removes the example partial and its tests and e2e references.

Steps:
1. Replace `home` with a dashboard context: low-stock parts (`on_hand - reserved < min_stock`, top 20), active projects with count of short lines (from `availability.check`), last 10 audit events.
2. Delete `example_partial`, its URL, template and tests; update `tests/e2e/test_smoke.py` to assert the dashboard loads (S17 expands e2e).
3. Tests: low-stock query returns only parts below minimum; parts without a minimum never flagged.

Verify: `uv run pytest core`.

### S16 MCP tools and real auth (W6)

Owns: `mcp_endpoint/tools/*.py`, `mcp_endpoint/serializers.py`, `mcp_endpoint/server.py` (add one line importing `mcp_endpoint.tools` so tools register), `config/asgi.py` (wire `accounts.tokens.verify`), `mcp_endpoint/tests/test_tools.py`, `mcp_endpoint/tests/test_http_real_tools.py`. Depends on S3, S4, S5, S6, S7, S11. Does not edit S4's test files.

Steps:
1. Write `serializers.py`: `part_dict(part)` (for `get_part` it includes `photos`: live `PartPhoto` rows ordered by `position` as `{id, caption, is_primary, width, height, path: "/photos/<id>/"}`; no bytes, no thumbnails), `project_dict(project)`, `line_dict(status)`; quantities as `{"amount": "12.5", "unit": "g"}`, ids always included.
2. Write read tools in `tools/read.py`: all ten read tools in section 3, each `@tool(write=False)`, reading through ORM queries or `availability.check` / `shopping.services.build`; limit default 25, max 100.
3. Write write tools in `tools/write.py` (`@tool(write=True)`) as thin wrappers over services: `add_part` (create part, then optional `stock.receive`, one logical call), `adjust_stock`, `create_project`, `reserve_for_project`, `release_reservations`, `set_project_status`. Convert service exceptions to `ToolError` with the exception message; unexpected exceptions are logged and returned as a generic error.
4. Edit `config/asgi.py`: replace the reject-all lambda with `accounts.tokens.verify` (it already returns `ActorContext | None`).
5. Write `test_tools.py` (direct tool calls under `use_actor(ActorContext(..., source="mcp"))`): each write tool changes data and writes one `AuditEvent` with `source="mcp"`, the user id and the token id; every write tool under a read-only actor changes nothing and writes no event (parametrize over all six); `adjust_stock` that would break a reservation returns a tool error naming the holding project; `set_project_status` Done with a shortfall returns the shortfall list and changes nothing; `add_part` with an initial quantity is one `AuditEvent` containing both the part and the stock changes.
6. Add to `test_tools.py`: `get_part` lists live photo metadata, omits soft-removed photos, and exposes no file bytes or storage names; no tool accepts an upload.
7. Write `test_http_real_tools.py` with `TestClient(build_app(...))` and real tokens from `accounts.tokens.create_token`: a read-only token can call `search_parts` but `adjust_stock` returns a tool error and the DB is unchanged; a revoked token gets 401 on its next call; an expired token gets 401.

Verify: `uv run pytest mcp_endpoint`.

### S17 End-to-end coverage (W7)

Owns: `tests/e2e/*` only. Depends on all UI slices (including S19) and S16. Use `live_server`, `data-testid` selectors, and a `logged_in_page` fixture in `tests/e2e/conftest.py` that creates a user and authenticates by setting the session cookie (no UI login except one dedicated login test).

Steps:
1. Write `test_catalog_flow.py`: create category and attribute, add a part with attributes, receive stock, adjust, see available change.
2. Write `test_project_flow.py`: create project with BOM, reserve, see a short line, mark Done, assert stock dropped, open audit, undo, assert stock restored.
3. Write `test_data_flow.py`: import a small CSV via the upload and confirm steps, export and assert content; labels page renders and `/s/<code>/` lands on the part.
4. Write `test_tokens_ui.py`: create a read-only token through the UI, assert the secret is shown once and a reload does not show it again, revoke it, assert the list marks it revoked.
5. Write `test_photos_flow.py`: with a small PNG generated by Pillow in the test, upload it on a part page through the file input (`data-testid`), assert the gallery shows one photo and the part list row has a thumbnail request that returns 200 `image/webp`; upload a text file renamed `.png` and assert an inline error with no new photo; remove the photo, open `/audit/`, undo the removal, assert the photo is back; log out and assert `/photos/<id>/` redirects to login.
6. Write `test_mcp_live.py`: a session fixture starts `uv run uvicorn config.asgi:application --port <free port>` as a subprocess with env `DJANGO_DB_NAME` set to the absolute path of the live test database (`django.db.connection.settings_dict["NAME"]`, an absolute path overrides the `BASE_DIR /` join in `config/settings/environment.py`), `DJANGO_DEBUG=true`, and waits for the port. Create a read-only and a read-write token with `accounts.tokens.create_token` (in a `django_db(transaction=True)` test, so rows are committed and visible to the subprocess), then with `httpx` POST JSON-RPC to `/mcp`: `search_parts` works for both, `adjust_stock` works only for the read-write token and is refused for the read-only one; then open `/audit/` in the Playwright page and assert (by `data-testid`) that the adjust event shows the read-write token's name. Terminate the subprocess in fixture teardown.
7. Delete assertions that only check presentation in the old smoke test.
5. Delete assertions that only check presentation in the old smoke test.

Verify: `uv run python manage.py tailwind build && uv run python manage.py collectstatic --noinput && uv run pytest tests/e2e` passes.

### S18 Photo processing, service and purge (W3)

Goal: validated, metadata-free, audited photo storage on `default_storage` (2.7). Owns: `inventory/photos.py`, `inventory/services/photos.py`, `inventory/management/commands/purge_photos.py`, `inventory/tests/test_photo_processing.py`, `inventory/tests/test_photo_service.py`, `inventory/tests/test_purge_photos.py`. Depends on S1 (`PartPhoto` model and the S0 photo settings), S2. Uses Pillow (added in S0).

Steps:
1. Write `inventory/photos.py`: `class PhotoRejected(Exception)`; `process(data: bytes) -> ProcessedPhoto` (frozen dataclass `full: bytes, thumb: bytes, width: int, height: int, sha256: str`) implementing steps 1 to 5 of 2.7 exactly: size cap, `Image.MAX_IMAGE_PIXELS`, `DecompressionBombError` and `UnidentifiedImageError` to `PhotoRejected`, accepted `format` in `{"JPEG","PNG","WEBP"}`, reject `n_frames > 1` and sides above `HOARDWARE_PHOTO_MAX_SIDE`, `ImageOps.exif_transpose`, downscale with `Image.thumbnail`, encode both variants with `save(buf, "WEBP", quality=85)` from a fresh image, no `exif`/`icc_profile` arguments. Also `new_names() -> tuple[str, str]` returning `photos/<2 hex>/<32 hex>.webp` and `..._thumb.webp` from `uuid.uuid4().hex`.
2. Write `inventory/services/photos.py`: `add_photo(part, upload, caption="") -> PartPhoto` (read `upload.read(max_bytes + 1)`, call `process`, write both files with `default_storage.save(name, ContentFile(...))`, then inside `transaction.atomic()` and `audit_action("photo.add", ...)`: `require_write`, re-count live photos for the part and raise `PhotoLimit` when at `HOARDWARE_PHOTO_MAX_PER_PART`, create the row with `position = max+1` and `is_primary = not part.photos.filter(removed_at__isnull=True, is_primary=True).exists()`, `a.created(photo)`; a duplicate `sha256` raises `DuplicatePhoto` (map `IntegrityError`); on any exception after saving, `default_storage.delete` both names and re-raise); `remove_photo(photo)` (soft delete, promote the lowest-position live photo to primary when the removed one was primary, tracked); `set_primary(photo)`; `reorder(part, ordered_ids)` (must be exactly the live ids, else `ValueError`; rewrites `position` as 0..n-1); `set_caption(photo, caption)` (max 200). Each is atomic, calls `a.require_write()` first, and uses `a.track(...)` before mutating. `PhotoLimit`, `DuplicatePhoto` subclass `PhotoRejected`.
3. Write `purge_photos.py` (`BaseCommand`): arguments `--days` (default `settings.HOARDWARE_PHOTO_PURGE_DAYS`) and `--dry-run`; hard-delete `PartPhoto` rows with `removed_at < now - days` after deleting their `file`/`thumb` from `default_storage`; then walk `default_storage.listdir("photos")` recursively and delete files that no row (live or soft-removed) references and whose `default_storage.get_modified_time` is older than `days`; print counts; the purge itself is not audited (it only removes rows already invisible and past the undo window).
4. Tests, `test_photo_processing.py` (images built with Pillow in memory): a JPEG with EXIF GPS tags comes out with no EXIF and no `gps`/`exif` keys when reopened; EXIF orientation is applied; PNG and WebP accepted and always output WebP; GIF, animated WebP, SVG text, a text file named `.jpg` and a truncated JPEG each raise `PhotoRejected`; an oversize byte payload is rejected before decode (patch `Image.open` to fail the test if called); an image above the pixel cap raises `PhotoRejected`; long edge never exceeds 2048 and thumbnail never exceeds 320; `PIL.features.check("webp")` is true; `new_names` never contains user input and is unique over 1000 calls.
5. Tests, `test_photo_service.py`: add creates files in storage, a row, and one `AuditEvent` with a `create` change; first photo becomes primary and the second does not; ninth photo raises `PhotoLimit` and leaves no stray files; the same image twice raises `DuplicatePhoto` and leaves no stray files; a failure injected after the files are saved (monkeypatch `a.created` to raise) deletes the new files; remove soft-deletes, promotes the next primary, and keeps the files; `reorder` with a wrong id set raises; read-only actor context raises `PermissionDenied` and writes no file; two threads (`transaction=True`, barrier) adding the 8th photo concurrently yield exactly one success.
6. Tests, `test_purge_photos.py`: rows removed 31 days ago are deleted with their files, rows removed yesterday are kept; an unreferenced file older than the cutoff is deleted and a fresh unreferenced file is kept; `--dry-run` deletes nothing; live photos are never touched.

Verify: `uv run pytest inventory/tests/test_photo_processing.py inventory/tests/test_photo_service.py inventory/tests/test_purge_photos.py` passes.

### S19 Photo serving and gallery UI (W5)

Goal: authenticated image delivery and htmx upload/remove/reorder on the part page. Owns: `inventory/views_photos.py`, `inventory/urls_photos.py`, `inventory/forms_photos.py`, `inventory/templates/inventory/photos/*`, `inventory/static/inventory/placeholder.svg`, `inventory/tests/test_views_photos.py`. Depends on S18 and the S0 stubs; the part page (S8) already contains the `hx-get` gallery container and the literal thumbnail paths, so S19 edits no S8 file.

Steps:
1. Write `inventory/views_photos.py` `serve(request, pk, variant)` for `/photos/<id>/` and `/photos/<id>/thumb/`: load the live photo (404 if missing or removed), `default_storage.open(name, "rb")`, return `FileResponse` with headers exactly as in 2.7 (`Content-Type: image/webp`, `X-Content-Type-Options: nosniff`, `Cache-Control: private, max-age=86400`, `Vary: Cookie`, `Content-Disposition: inline`); compute `ETag` as `"<sha256>-<variant>"` and answer `If-None-Match` matches with 304 before opening the file (use `django.views.decorators.http.condition(etag_func=...)`). A missing file in storage returns 404.
2. Write `part_thumb(request, part_id)` for `/photos/part/<part_id>/thumb/`: serve the primary live thumbnail (else the first live photo's) through the same code path, or the static `placeholder.svg` (read with `django.contrib.staticfiles.finders` or `open` from the app's static dir; `Content-Type: image/svg+xml`, `Cache-Control: private, max-age=60`, nosniff) when none exists.
3. Write `forms_photos.py` `PhotoUploadForm` (`image = forms.ImageField(required=True)` is not used: Pillow validation lives in the service, so use `forms.FileField` and `caption = forms.CharField(max_length=200, required=False)`).
4. Write the gallery views: `gallery(request, part_id)` (GET fragment `inventory/photos/_gallery.html` listing live photos by position with thumbnail `<img>`s, upload form `hx-post` with `hx-encoding="multipart/form-data"`, per-photo caption edit, "make primary", remove and move up/down controls, all with `data-testid`), and POST endpoints `upload/`, `<id>/remove/`, `<id>/primary/`, `<id>/caption/`, `reorder/` under `/photos/part/<part_id>/`; each calls `inventory.services.photos`, maps `PhotoRejected` (including `PhotoLimit`, `DuplicatePhoto`) to an inline message in the returned fragment with status 422, `OperationalError` to 503, and on success returns the refreshed gallery with `HX-Trigger: photos-changed`. Require POST for state changes; the project's CSRF header from `base.html` applies.
5. Fill `inventory/urls_photos.py` (names `inventory:photo`, `photo_thumb`, `part_thumb`, `part_gallery`, `photo_upload`, ...). Add `inventory/static/inventory/placeholder.svg` (a plain grey rectangle, no scripts).
6. Tests (`test_views_photos.py`): anonymous GET of `/photos/<id>/`, `/photos/part/<id>/thumb/` and every POST endpoint redirects to login and writes nothing; serve returns `image/webp` with `nosniff`, the ETag, and 304 on a matching `If-None-Match`; removed photo gives 404; missing file in storage gives 404, not 500; no route under `MEDIA_URL` or `/media/` exists (`client.get("/media/photos/x.webp")` is 404); `part_thumb` returns the placeholder when the part has no photo and the primary thumbnail otherwise; upload of a valid PNG creates a photo and returns the gallery fragment with `HX-Trigger: photos-changed`; upload of a non-image returns 422, creates no row and no file; 9th upload returns 422; reorder and set-primary persist; every state change is one audit event.

Verify: `uv run pytest inventory/tests/test_views_photos.py` passes.

### 4.1 File ownership by wave (no two slices in a wave own the same path)

| Wave | Slice | Paths owned |
| --- | --- | --- |
| W1 | S0 | `config/*`, `pyproject.toml`, `uv.lock`, `mise.toml`, `.forgejo/*`, `.gitignore`, `.env.example`, `README.md`, `conftest.py`, `theme/templates/base.html`, `core/templates/core/_nav.html`, `audit/context.py`, `core/csvsafe.py`, app skeletons and `urls_*.py` stubs |
| W2 | S1 | `inventory/{models,units,attributes,admin}.py`, `inventory/migrations/*`, `projects/{models,admin}.py`, `projects/migrations/*` |
| W2 | S2 | `audit/{models,recorder,middleware}.py`, `audit/migrations/*`, one `MIDDLEWARE` line in `config/settings/base.py` |
| W2 | S3 | `accounts/*` (models, tokens, views, admin, urls, templates, migrations) |
| W2 | S4 | `config/asgi.py`, `mcp_endpoint/{server,auth,registry,asgi}.py`, `mcp_endpoint/tests/{conftest,test_transport,test_auth,test_readonly}.py` |
| W3 | S5 | `inventory/services/{catalog,locations}.py` and their tests |
| W3 | S6 | `inventory/services/stock.py`, `inventory/management/commands/verify_stock.py`, stock tests |
| W3 | S18 | `inventory/photos.py`, `inventory/services/photos.py`, `inventory/management/commands/purge_photos.py`, photo processing, service and purge tests |
| W4 | S7 | `projects/services/{projects,reservations,availability}.py` and tests |
| W5 | S8 | `inventory/{views_catalog,forms_catalog,filters,urls_catalog}.py`, `inventory/templates/inventory/catalog/*` |
| W5 | S9 | `inventory/{views_locations,urls_locations}.py`, `inventory/templates/inventory/locations/*` |
| W5 | S10 | `projects/{views,forms,urls}.py`, `projects/templates/projects/*` |
| W5 | S11 | `shopping/*` |
| W5 | S12 | `inventory/{csvio,views_data,urls_data}.py`, `inventory/templates/inventory/data/*` |
| W5 | S13 | `inventory/{labels,views_labels,urls_labels}.py`, `inventory/templates/inventory/labels/*`, `inventory/static/inventory/scan.js` |
| W5 | S14 | `audit/{undo,filters,views,urls}.py`, `audit/templates/audit/*` |
| W5 | S15 | `core/{views,urls}.py`, `core/templates/core/home.html`, `core/templates/core/partials/*` |
| W5 | S19 | `inventory/{views_photos,forms_photos,urls_photos}.py`, `inventory/templates/inventory/photos/*`, `inventory/static/inventory/placeholder.svg` |
| W6 | S16 | `mcp_endpoint/{tools/*,serializers}.py`, one import line in `mcp_endpoint/server.py`, `config/asgi.py` verify wiring, `mcp_endpoint/tests/{test_tools,test_http_real_tools}.py` |
| W7 | S17 | `tests/e2e/*` |

## 5. Vision coverage map

Part types, categories, flexible attributes: S1, S5, S8. Part photos (owner addition after VISION.md, local disk behind `STORAGES`): S1 (model), S18, S19, S16 (metadata only), S17. Units and instances: S1, S6. Nested locations: S1, S9. Projects, BOM, availability, reservations, lifecycle: S1, S7, S10. Shopping list with optional supplier URL and price: S1 (fields), S11. Web forms: S8, S9, S10. CSV: S12. QR labels and scan: S13. MCP read/write: S4, S16. Tokens (per-user, read-only, revocable): S3. Audit trail and undo: S2, S14. Low stock: S1, S15, S16. Web login: S0.

## 6. Risks and mitigations

| Risk | Mitigation |
| --- | --- |
| Cached counters (`on_hand`, `reserved`) drift from rows | Single write path in services, DB CHECKs, read-only admin, `verify_stock` run in every service test and a randomized test |
| SQLite write contention (`database is locked`) | WAL + `IMMEDIATE` + 20 s timeout, short transactions, 503 mapping; assumption of a handful of users |
| MCP v2 SDK API differs from docs (names of `streamable_http_app` options, tool error type) | S4 spike inspects the installed package first; `mcp>=2.3,<3` pin |
| ContextVar does not reach MCP worker thread, or leaks between concurrent tokens | S4 concurrent two-token test; fallback is the SDK request context |
| Django DB connections leak in SDK worker threads | `close_old_connections()` in the `@tool` wrapper (same thread), counted in an S4 test |
| Integer overflow turns SQLite counters into REAL | Upper-bound CHECKs (`MAX_QUANTITY`, `MAX_TOTAL`) tested through `F()` arithmetic in S1 |
| Undo mishandles concurrent edits or cascades away later work | Per-model delta fields, compare-and-set elsewhere, `NestedObjects` guard, per-row single UPDATE, covered by named S14 tests |
| Nested services create several audit events | Transaction-scoped recorder joins outer actions, proven in S2 before any service uses it |
| Python 3.15 wheels missing for `mcp` dependencies | S0 step 1 stops early |
| Undo of derived counters produces false conflicts | Delta reversal for counters, compare-and-set otherwise, conflicts reported not forced |
| CSV import corrupts data or injects formulas | Two-step preview, all-or-nothing transaction, one undoable event, export cell guard |
| Production serving of static files and `/mcp` | Not in scope for the build; note in README that `uvicorn config.asgi:application` is required for MCP and that static serving (for example WhiteNoise) is a deployment task |
| Malicious or oversized upload (decompression bomb, polyglot, SVG script, GPS in EXIF) | Real decode with Pillow, byte/pixel/dimension caps, format allow-list, re-encode to WebP (drops all metadata), server-generated names, authenticated serving with `nosniff`; all covered by S18/S19 tests |
| Media and DB drift apart (restore one without the other) | Backup note in 2.7 and README; views 404 safely on missing files; `purge_photos` never deletes live rows |
| Undo of a photo add/remove after files are purged | Generic FileField existence check in `undo` (conflict, not a broken row); purge window equals the undo window (30 days) |
| Local-disk media does not scale or survive host loss | Accepted for v1; all access through `default_storage`, so S3-compatible storage is a `STORAGES` and serve-view change (presigned redirect) |
| `collectstatic` forgotten, so e2e or deploy has no CSS (WhiteNoise serves only `STATIC_ROOT` when `DEBUG` is off) | Added to the S0 CI e2e job, `mise e2e`, README deploy notes and the S17 verify command |
| Pillow or `mcp` has no Python 3.15 wheel | S0 step 1 stops early and names which slices change course |
| Token leakage | Secret shown once, only hash stored, revocation immediate (checked on every request), prefix-only in logs |

Rollback: every slice is its own commit; migrations are additive. A bad stock release is recoverable by `verify_stock` (detects) and the audit log (undoes). Before S6 or S7 is merged, nothing user-facing depends on them.

## 7. Rejected alternatives

- EAV for attributes (joins everywhere, awkward forms and audit; see 2.3).
- `DecimalField` or float for grams and meters (inexact on SQLite aggregation; see 2.3).
- Computing `on_hand` and `reserved` live with no cached columns: simpler consistency but no DB-level CHECK for `reserved <= on_hand`; SQLite triggers were rejected as hard to test and maintain.
- A separate `Reservation` table (see 2.2).
- Pinning reservations to specific instances: makes recounts, moves and partial spools painful; reservations hold amounts against the part total.
- Signal-based audit (cannot know actor or token, awkward with bulk updates and F() expressions); explicit recorder in services instead.
- Django REST framework or a separate JSON API: the only machine client is MCP, which calls services directly.
- SDK OAuth `TokenVerifier`/`AuthSettings`: forces an issuer URL and discovery metadata for a server that does not exist (section 3).
- Stateful MCP sessions and SSE: need sticky state across workers for no benefit with request/response tools.
- Photos as SQLite blobs: bloats the single DB file that must be backed up and locked on every write; file storage behind `STORAGES` is swappable and cheap to back up.
- Serving media with WhiteNoise, `static()` or a `MEDIA_URL` route: unauthenticated or wrongly scoped; photos go through login-protected views only. Also not now: X-Accel-Redirect (kept as a documented later option).
- Keeping originals and metadata: EXIF/GPS leakage and storage cost for no inventory use; one re-encoded 2048 px WebP plus a thumbnail is enough.
- Accepting GIF, SVG or HEIC, or trusting client filename and Content-Type: script and decoder risks and no benefit for part photos.
- `ImageField`/Django's form image validation alone, or `django-imagekit`/`sorl-thumbnail`: they validate or resize but do not strip metadata or enforce our caps, and add a dependency; about 40 lines of Pillow do all of it.
- Photos per stock instance and photo upload over MCP: no clear v1 benefit (see 2.7).
- Third-party tree libraries (treebeard, mptt) for locations: a materialized `path` is about 20 lines for a few hundred nodes.

## 8. Open questions

None block any slice. Defaults are chosen; change them before the named slice if the owner disagrees.

1. Token expiry (open in VISION). Recommended: tokens never expire by default, optional expiry date at creation (column and enforcement already in S3).
2. Should Done with a shortfall block or consume partially? Recommended and planned: block with a shortfall list; `allow_partial` is an explicit second step in the UI and a flag in MCP.
3. Should MCP expose `undo_change`? Recommended and planned: no; undo is a human action in the web audit log, which keeps a compromised token from erasing evidence of its own writes.
4. Photo defaults (10 MiB upload, 8 photos per part, 2048 px stored, 30-day purge and undo window, WebP output, part types only, not instances). Recommended: keep them; all are settings in S0 except WebP and part-only scope, which would be new slices of work to change.

## 9. As built: deviations and known limits

All 18 slices (S0 to S19) are landed. Where the build differs from the plan above, this section wins.

- **Open questions 1 to 4 were accepted as recommended.**
- **Inventory URLs** share one `inventory` namespace: each `urls_*.py` module contributes a `urlpatterns` list, and route names must be unique across all five.
- **htmx errors:** `theme/templates/base.html` configures htmx to swap 403, 409, 422 and 503 responses. Views return 422 for validation errors.
- **CSV import (S12):** at most 2000 changing rows per file (`MAX_CHANGES`), to bound how long the SQLite write lock is held (about 2.6 ms per row). Unchanged rows do not count, and the file row cap is still 20000. A stock row with no code, or an unknown code, that would merge into an existing lot is rejected at preview. Known limits: leading and trailing whitespace in cells is stripped, a hand-written codeless row for a tracked part creates a new instance each import, new categories get text-only attributes, `>` in a location name cannot round trip.
- **Photo undo window (S18):** undoing the add of a photo older than the 30-day purge window can leave its files looking old, so the next purge may delete them. A later redo fails with an undo conflict rather than losing data silently.
- **Uploads under ASGI:** Django buffers the whole request body before any view runs, so the upload size cap cannot be enforced there. Set a body limit (about 12 MB) on the reverse proxy.
- **Audit and undo (S14):** the model filter lists models from `AUDITED_APPS` (inventory, projects); add an app there when it becomes audited. The 8-second undo toast from DESIGN.md is not built: undo is a button on the event detail page.
- **MCP (S16):** 16 tools (10 read, 6 write); tool registration happens in `MCPEndpointConfig.ready()`. Quantities are strict decimal text. The tool argument check reaches into a private field of the pinned `mcp` 2.3.0 and fails loudly at import if that changes.
- **Low-stock rule** (`on_hand - reserved < min_stock`) is written in `core/views.py`, `inventory/filters.py`, `inventory/views_catalog.py`, `mcp_endpoint/tools/read.py` and `mcp_endpoint/serializers.py`. Consolidate if it ever changes.
