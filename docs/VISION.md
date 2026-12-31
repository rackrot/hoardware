# Vision

hoardware is a web interface, with an MCP endpoint, for makers to catalog every part and odd and end in their workshop (filament, bolts, screws, standoffs, ESP32 boards, wire) and to check that a project has everything it needs before starting.

## Users

One shared workshop with a few logins (a person, a household or a small makerspace). No multi-tenancy: all users see the same inventory.

## Inventory model

- **Part types** belong to a category (Fasteners, Filament, Boards, Wire, ...). Each category defines its own flexible attributes, for example thread size and length for screws, or color and material for filament.
- **Units.** Each part type declares one unit: count, grams or meters. Stock and reservations use that unit.
- **Instances.** Individual physical things (a spool, a board) are tracked as instances with their own remaining amount, as well as in totals per part type.
- **Locations** form a nested tree (Shop > Shelf 2 > Bin A3). One part type can be split across several locations.

## Projects and reservations

- A project has a bill of materials made of exact part types and quantities.
- The availability check compares the bill of materials against stock that is not already reserved by other projects.
- Reserving holds stock for a project in progress or planned.
- When a project is marked used, its reservations convert to consumed and stock drops. Cancelling a project releases its holds.
- When a project is short, hoardware generates a shopping list of missing parts and quantities, with an optional supplier URL and price per part. There is no ordering and no price tracking.

## Data entry

- Web forms for parts, stock and projects.
- CSV import and export for bulk loading an existing collection.
- Printable QR/barcode labels for bins and parts, and scanning to look up or adjust stock.

## MCP endpoint

Read and write. An AI client can search stock, check a project's availability, add, edit and delete parts, categories and locations, view, upload (from a file or a public image address) and manage part photos, adjust and move stock, bulk import parts and stock from CSV, create, rename and re-plan projects, create or release reservations, tick the shopping list and look up label codes. This requires authentication tokens and an audit trail of changes.

## Project lifecycle

States: Planned, Active, Done, Cancelled. Planned and Active projects hold reservations. Done converts them to consumed. Cancelled releases them.

## Low stock

Each part type has an optional minimum. Anything below it is flagged on a dashboard, feeds the shopping list and can be queried over MCP. There are no email or webhook notifications.

## MCP authentication

Per-user API tokens, created and revoked in the web UI. Each token can optionally be read-only. The audit trail records the user and token behind every change.

## MCP writes

Writes apply immediately. Each is logged with user, token and before/after values, and can be undone from the audit log. A read-only token scope covers the cautious case.

## Web login

Django's built-in username and password auth. An admin creates accounts.

## Decisions

- Tokens have no expiry by default, with an optional expiry date set at creation.
- Marking a project Done with a shortfall is blocked and lists what is missing. A partial consume is an explicit option in the UI and a flag over MCP.
- Undo is web-only. MCP does not expose it, so a leaked token cannot erase its own changes.
