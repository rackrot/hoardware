---
name: Hoardware
category: Productivity & SaaS
surface: web
description: "Industrial parts-cabinet system for a workshop inventory app: painted steel panels, an amber cabinet for navigation and bins, one teal main action, Barlow Condensed labels, light and dark."
colors:
  background: "#d5dada"
  surface: "#f0f2f2"
  foreground: "#161a1b"
  secondary: "#e8b04b"
  accent: "#006b65"
---

# Hoardware

> Category: Productivity & SaaS

Industrial parts-cabinet system for a workshop inventory app: painted steel panels, an amber cabinet for navigation and bins, one teal main action, Barlow Condensed labels, light and dark.

Exact values live in `theme/static_src/src/tokens.css`, component styles in `theme/static_src/src/components.css`, and every component is shown in `components.html` in the Open Design system `user:hoardware`.

## Product context

- Hoardware is a workshop inventory app for a small shared workshop: what you have, where it is, and which project needs it.
- It covers parts, storage locations, projects with a parts list, shopping, scanning, printed bin labels and an audit log.
- People use a phone at the bench (scan, look up, change stock) and a desk for cataloguing and project planning. Both matter equally; build phone first.
- Stock has four numbers: on hand, reserved by projects, available, and the minimum to keep. Available is on hand minus reserved. Amounts are in pieces, metres or grams.
- A part is "Low" when available is under its minimum. Reserving can make a part low, even though nothing has left the shelf.

## Direction

- Industrial and garage, taken from the logo. The interface is a steel parts cabinet: panels are drawer fronts, each with a label holder, and the current place is the open drawer.
- Personality: practical, dense, plain. Friendly, not playful.
- Character comes from shape, edges and type. Never from rust, rivets, brushed metal, stencil lettering, hazard stripes or tyre marks.

## Colour palette

Every token is one `light-dark()` declaration that follows `color-scheme`. `data-theme="light"` or `"dark"` on any element forces a theme, which is all a later manual toggle needs. Components use tokens, never raw values.

Steel is the ground, amber is the cabinet, teal is the machine you switch on. `--accent` is the teal, for the one main action. Amber has no shared name, so it cannot be picked up as an accent: use `--hw-cabinet`, `--hw-drawer` and `--hw-open` for navigation, bins and the current selection only.

At a glance, light values:

- **Background** (`#d5dada`): machine grey, the page
- **Surface** (`#f0f2f2`): painted steel, panels
- **Foreground** (`#161a1b`): text
- **Muted** (`#454d4f`): secondary text and units
- **Border** (`#5c6567`): edges of panels and controls
- **Accent** (`#006b65`): enamel teal, the one main action
- **Cabinet** (`#e8b04b`): amber, for navigation, bins and the current selection

| Token | Light | Dark | Use |
|---|---|---|---|
| `--hw-bg` | `#d5dada` | `#121516` | Page |
| `--hw-surface` | `#f0f2f2` | `#1d2223` | Panels |
| `--hw-raised` | `#e2e6e6` | `#272d2f` | Panel heads, table heads, hover |
| `--hw-well` | `#c6cccc` | `#0b0d0e` | Part marks, inside of bars |
| `--hw-card` | `#fbfcfc` | `#30383a` | Label holders, fields, plain buttons |
| `--hw-fg` | `#161a1b` | `#e6eaea` | Text |
| `--hw-muted` | `#454d4f` | `#a9b2b3` | Secondary text, units |
| `--hw-border` | `#b3baba` | `#374042` | Lines between rows only, never the edge of a control |
| `--hw-edge` | `#5c6567` | `#7c888a` | Edges of panels, fields and buttons |
| `--hw-cabinet` | `#e8b04b` | `#181c1d` | Side menu, phone bar, bins |
| `--hw-cabinet-edge` | `#7d5410` | `#7c888a` | Drawer edges and pulls |
| `--hw-drawer` | `#f6d48a` | `#272d2f` | Closed drawer |
| `--hw-on-drawer` | `#16181d` | `#e6eaea` | Text on a closed drawer |
| `--hw-open` | `#16181d` | `#e8b04b` | Open drawer: the current place or selection |
| `--hw-on-open` | `#f6d48a` | `#16181d` | Text on the open drawer |
| `--hw-brand-text` | `#724c0e` | `#ebbc63` | Amber as text on steel |
| `--hw-action` | `#006b65` | `#46b8ae` | Main button |
| `--hw-action-hover` | `#00544f` | `#63ccc2` | Main button, hovered |
| `--hw-action-edge` | `#003f3b` | `#1f7f77` | Main button edge and lip |
| `--hw-on-action` | `#f7fcfb` | `#0a1918` | Text on the main button |
| `--hw-link` | `#005c57` | `#6ad3ca` | Links in text |
| `--hw-focus` | `#0a4fa3` | `#66c2ff` | Focus ring |

| Status | Light, tint | Dark, tint | Icon | Words |
|---|---|---|---|---|
| ok | `#1b5e32`, `#cde5d4` | `#7cd591`, `#17321f` | `circle-check` | Available, Reserved |
| warn | `#704100`, `#f5ddab` | `#f0ba59`, `#3a2a0c` | `triangle-alert`, `lock` | Low, Reserved elsewhere |
| short | `#8f2c0d`, `#f4d2c4` | `#ff9e7a`, `#44200f` | `package-minus` | Short by N unit |
| error | `#a00a1c`, `#f5cdcf` | `#ff9a98`, `#471719` | `octagon-x` | Failed |
| info | `#174f80`, `#cddfef` | `#8cc3fc`, `#14304a` | `info` | Note |

Shared Open Design names carry the same values: `--bg`, `--surface`, `--fg` and `--muted` match their `--hw-` twins. The names that differ:

| Shared name | Same as | Watch for |
|---|---|---|
| `--surface-warm` | `--hw-raised` | A second steel tier. It is not warm |
| `--border` | `--hw-edge` | Edge of panels, fields and buttons |
| `--border-soft` | `--hw-border` | Lines between rows only |
| `--accent`, `--accent-on`, `--accent-hover` | `--hw-action`, `--hw-on-action`, `--hw-action-hover` | Main action only |
| `--success`, `--warn`, `--danger` | `--hw-ok`, `--hw-warn`, `--hw-error` | Text and icons on their own tint, `--hw-ok-bg` and so on |
| `--elev-raised` | `--hw-shadow-float` | Undo message and dialogs only, never a panel |

- Status always has an icon and a word. Low, short and error have close hues, so shape and wording tell them apart.
- Amber fills mean cabinet or selection, never warning.
- Printed labels are `#000` on `#fff` in both themes.

### Contrast, calculated from the values above (WCAG 2.x)

| Pair | Light | Dark | Needs |
|---|---|---|---|
| Text on page / panel | 12.4 / 15.6 | 15.1 / 13.3 | 4.5 |
| Secondary text on page / panel | 6.1 / 7.7 | 8.5 / 7.4 | 4.5 |
| Link on page / panel | 5.6 / 7.0 | 10.3 / 9.0 | 4.5 |
| Text on main button / hovered | 6.2 / 8.5 | 7.5 / 9.4 | 4.5 |
| Closed / open drawer text | 12.4 / 12.4 | 11.5 / 9.1 | 4.5 |
| Status text on its own tint, lowest | 5.7 (error) | 7.1 (short) | 4.5 |
| Control edge on page / panel | 4.2 / 5.3 | 5.0 / 4.4 | 3 |
| Drawer edge on cabinet / drawer | 3.4 / 4.7 | 4.7 / 3.8 | 3 |
| Focus ring on page / cabinet | 5.6 / 4.0 | 9.4 / 8.8 | 3 |
| Field error on page / panel | 5.8 / 7.3 | 9.0 / 7.9 | 4.5 |
| Text / plain badge on raised steel | 13.9 / 6.9 | 11.5 / 6.5 | 4.5 |
| Selected status tab on page / panel | 12.6 / 15.8 | 9.4 / 8.2 | 3 |
| Text / secret edge on warn tint | 13.2 / 4.5 | 11.4 / 3.8 | 4.5 / 3 |
| Control edge on raised steel | 4.8 | 3.8 | 3 |

Recalculate when a token changes. `UNVERIFIED`: colour-vision simulation of the status badges.

## Typography

- Display: "Barlow Condensed", "Arial Narrow", "Roboto Condensed", system-ui, sans-serif
- Body: system-ui, -apple-system, "Segoe UI", sans-serif
- Mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace

Barlow Condensed (SIL OFL 1.1, three self-hosted Latin files in `theme/static/css/fonts/`) is for titles, labels and buttons. To drop it, remove its name from `--font-display`; the system condensed font takes over.

| Role | Size and weight | Use |
|---|---|---|
| Figure | 44 / 700 head | The one number a panel is about, with its unit |
| Title | 36 / 700 head, uppercase | Page name, one `h1` per page |
| Heading | 24 / 600 head | Section text, empty states |
| Label | 18 / 600 head | Fields, buttons, menu, label holders |
| Table head, badge, phone bar | 16 / 600 head | |
| Body | 16 / 400 system, line height 1.5 | Up to 65 characters a line |
| Data | 16 mono, tabular | Codes, and figures in tables |
| Small | 14 system | Smallest size on screen |

Uppercase only for page titles, label holders and side menu drawers. Buttons, fields, badges and text use sentence case.

## Spacing and shape

- 4px base: 4, 8, 12, 16, 24, 32, 48. `--space-5` (20px) exists only because the shared names need it; no component uses it.
- Corners: 2px badges and label holders, 3px buttons and fields, 4px panels and drawers. Round only for drawer pulls.
- Edges: 1px on panels, 2px on controls and drawers, 3px on the label holder frame.
- Shadow only on things that float: the undo message and dialogs.
- Control heights: 36px small (desktop tables), 44px normal, 56px at the bench.
- Side menu 15rem, page content up to 80rem.

## Motion

Movement only shows where you went or what changed. Nothing plays by itself. Things leave in 240ms and arrive in 360ms (`--motion-fast`, `--motion-base`), and there are no other speeds, no bounce and no library. Arrivals start gently, speed up and settle (`--ease-standard`): a start that covers most of the distance at once looks jerky.

The app is made of separate pages from the server, so the movements are all in `theme/static_src/src/components.css`. The browser starts the page changes, and htmx or the server sets the classes for the rest. No script of ours is needed.

| Change | What moves | How |
|---|---|---|
| Page | The old one fades, the new one rises 24px. The menu stays where it is | `@view-transition`, already in the styles. Nothing to add |
| Opening or leaving a part | Its picture tile travels between the list and the part's page | The same `style="view-transition-name: part-12"` on the `.hw-thumb` of both pages |
| Drawer, tab or bin | The fill changes and the pull widens, 240ms | `aria-current` |
| Number | Only a number that changed: up when added, down when used | The server adds `.hw-up` or `.hw-down` in the htmx response |
| Badge, readiness bar, field error | Fades in once, in place | The server adds `.hw-appear` in the htmx response |
| A block replaced by htmx | The old content fades, then the new content fades in | `.hw-fade` on the target, with `hx-swap="innerHTML swap:240ms settle:20ms"` (the app has no settle delay by default, so without it the new content does not fade in) |
| Undo message | Rises 24px, stays 8 seconds, then fades. It waits while pointed at or focused. A new one replaces the old | `.hw-toast.hw-toast-auto` |
| Dialog | Rises 24px over a dimmed page, then fades | `showModal()`, `close()` |
| Loading | Placeholder rows cover the old ones, only after 150ms | `.hw-wait` around the results and a `.hw-loading`; `hx-indicator` points at it |
| Working button | "Saving" and a spinner after 150ms, one turn every 800ms. It keeps its width | `.hw-btn-wait` in a form or button that sends an htmx request |

- A `view-transition-name` appears once on a page. Two the same, and the browser skips the whole movement. Show one undo message at a time for the same reason.
- Put `.hw-up`, `.hw-down` and `.hw-appear` in htmx responses only, never in a full page, or they play on every load.
- htmx sets `.htmx-request`, `.htmx-swapping`, `.htmx-settling` and `.htmx-added` itself. Leave its own view transitions off.
- A control never waits for a movement. One tap changes stock, and the next tap counts at once: `hx-sync="this:queue all"`.
- "Saving" shows for htmx requests. An ordinary form post shows the browser's own loading sign.
- A pressed button moves its lip at once, with no layout shift.
- Search results do not move while someone types, and sections do not appear on scroll.
- Never add a wait to show a loading state.
- Move and fade only. Do not animate size or position in the layout.
- Under reduced motion everything switches at once, and the words still say what happened. The undo message still leaves after 8 seconds. A browser without page transitions changes pages at once too.

The sample app draws its screens in the browser, so it starts the same movements from `assets/motion.js`: `swapScreen()`, `play()` and `leave()`. The real app does not ship that file. `preview/motion.html` plays each movement. The sample app, that file and the preview are in the Open Design system `user:hoardware`.

## Icons and part marks

`theme/templates/icons.svg` is one sprite for a server template: include the file as the first thing in `body`. `assets/icons.js`, in the Open Design system `user:hoardware`, adds the same symbols from a script, for pages without a server. Then use `<svg class="hw-icon" aria-hidden="true"><use href="#i-search"/></svg>`.

- Lucide only, 20px, 24px in the phone bar, 2px line, `currentColor`. An icon-only control has an accessible name.
- Part marks are twelve extra symbols on the same grid: `bolt`, `nut`, `washer`, `screw`, `bearing`, `extrusion`, `spool` (filament), `fuse`, `tie` (cable ties), `wire`, `sheet`, `caster`. The symbol is `i-part-` and the name, so `i-part-spool`. Use one where a part has no photo.
- Usual meanings: `trash-2` delete, `pencil` edit, `upload`, `download`, `user`, `log-out`, `funnel` filter, `ellipsis` more, `map-pin` locations, `shopping-cart` shopping, `database` data, `history` audit, `key-round` tokens, and `chevron-left`, `-right`, `-up`, `-down`.

## Images

- A part shows its own photo. A part without one shows the mark for its kind, never a grey box.
- A part image sits in a square tile (`.hw-thumb`): 48px in lists, 72px on the part's page on a phone, 96px on wider screens. The part's name is always beside it.
- The open drawer with eyes (`theme/static/img/empty-drawer.svg`) is for empty screens only.
- `assets/images/` in the Open Design system `user:hoardware` also holds screens of the sample app, light and dark, for showing what Hoardware looks like. Take them again when the design changes.

## Logo

`theme/static/img/hoardware-logo.svg`: an amber parts cabinet with a dragon looking out of one open drawer. Never redraw or recolour it. Clear space of one small drawer on every side, 32px minimum. On the amber cabinet it sits on a plate with the name (`.hw-brand` in `.hw-sidebar`).

## Components

| Component | Class | Rule |
|---|---|---|
| Side menu | `.hw-sidebar.hw-cabinet`, `.hw-drawer` | Dashboard, Parts, Scan, Projects, Locations, Shopping, Labels, Data, Audit, Tokens, Log out. Log out is a button in a form. Current page has `aria-current="page"` and becomes the open drawer |
| Phone bar | `.hw-tabbar`, `.hw-tab` | Home, Parts, Scan, Projects, More. Scan is centre, raised, teal |
| More | `.hw-more`, `.hw-more-menu` | Last in the phone bar: a `<details>` whose `<summary>` is a `.hw-tab`. Holds Locations, Shopping, Labels, Data, Audit, Tokens, Log out. Opens upwards, and scrolls inside itself in a short window |
| Login | `.hw-login` | Logo and name over one panel, centred. No menu |
| Panel | `.hw-panel`, `.hw-panel-head`, `.hw-holder` | Every titled panel has a label holder. No icon beside the title |
| Button | `.hw-btn`, `-primary`, `-danger`, `-small`, `-bench` | One primary per screen. Name the action |
| Field | `.hw-field`, `.hw-input`, `.hw-error` | Label above, unit beside, error under with the fix |
| Form from the server | `.hw-form` | One class on the form styles bare labels, fields, help text and error lists, as `form.as_div` writes them. Errors move under the field |
| File field | `.hw-input` or `.hw-form` on `type="file"` | Say which files it takes in the label |
| Edit in a row | `.hw-inline` | A small form in a table cell: hidden label, field, Save. Full height on phone cards |
| Filter bar | `.hw-filters` | In a panel above the results. The first field is the search, and the widest |
| Status tabs | `.hw-segments` | Links. The current one has `aria-current="true"` and the open drawer fill |
| Pages | `.hw-pager` | Previous, "Page 2 of 5", Next, with `rel="prev"` and `rel="next"`. Leave out a link that goes nowhere |
| Badge | `.hw-badge[data-status]` | Icon and word, always. Without a status it is plain steel |
| Project status | `.hw-badge` | Planned (`circle-dashed`), Active (`info`, `circle-play`), Done (`ok`, `circle-check`), Cancelled (`ban`) |
| Import result | `.hw-badge` | New (`ok`, `circle-plus`), Update (`info`, `pencil`), Skipped (`chevrons-right`), Error (`error`, `octagon-x`), No change (`check`) |
| Notice | `.hw-notice[data-status]` | Says what happened and the next step |
| Figures | `.hw-figures`, `.hw-figure-main` | Related numbers share one panel. Never a row of equal cards |
| Table | `.hw-table`, `.hw-table-cards` | Figures right-aligned with units. Cards below 48rem; keep the `table`, `rowgroup`, `row`, `columnheader` and `rowheader` roles, as `display` can remove them; a `td` needs none (`role="cell"` is redundant and fails lint). On a cell with nothing to show, the template adds `.hw-cell-empty`: spaces inside the cell stop `:empty` from matching. Wrap a number and its unit in `.hw-qty`. A table too wide for its panel scrolls inside it |
| Part tile | `.hw-thumb` | Photo (`<img>`, cropped to the square), or part mark |
| Photos | `.hw-gallery` | Whole photo, caption, order buttons and Remove. Buttons name the photo they act on |
| Location tree | `.hw-tree`, `.hw-tree-row` | Nested lists, name and count in each row |
| Bins | `.hw-bins`, `.hw-bin` | A location's children in name order; the part's bin is open. No position data needed |
| Location path | `.hw-crumbs` | Full path as text |
| Readiness bar | `.hw-bar`, `.hw-legend` | Solid reserved, diagonal available, upright reserved elsewhere, outlined short. Always with the legend |
| Undo message | `.hw-toast` | After every stock change. 8 seconds, pauses on hover and focus; a plain message with no button stays 3. Its button is 44px. Never the only copy of an error |
| Undo message from the server | `.hw-toast-auto` with `.hw-toast` | Leaves by itself after 8 seconds, or 3 with no button. Undo is a button in a form |
| Dialog | `.hw-dialog` | Native `<dialog>`, only for actions that cannot be undone |
| Shopping list | `.hw-list`, `.hw-strike` | Checked is a tick and a line through |
| Disclosure | `.hw-disclosure` | A `<details>` for a less common action. Also fits inside a panel |
| Before and after | `.hw-table.hw-diff` | Old value in `<del>`, new in `<ins>`, under Before and After headings. Write "Not set" for no value |
| One-time secret | `.hw-secret` in a warn notice | Says it will not be shown again. One tap selects all of it |
| Empty | `.hw-empty` | What goes here and the first action. The open drawer with eyes appears only here |
| Loading | `.hw-skeleton` | Blocks in the shape of the rows |
| Bin label | `.hw-print-label` | 70 × 30 mm: name up to three lines, location, code. QR code 20 mm with 4 mm of white round it, as an `<img>` or an inline `<svg>` with an accessible name. The app's code holds a full URL, so it is denser than the samples here: keep the 20 mm and test a print |

### States

| State | Treatment |
|---|---|
| Hover | Fill changes one step, only where the device can hover |
| Pressed | The lip moves from the bottom edge to the top. No layout shift |
| Focus | 2px ring, 2px offset, on every control |
| Selected | Open drawer fill, a wider pull and `aria-current` |
| Disabled | Muted text, light edge, no lip. Prefer enabled and explain on press |
| Working | Spinner and "Saving"; block a second press |
| Error | Edge, icon and text under the field; keep what was typed |

## Voice

Short, plain and practical. The examples are the wording used in the guide and the sample app.

| Where | Rule | Example |
|---|---|---|
| Button | Name the action, never "Submit" | Reserve all |
| Field error | Say what to enter | Enter a whole number, 0 or more. |
| Failure | What happened, what was saved, what to do next | The import stopped at row 14. The quantity is missing. Nothing was saved. Fix the row and import the file again. |
| Stock change | What was done, with amount, unit and part | Used 3 pcs of Cable tie |
| Status | The words in the status table | Reserved elsewhere |
| Empty | What goes here and the first step | Start by adding a storage location, then the parts you keep in it. |
| Confirming | Name the thing, and say that it cannot be undone | Delete Blade fuse 10 A and its stock record? This cannot be undone. |

- Use the workshop's own words: use, receive, reserve, release, on hand, available, minimum.
- British spelling and sentence case.

## Behaviour and access

- Stock: on hand is the main figure, then reserved, available and minimum. Zero shows as 0. One tap changes stock, with no confirmation.
- Join a number to its unit, and the parts of a size, with non-breaking spaces: `20 × 20 mm` never splits.
- Reflow at 320px and at 200% text size with no sideways scroll. Phone cards keep every field.
- Side menu from 64rem, phone bar below it. The phone bar reserves space so it never covers the last row.
- Targets are at least 44px at the bench, 24px elsewhere.
- Results, errors and undo messages go through a live region. When a swap replaces the focused control, focus returns to its replacement or to the heading.
- Every drag has a button equivalent.
- `light-dark()` needs Chrome 123, Firefox 120 or Safari 17.5, all from 2024 or earlier.

## Anti-patterns

- Rust, rivets, brushed metal, stencil lettering, hazard stripes, tyre marks. The shapes do the work.
- Gradients, glows and blur. Patterned fills belong to the readiness bar only.
- Amber on a button or as a warning.
- A second teal button. If two actions look equally important, decide which one people came for.
- A row of equal cards with one number each. Related numbers share one panel.
- An icon beside a panel title.
- Uppercase sentences.
- Rounded cards, pill buttons and shadows on panels.