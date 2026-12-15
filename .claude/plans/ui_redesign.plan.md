# Plan: Web Downloader C3 UI Redesign

Redesign the user interface of `web_downloader.py` to move from a generic functional look to a "premium software" aesthetic using modern design principles (Glassmorphism, Bento-grid, High-end typography).

## 1. Visual Direction (Glassmorphism & Precision)

- **Kind:** Software / Tool
- **Palette:** Deep Blue (#2563EB) Primary, High-contrast Orange (#EA580C) Accent.
- **Surface:** Backdrop blur (12px), subtle borders (1px), and layered z-depth.
- **Typography:** `Inter` variable font with tighter letter-spacing for headings and generous line-height for body.
- **Icons:** `Lucide` icons (vector-based) for all actions.

## 2. Layout Structure (Navbar-separated features, 3-column views)

### 2.1 Top navbar — switching between the two features

- Sticky glass navbar across the top:
    - **Left:** brand / title ("Universal Web Video Downloader — C3").
    - **Centre:** segmented nav with two feature tabs — **Download** | **Convert to MP4**.
    - **Right:** theme toggle (and, later, a Console toggle).
- Only **one feature view is visible at a time**. Clicking a navbar tab
  switches the whole main area to that feature — "Convert an existing video
  to MP4" is no longer stacked underneath the download form in the same card.
- Tabs are real, accessible controls: `role="tablist"` / `aria-selected`,
  arrow-key navigation, visible focus ring. Switching tabs does **not**
  cancel a running job — its SSE stream and log keep going (see Console below).
- On mobile the navbar stacks: brand row on top, full-width segmented
  Download / Convert control underneath.

### 2.2 Three-column layout inside each feature view (wide desktop ≥1280px)

Both views share the same 3-column skeleton, only column 1 changes:

| Column | Download view | Convert view |
|---|---|---|
| **1 — Main form (wide, ~2fr)** | URL textarea, platform chips, options (best / audio / playlist / MP4), format code, output folder, Start / Queue actions | Upload dropzone, selected-files list, output folder, "Convert Uploaded Files to MP4" action |
| **2 — Activity (~1fr)** | Active Jobs (live progress bars, real-time status) | Conversion jobs + converted-file results |
| **3 — Queue & history (~1fr)** | Pending Jobs + Download History | Pending Jobs + Download History (shared, as today) |

- **Responsive:** ≥1280px = 3 columns; 768–1279px = 2 columns (main form
  full-width on top, Activity + Queue/History side by side below);
  <768px = single column, navbar tabs remain reachable.
- **Live Log / Console:** one shared, collapsible console drawer (bottom of
  the viewport, toggle in the navbar) used by both features, replacing the
  inline log box — so switching features never hides a running job's log.

### 2.3 Hero treatment

- No separate full-height hero screen: this is a tool the user lands on to
  act immediately. The navbar + Download view (column 1) is the first
  screen; the floating glass card and platform-detection badges carry over
  into column 1.

## 3. Component Refinements

- **Buttons:** 
    - `Primary`: Solid blue with subtle glow on hover.
    - `Secondary`: Outlined glass with backdrop blur.
    - `Action`: Verb + Object labels (e.g., "Start Download", "Queue Job").
- **Inputs:** 
    - Textarea with "focus-ring" glow.
    - Clean toggle switches for options instead of standard checkboxes.
- **Cards:** 
    - Subtly rounded (radius-md) with 2px lift on hover.
    - "Active" cards get a soft pulsing ring.

## 4. Implementation Steps (TDD-ready)

1. **Phase 1: Foundation**
    - Update CSS Variables with the new color strategy.
    - Integrate Lucide icons and Inter font via CDN.
    - Implement the Glassmorphism base utility classes.

2. **Phase 2: Navbar + feature views**
    - Build the sticky glass navbar with the Download / Convert to MP4
      segmented tabs; split `INDEX_HTML` into two separate views
      (`#view-download`, `#view-convert`) shown one at a time.
    - Move the existing "Convert an existing video to MP4" markup out of the
      download card into its own view (same element IDs / JS wiring).
    - Premium URL input card in Download column 1; premium dropzone in
      Convert column 1; platform-chip micro-animations.

3. **Phase 3: Three-column dashboard & Console**
    - 3-column grid (main form / activity / queue+history) per view, with
      the 2-column and 1-column responsive fallbacks above.
    - Redesign the Job Cards for better data density.
    - Replace the inline log with the shared collapsible Console drawer;
      keep SSE open across tab switches.
    - Verify the existing JS still works after the move (start/queue,
      upload conversion, history pagination) — no backend changes.

4. **Phase 4: Polish & Interaction**
    - Add smooth entrance animations (`data-enter`).
    - Implement hover/press states for all interactive elements.
    - Final Accessibility & Performance audit.

## 5. Verification

- [ ] Responsive check (375px to 1440px): 3-col ≥1280px, 2-col tablet, 1-col mobile.
- [ ] Navbar tabs switch Download ↔ Convert; running job/log survives the switch.
- [ ] Light/Dark mode contrast verification.
- [ ] Keyboard navigation (Tab order, tab arrow-keys, focus rings).
- [ ] Reduced motion support.
- [ ] Existing flows still pass: start/queue download, upload→MP4 conversion, history.

```mermaid
graph TD
    A[Current UI: Download + Convert stacked in one card] --> B{Redesign}
    B --> C[Glassmorphism Theme]
    B --> D[Sticky Navbar: Download / Convert tabs]
    B --> E[3-Column Views + Console Drawer]
    D --> F[Download View<br/>Form · Active Jobs · Queue/History]
    D --> G[Convert View<br/>Upload · Conversion Results · Queue/History]
    C --> F
    C --> G
    E --> F
    E --> G
```
