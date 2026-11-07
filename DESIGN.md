# Design: hoardware

## Scope and evidence
- Surfaces and users: the whole web UI (Dashboard, Parts, Locations, Projects, Shopping, Scan, Audit; plan slices S8-S15, S19) for a small shared workshop. Users work on a phone at the bench (QR scan, quick lookup, stock adjust) and at a desk (cataloging, BOM planning). Phone and desktop are equal; design mobile-first.
- Sources inspected: `docs/VISION.md`, `docs/PLAN.md`, `assets/hoardware-logo.svg`, `theme/templates/base.html`, `theme/static_src/src/styles.css`. Today the app has no design system: `base.html` uses stock Tailwind grays (`bg-gray-50`, `text-gray-900`) and no theme, nav or tokens. This file is the first standard.
- Established (owner decisions): workshop-utility personality, warm, practical, dense, friendly not playful; light and dark from `prefers-color-scheme` on day one (manual toggle later); same semantic tokens redefined for dark, not inverted; left sidebar on desktop, bottom tab bar plus More on phone, Scan prominent; system font stacks and mono for data, no webfonts or CDN; inline Lucide SVG icons (ISC licence); status is never color alone.
- `UNCONFIRMED` brand assumptions: logo colors are amber #E8B04B (cabinet), #B98424, #F6D48A, teal #2BB3A3 (dragon), ink #16181D, brown #8A5E14. Mapping amber to brand/structure and teal to action is a proposal. The hue-80 warm tint of neutrals is a proposal.

## Foundations

### Color roles
Author in OKLCH `oklch(L C H)`; ship the hex as fallback. Token names are semantic; components never use raw values. Surfaces are off-white and soft ink, never `#fff`/`#000`. Neutrals are tinted toward hue 80.

| Token | Light | Dark | Use |
|---|---|---|---|
| `--color-bg` | oklch(.975 .006 85) `#F9F6F2` | oklch(.19 .008 80) `#161310` | page |
| `--color-surface` | oklch(.992 .004 85) `#FEFCF9` | oklch(.23 .009 80) `#1F1C18` | cards, tables, sidebar |
| `--color-raised` | oklch(.96 .008 85) `#F4F1EC` | oklch(.27 .010 80) `#292621` | table header, hover row, inset |
| `--color-fg` | oklch(.22 .012 80) `#1E1A14` | oklch(.94 .008 85) `#EEEBE5` | body text |
| `--color-muted` | oklch(.46 .012 80) `#5C5751` | oklch(.74 .010 85) `#AEAAA4` | secondary text |
| `--color-border` | oklch(.88 .010 85) `#DAD7D0` | oklch(.34 .010 80) `#3B3732` | decorative separators only |
| `--color-control` | oklch(.58 .012 80) `#7E7A73` | oklch(.60 .012 80) `#848078` | input, checkbox, button outlines |
| `--color-brand` | oklch(.52 .10 75) `#8A5F18` | oklch(.82 .12 82) `#EBBC63` | amber text, active nav marker, links to structure |
| `--color-brand-fill` | oklch(.80 .13 82) `#E7B551` | same | logo-colored fills, selected-nav background, icons; text on it is `--color-fg` |
| `--color-action` | oklch(.50 .09 190) `#00736F` | oklch(.72 .10 190) `#4AB9B2` | primary button fill |
| `--color-on-action` | oklch(.99 .004 190) `#F9FDFC` | oklch(.20 .02 190) `#0B1918` | text on primary |
| `--color-action-text` | oklch(.46 .09 190) `#006763` | oklch(.80 .10 190) `#67D2CC` | teal links and text buttons |
| `--color-focus` | oklch(.45 .12 230) `#005F8A` | oklch(.78 .12 230) `#59C5F5` | focus ring (blue, distinct from amber and teal) |

Raw logo colors: `#E8B04B` and `#2BB3A3` fail as text on the light surface (1.8:1 and 2.4:1) so they are never used for text or as a control's only boundary there. Raw amber is allowed for fills, the logo and icons that carry no meaning alone; teal appears only through the `--color-action*` tokens. On dark, amber and teal both clear 7:1, but use the dark-sibling tokens above, not the raw values.

Status tokens (`--color-ok`, `--color-warn`, `--color-short`, `--color-error`, `--color-info`), text and icon color on the surface, with a tinted `-bg` at about L .95 light / .27 dark:

| Status | Light | Dark | Icon (Lucide) | Label |
|---|---|---|---|---|
| ok | oklch(.46 .11 150) `#1D6835` | oklch(.80 .13 150) `#7CD591` | `circle-check` (circle) | Available |
| warn | oklch(.50 .12 70) `#8E5400` | oklch(.82 .13 80) `#F0BA59` | `triangle-alert` (triangle) | Low stock / Reserved elsewhere |
| short | oklch(.48 .15 35) `#A03317` | oklch(.78 .14 40) `#FF9670` | `package-minus` (box, minus) | Short by N |
| error | oklch(.48 .19 25) `#B00A1D` | oklch(.78 .14 25) `#FF9189` | `octagon-x` (octagon) | Failed |
| info | oklch(.46 .11 250) `#1D5B92` | oklch(.80 .10 250) `#8CC3FC` | `info` (circle, i) | Note |

Lucide icon names are `UNVERIFIED` against the installed set. Color-vision rule: warn, short and error sit at close hues, so they must differ by icon silhouette (triangle, box, octagon) and by the text label, never by hue. The status text is always in the badge. `UNVERIFIED`: no CVD simulation has been run; do it on the rendered badges.

### Contrast results (computed in `/tmp`, WCAG 2.x relative luminance)

| Pair | Light | Dark | Need |
|---|---|---|---|
| fg / bg and surface; muted / bg and raised | 16.1 / 16.9; 6.6 / 6.4 | 15.6 / 14.3; 8.0 / 6.5 | 4.5 |
| brand, action-text, focus on bg and surface | 5.2-6.8 | 8.7-10.5 | 4.5 text, 3 focus |
| on-action / action; fg / brand-fill | 5.6; 9.2 | 7.6; 9.2 | 4.5 |
| control on bg and surface | 4.0 / 4.2 | 4.7 / 4.3 | 3 |
| ok, warn, short, error, info on bg and surface (lowest) | 5.7 (warn) | 7.8 (error) | 4.5 |

`--color-border` measures 1.3 (light) and 1.6 (dark): it may separate rows and cards but never be the only edge of an input, button or checkbox. Re-run the check whenever a token changes; any text-on-tint pair (status `-bg`) is `UNVERIFIED` until measured.

### Typography
System stacks only. Sans: `system-ui` family. Mono: `ui-monospace` family, used for part numbers, SKUs, quantities, thread sizes, with tabular figures. Body is at least 16px on inputs (prevents iOS zoom); table text may be 14px on wide screens.

| Role | Size / weight | Notes |
|---|---|---|
| Display | 30 / 700 | dashboard totals, empty-state title only |
| Heading | 24, 20, 16 / 600 | page, section, card title; one h1 per page |
| Body | 16 / 400, line height 1.5 | prose capped near 65ch |
| Label | 14 / 500 | field labels, column heads, badges, nav; sentence case |
| Data | mono 14-16 / 500 | right-aligned in tables; unit in sans `--color-muted` after the number |

No weight change between states. Scale steps are the only sizes used.

### Spacing, layout, shape, elevation
- Rhythm: 4px base; steps 4, 8, 12, 16, 24, 32, 48. Table rows 40px on wide screens (comfortable 48), phone cards 12px padding.
- Widths: page content max 80rem; forms and detail panels 40rem; tables fill the content area. Sidebar 14rem (icons plus labels).
- Shape: radius 6px controls, 10px cards and sheets, full for badges and thumbs-in-circle avoided (thumbs are rounded squares).
- Elevation by lightness steps (bg, surface, raised). Shadows only for floating layers (toast, menus, bottom bar), and a 1px `--color-border` on surfaces.
- Icons: Lucide only, 20px default, 24px in tab bar, `currentColor`, stroke width constant. An icon-only control has an accessible name.

## Patterns and states

### Product objects
- **Part row (desktop) / card (phone):** thumb 40px (placeholder when no photo), name, category, quantity with unit, location, low-stock flag. Card keeps thumb, name, quantity+unit and location; category moves to a secondary line; the whole card is the link. Photo grid is a later option, not specified.
- **Stock quantity:** mono number plus unit (`pcs`, `g`, `m`) in muted sans; "on hand" is primary, "reserved" and "available" appear on the detail page. Never an unlabeled bare number. Zero is shown as 0, not blank.
- **Low-stock flag:** warn badge with `triangle-alert` and the text "Low", shown when on hand is under the part's minimum; appears with the quantity, not at the row's far edge.
- **BOM line:** part, needed quantity, status badge (Available / Short by N / Reserved elsewhere, each icon plus text), line actions. **Project summary bar:** a segmented bar (held, available, short) with a text legend and counts ("12 of 15 lines ready"); segments differ by fill pattern as well as color.
- **Location breadcrumb:** `Shop > Shelf 2 > Bin A3`, each level a link, truncates in the middle on narrow screens and keeps the last level; the full path is available as text.
- **Photo gallery:** primary photo first, thumbs below, tap opens a viewer; every image has alt text built from the part name; placeholder is a neutral Lucide `image` tile, not the logo.
- **Scan quick-action panel:** opened by a QR scan on the part or bin page. Top: location breadcrumb and primary photo. Then current quantity (Display size), large `-` and `+` buttons, "Use N" with a numeric field and unit, and a "Move" action. Primary targets are 56px high, at least 44px always. One tap changes stock; no confirm dialog.
- **Undo toast:** appears after every stock change near the bottom (above the tab bar on phone), "Used 3 pcs. Undo", stays 8 seconds and pauses on hover and focus; Undo reverts through the audit trail. A toast never carries the only copy of an error.
- **Forms:** visible labels, right `type`/`inputmode`, unit shown beside quantity fields. htmx inline validation runs on blur and on submit, not per keystroke; the error appears under the field with the fix and keeps input. Phone forms have a sticky bottom Save bar.
- **Shopping list:** grouped by project or supplier, rows with part, missing quantity with unit, optional supplier link and price; checkable rows (checked state is a checkmark plus strike-through, not color). Link opens externally with an icon cue.
- **Empty / loading / error:** empty states say what the screen is for and offer the first action (the dragon logo may appear once, small, on Parts and Projects only). Loading uses skeletons matching the final row/card layout. Errors say what failed and the next step and keep the user's work.

### State matrix (buttons, inputs, nav items, rows, badges-as-links)

| State | Treatment |
|---|---|
| Default | tokens above; one primary (`--color-action` fill) per view |
| Hover (pointer only) | one lightness step on fill or `--color-raised` background; no layout shift |
| Focus (keyboard) | 2px `--color-focus` ring with 2px offset on every control, never removed |
| Active / pressed | one step darker than hover; no motion beyond color |
| Selected | `--color-brand-fill` marker plus `aria-current`/`aria-selected`; also a non-color cue (bar or check) |
| Disabled | muted text, no pointer; reason in nearby text; prefer enabled and validate on click |
| Loading | button keeps its width, shows a spinner and label "Saving", blocks double submit |
| Error | `--color-error` text and icon under the field, field outline stays `--color-control` plus error icon |
| Success | inline check by the control; toast only for background or cross-surface events |

## Responsive and accessible intent

### Responsive rules
- Layout is built for 320px first and must reflow without horizontal scroll at 320px and at 200% text zoom (except data tables explicitly scrolled).
- Sidebar becomes the bottom tab bar where the content area can no longer hold a table with its five primary columns, decided by content, not device. Starting point: about 64rem (`UNVERIFIED`; confirm in render). Tabs: Dashboard, Parts, Scan, Projects, More (Locations, Shopping, Audit). Scan is the center, raised and filled with `--color-action`, 56px.
- Wide screens: dense table, sticky header, identifying column (name) pinned if it scrolls sideways, sortable columns show current sort. Narrow: each row becomes a card with the same fields in priority order; no information is dropped, only reflowed.
- Content priority on phone: name, quantity+unit, location, status; secondary fields collapse behind the card, not behind a hover.
- Bottom bar and sticky Save bar reserve space so they never cover focused fields or the last row (safe-area insets respected).

### Accessibility criteria (WCAG 2.2 AA)
- Contrast: text 4.5:1, large text, icons, control boundaries and focus 3:1, in both themes (see tables).
- Targets: primary bench actions at least 44px; everything else at least 24px with spacing (WCAG 2.5.8 minimum).
- Keyboard: every action reachable and operable; logical order; skip link to main; visible focus is never obscured by sticky bars (2.4.11). Row actions are keyboard reachable.
- Labels: every input has a programmatic visible label; icon-only buttons have names; status badges expose the text, not just an icon.
- htmx swaps: results of an action, validation errors and toasts announce through a polite live region (`role="status"`; errors that block a task use `role="alert"`); focus moves to the new content when a swap replaces the focused element; a swap never discards typed input.
- Motion: only 100-200ms transitions on state change (toast, menu, sheet); no theme-switch animation; `prefers-reduced-motion` removes all but opacity changes; nothing auto-plays.
- Drag alternatives: any drag (reorder, move stock to a location) has a button or menu equivalent (Move to..., Up/Down).
- Theme: set `color-scheme: light dark` so native controls follow; on a future manual toggle, store the choice and apply before paint.
- Zoom and orientation: no orientation lock; content works at 200% zoom and in landscape.

## Validation and ownership

### Review scenarios
Render each screen below in light and dark at about 1280px, 390px and 320px, and at 200% text zoom, with realistic long names, a 4-level location path, zero photos, and 500 parts:
1. Parts list and filters: table to card, thumbs, low-stock flag, sort, empty and no-results states.
2. Part detail with gallery and stock lots; edit form with an htmx validation error.
3. Scan page from a QR link: adjust stock with one tap, undo toast works, one-handed on a phone.
4. Project detail: BOM with all three statuses, summary bar legible in grayscale and with CVD simulation.
5. Locations tree and breadcrumb; Shopping list; Audit list with an undo.
6. Navigation: sidebar and bottom bar switch, More menu, active item, focus ring on every item.
Acceptance: the contrast table still holds with the shipped hexes; no horizontal scroll; every control passes the state matrix; keyboard-only completion of scenarios 2 and 3; live-region announcements checked in a screen reader (`UNVERIFIED` until run).

### Ownership
- Design decides: token roles and values, status vocabulary and icons, nav structure, density, the information shown per object, state treatments, and the acceptance criteria above.
- Implementation decides: how tokens map to the Tailwind 4 theme and `base.html`, markup and component structure, htmx wiring and swap targets, icon embedding, breakpoint implementation, and tests.

### Open questions
- Confirm the brand mapping (amber brand, teal action) and the warm neutral tint (`UNCONFIRMED`).
- Exact sidebar-to-bottom-bar breakpoint and the toast duration, to settle after a first render.
- Whether the dark `--color-brand-fill` should be dimmed for large areas (a selected-nav fill glare check).
- Manual theme toggle placement and storage (later).
- Photo-grid view for Parts, and the logo's treatment on small headers (the logo's own contrast on `--color-bg` is not measured, `UNVERIFIED`).
