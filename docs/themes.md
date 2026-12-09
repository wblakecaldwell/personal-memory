# Web Console Themes and Workspace Layouts Specification

*Written in accordance with ASD-STE100 (Simplified Technical English).*

This document specifies the Theme system, Workspace Layout system, Live Preview workflow, and persistent UI Preferences for `scripts/memory_web.py`.

See also: [Web Console Walkthrough](web-console.md) and [GLOSSARY.md](../GLOSSARY.md).

---

## 1. System Architecture and Persistence

The Web Console stores saved UI Preferences in machine-local **Runtime State** at `~/.local/state/private-memory-vault/ui_prefs.json`.

- **File permissions:** The server writes `ui_prefs.json` atomically through a temporary file with mode `0600`.
- **Default values:** When `ui_prefs.json` does not exist, the server uses `theme = "dark"` and `layout = "topbar"`.
- **Server-side injection:** On each `GET /` request, `render_html()` reads `ui_prefs.json` and writes `data-theme` and `data-layout` directly into the `<html>` element. The page loads with the saved appearance and does not flash the default theme.
- **Demo and test isolation:** When `--demo` runs, `MEMORY_STATE` points to a temporary directory. Demo runs do not modify your real `ui_prefs.json`.

### HTTP Endpoints

| Method | Path | Security | Request / Response Specification |
| --- | --- | --- | --- |
| `GET` | `/api/ui/prefs` | Loopback `127.0.0.1` + `Host` check | Returns JSON `{"theme": "<id>", "layout": "<id>"}`. |
| `POST` | `/api/ui/prefs` | Loopback + `Host` check + `X-CSRF-Token` | Accepts optional `theme` and `layout` strings. Validates both values against `UI_THEMES` and `UI_LAYOUTS`. Returns HTTP `400` on invalid values and HTTP `403` on a missing or invalid CSRF Token. |

### Chrome Adaptation

Each Theme defines one of two chrome modes:

- **Terminal mode (`dark`, `light`, `amber`):** Displays monospace typography and ASCII box-drawing prefixes (`┌─[ ... ]`, `├─[ ... ]`, `[1] CONSOLE`).
- **Modern mode (`modern`, `editorial`, `nordic`, `arctic`, `charcoal`, `atelier`):** Displays proportional UI typography and clean section titles (`Personal Memory`, `Console`, `Open Loops`, `Topic Allocation`).

---

## 2. Live Preview Procedure

Use the Settings tab (`[7] SETTINGS`, shortcut `7`) to test any Theme and Workspace Layout before you save changes to disk.

![Settings Theme and Layout Gallery](screenshots/themes/settings.png)

### Preview and Save Procedure

1. Open the `[7] SETTINGS` tab.
2. Click **PREVIEW** on a Theme card or a Workspace Layout card.
   - The Preview Banner appears at the top of the window.
   - The browser stores the active preview in `sessionStorage` and does not write to `ui_prefs.json`.
3. Open other tabs (`Console`, `Open Loops`, `Vector Space`, `Memory Vault`, `Pipeline`, `Logs & SQL`) to inspect the preview.
4. Click **COMMIT & SAVE** in the Preview Banner to write the selection to `ui_prefs.json`.
5. Alternatively, click **REVERT** in the Preview Banner to restore your saved Theme and Workspace Layout.

> **Note:** If the Web Console process restarts while a browser tab stays open, the server generates a new per-session CSRF Token. Refresh the browser page to load the new token. Your active preview stays in `sessionStorage` across the refresh.

---

## 3. Workspace Layouts Specification

The Web Console supports four Workspace Layouts (`UI_LAYOUTS`). Each layout changes the outer navigation shell and maximum content width without altering tab functionality.

| Layout ID | Display Name | Max Width | Shell Behavior |
| --- | --- | --- | --- |
| `topbar` | Classic Top Bar *(default)* | `1280px` *(Vector Space and Logs expand to `1760px` / `98vw`)* | Horizontal navigation bar at the top of the workspace. |
| `wide-topbar` | Wide Top Bar | `min(1760px, 98vw)` on all tabs | Horizontal navigation bar at the top with full-width content across every tab. |
| `sidebar` | App Shell (Left Rail) | `min(1760px, 98vw)` | Fixed `256px` sticky left navigation rail on desktop (`> 980px`); collapses to a top bar on narrow viewports. |
| `zen` | Compact Focus | `1280px` *(Vector Space and Logs expand wide)* | Hides secondary header metadata and the bottom shortcut bar to increase vertical workspace height. |

### App Shell (`sidebar`) with Active Preview Banner

![App Shell Left Rail Layout with Live Preview Banner](screenshots/themes/layout-sidebar-preview.png)

---

## 4. Theme Gallery and Specification

The Web Console provides nine offline Themes (`UI_THEMES`). Every Theme adjusts color tokens, typography, corner radius, shadows, spacing, and 2D Vector Space canvas colors with zero external fonts or CDNs.

All screenshots below show isolated `--demo` fixtures (`beacon-cli`, `papertrail`, `sourdough-log`, `homelab-net`).

| Theme ID | Display Name | Mode | Typography | Corner Radius | Button Shape |
| --- | --- | --- | --- | --- | --- |
| `dark` | btop Terminal *(default)* | Terminal | Monospace | `0px` | Sharp (`0px`) |
| `light` | btop Daylight | Terminal | Monospace | `0px` | Sharp (`0px`) |
| `modern` | Modern Slate | Modern | System Sans | `12px` | Rounded (`8px`) |
| `editorial` | Warm Paper & Ink | Modern | Serif Headings + Sans Body | `6px` | Soft (`5px`) |
| `nordic` | Nordic Glass | Modern | SF Pro / System Sans + Blur | `16px` | Pill (`999px`) |
| `arctic` | Arctic Midnight Glass | Modern | SF Pro / System Sans + Blur | `16px` | Pill (`999px`) |
| `charcoal` | Smoked Charcoal Glass | Modern | SF Pro / System Sans + Blur | `16px` | Pill (`999px`) |
| `amber` | Amber Studio CRT | Terminal | Monospace + Scanlines | `4px` | Beveled (`3px`) |
| `atelier` | Midnight Atelier | Modern | Rounded System Sans | `14px` | Rounded (`10px`) |

### `dark` — btop Terminal
Sharp dark slate monospace interface with cyan and emerald indicators and ASCII box chrome.

![btop Terminal Theme](screenshots/themes/dark.png)

### `light` — btop Daylight
High-contrast daylight monospace interface on cool white surfaces with sharp borders.

![btop Daylight Theme](screenshots/themes/light.png)

### `modern` — Modern Slate
Dark proportional sans-serif interface with rounded elevated cards, subtle indigo top glow, and clean headings.

![Modern Slate Theme](screenshots/themes/modern.png)

### `editorial` — Warm Paper & Ink
Warm ivory daylight interface with serif headings, humanist sans body text, and terracotta accents.

![Warm Paper & Ink Theme](screenshots/themes/editorial.png)

### `nordic` — Nordic Glass
Light Scandinavian frosted-glass interface with `backdrop-filter: blur`, pill controls, and soft ambient shadows.

![Nordic Glass Theme](screenshots/themes/nordic.png)

### `arctic` — Arctic Midnight Glass
Deep polar slate frosted-glass interface with translucent dark panels, glacial cyan pills, and subtle aurora glow.

![Arctic Midnight Glass Theme](screenshots/themes/arctic.png)

### `charcoal` — Smoked Charcoal Glass
Neutral graphite frosted-glass interface with subtle specular borders, crisp cobalt pills, and zero color cast.

![Smoked Charcoal Glass Theme](screenshots/themes/charcoal.png)

### `amber` — Amber Studio CRT
Dark espresso hardware terminal with subtle scanline texture, beveled panels, and warm amber phosphor highlights.

![Amber Studio CRT Theme](screenshots/themes/amber.png)

### `atelier` — Midnight Atelier
Low-glare plum-charcoal evening workspace with soft rounded cards and rose, iris, and foam accents.

![Midnight Atelier Theme](screenshots/themes/atelier.png)
