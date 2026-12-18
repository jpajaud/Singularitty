# Architecture — Singularitty

A map of the code base for humans and agents. **DESIGN_NOTES.md** explains *why*
(decisions, verified pyte/PySide6 behavior, problems hit and fixed); this file
explains *what lives where* and *what to edit for what change*.

## Big picture

Singularitty is a terminal emulator with two frontends sharing one session core:

```
                 ┌────────────────────────── core.py ──────────────────────────┐
user's terminal ◄┤ term.py (TUI)   Session: pty.fork + pyte.ByteStream +       ├► $SHELL
   (raw mode)    │              │   TolerantScreen (HistoryScreen subclass)    │   (on a PTY)
                 │ render_ansi.py│ attrs.py (shared Char attribute resolution) │
                 └──────────────┼──────────────────────────────────────────────┘
                                │
                 ┌──────────────┴──────────────── gui.py (PySide6 window) ─────┐
                 │ keys.py (QKeyEvent → PTY bytes)   palette.py (colors)       │
                 │ intro.py  (startup animation, painted into the screen)      │
                 │ collapse.py (`clear` collapse animation)                    │
                 │ blackhole.py (ray-traced accretion-disk engine, numpy)      │
                 └──────────────────────────────────────────────────────────────┘
```

Data flow (both frontends): shell bytes → `Session.read()` → `Session.feed()`
→ pyte parses into `Session.screen` → frontend renders the screen (TUI: full
ANSI repaint via `render_ansi.frame_to_ansi`; GUI: QPainter grid paint in
`gui.TerminalWidget.paintEvent`). Keystrokes flow the other way: frontend
input capture → `Session.write_input(bytes)` → PTY master → shell.

The GUI additionally paints the black-hole animations **directly into the pyte
screen buffer** (bypassing escape parsing) and drives them from a QTimer;
`core`'s `erase_hook` on the screen lets the GUI observe full-screen erases
(the `clear` collapse trigger).

Dependency direction (imports only point down):

- `core.py` — no project imports (leaf; only pyte + stdlib)
- `attrs.py` — no project imports
- `render_ansi.py` → `attrs`
- `palette.py` → `attrs`
- `keys.py` — no project imports (only PySide6)
- `term.py` → `core`, `render_ansi`
- `blackhole.py` — no project imports (vendored engine; only numpy + stdlib;
  also runnable standalone)
- `intro.py` → `blackhole`
- `collapse.py` → `blackhole`, `intro` (imports `MAX_CATCHUP_STEPS`,
  `hex_color`, `paint_frame`, `scene_args`)
- `gui.py` → `core`, `keys`, `attrs`, `palette`, `intro`, `collapse`

## File-by-file map

### core.py — session machinery (shared by both frontends)

Owns the PTY, the child shell, and the pyte screen model. No rendering, no
input capture — those belong to the frontends.

| Name | Kind | Purpose |
|---|---|---|
| `DEFAULT_COLS`, `DEFAULT_ROWS`, `CHILD_TERM`, `SCROLLBACK` | constants | Fallback geometry, `TERM` for the child, history depth |
| `winsize(rows, cols)` | function | Pack the `struct` bytes `TIOCSWINSZ` expects |
| `reflow(screen, old_cols, new_cols, new_lines)` | function | Text re-wrapping on a width change (what pyte's resize doesn't do): joins soft-wrapped rows (wrap points *inferred* — a row ending in content was full), re-wraps at the new width (wcwidth-aware, wide chars never split), strips each line's trailing padding and the sequence's trailing blanks (interior blanks are content), redistributes tail-first (buffer keeps the newest rows, overflow to `history.top`), and carries the cursor with its content (an end-of-line cursor anchors on its line's first new row — see DESIGN_NOTES §9.6 for the shell-redraw race that motivates it, and the one artifact it does not fix). GUI-only — the TUI never calls it |
| `_tolerant_method(base_func)` | function | Build a wrapper that absorbs pyte 0.8.2's dispatch quirks (positional CSI params, `private=` kwarg) by trimming args/kwargs to what the handler declares |
| `_build_tolerant_screen()` | function | Assemble the `TolerantScreen` class: every `pyte.Stream` event method made tolerant, plus the `erase_in_display` override that calls `screen.erase_hook` (GUI hook for the collapse) |
| `TolerantScreen` | class (built at import) | `pyte.HistoryScreen` subclass; survives malformed sequences instead of crashing |
| `Session` | class | One shell on a PTY + screen model. Methods: `spawn()` (pty.fork, exec shell, set initial size), `read()` (master fd → bytes), `write_input(bytes)` (keystrokes → PTY), `feed(bytes)` (parse into screen, never raises), `resize(rows, cols)` (screen + TIOCSWINSZ; kernel sends SIGWINCH to child), `close()` (close fd, reap child; idempotent), `_send_response(str)` (routes pyte terminal-query replies like `ESC[6n` back to the child's stdin), `_warn(msg)` (one-shot stderr warning) |

**Edit here for:** anything about the PTY, child process lifecycle, screen
model construction, scrollback, resize propagation, text reflow, or pyte
workarounds. The erase hook contract (`screen.erase_hook(screen, how)`,
`how` ∈ {2, 3}) is defined here; consumers are in `gui.py`. The reflow
wrap-detection heuristic (`_row_is_wrapped`) and its failure modes are
documented in DESIGN_NOTES.md §9.

### term.py — TUI frontend

Runs inside an existing terminal. Owns raw-mode stdin, the `select` loop, and
SIGWINCH handling via a self-pipe (signal handler only pokes the pipe; the
loop applies the resize — DESIGN_NOTES P5).

| Name | Kind | Purpose |
|---|---|---|
| `Terminal._query_size()` | static method | Host terminal size via `TIOCGWINSZ`, or defaults |
| `Terminal._host_size()` | static method | `(rows, cols)` of the host terminal via `TIOCGWINSZ`, or None (shared by `_query_size` and `_apply_resize`) |
| `Terminal.run()` | method | Spawn session, put stdin raw, install SIGWINCH, run loop, restore terminal + cleanup in `finally` |
| `Terminal._loop()` | method | `select` over master fd / stdin / wakeup pipe; feed output, forward input, apply resizes |
| `Terminal._on_winch()` | method | Signal handler: poke the wakeup pipe |
| `Terminal._apply_resize()` | method | Read new host size, `session.resize`, force full redraw |
| `Terminal.render()` | method | `frame_to_ansi` full repaint, skipped when frame text is unchanged |
| `Terminal._write(text)` | method | Partial-write-safe write to host stdout |
| `Terminal._cleanup()` | method | Restore SIGWINCH, close pipe fds, close session, reset host terminal |
| `main()` | function | argv → `Terminal(shell).run()` |

**Edit here for:** TUI input handling, the select loop, host-terminal
integration (title, raw mode, cleanup). Rendering changes go in
`render_ansi.py`.

### render_ansi.py — TUI renderer (screen → ANSI)

Full repaint per call: reset, cursor home, one SGR-styled run per group of
adjacent equal-attribute cells, erase-to-EOL per line, absolute cursor
placement. Conventions (bold→bright fg, reverse resolved by swap not SGR 7,
explicit 39/49 on every run) are pinned by `smoke_test.py` and
`test_units.py::FrameTests`.

| Name | Kind | Purpose |
|---|---|---|
| `RESET` | constant | `ESC[0m` |
| `_sgr(spec, base, truecolor, bold)` | function | SGR param string for any color spec: named → `base+index` (bright variants at `base+52+index`, i.e. 90-97/100-107; bold brightens basic fg only); hex → truecolor `38;2;…`/`48;2;…`; default → None |
| `_run_sgr(attrs)` | function | Full SGR opener for a resolved attribute tuple; plain-default run → `RESET` |
| `frame_to_ansi(screen)` | function | The whole screen as one ANSI repaint string |

**Edit here for:** any change to how the TUI paints colors/attributes, or to
the frame format (note: `smoke_test.py::test_color_render` pins the exact
`\x1b[31;49m` emission — update the test deliberately).

### attrs.py — shared pyte Char attribute resolution

The single place that interprets pyte's per-cell color strings
(`"default"`, 16 ANSI names, or lowercase `rrggbb` hex — pyte stores 256-color
and truecolor as hex). Used by both renderers so they agree on semantics.

| Name | Kind | Purpose |
|---|---|---|
| `COLOR_NAMES` | dict | pyte color name → 0-15 palette index |
| `parse_hex(spec)` | function | `"rrggbb"` → `(r, g, b)` or None |
| `color_index(spec)` | function | named color → 0-15 or None |
| `resolve(char)` | function | pyte `Char` → `(fg, bg, bold, italics, underscore, strikethrough, blink)` with reverse-video already applied; doubles as the run-grouping key |

**Edit here for:** attribute semantics shared by both frontends (e.g. adding
support for a new Char flag). Frontend-specific mapping (which RGB a name
means) lives in `palette.py` / `render_ansi.py`.

### gui.py — GUI frontend (PySide6)

The window, QPainter painting, key-event forwarding, animation driving, and
the `clear`-collapse orchestration glue.

| Name | Kind | Purpose |
|---|---|---|
| `APP_NAME`, `ARM_TIMEOUT`, `REPOSITION_WINDOW`, `ALT_SCREEN_MODE`, `DECAWM_MODE`, `RESIZE_SETTLE_MS`, `FONT_CANDIDATES`, `FONT_SIZE`, `WHEEL_LINES_PER_NOTCH` | constants | Collapse arming windows; `1049 << 5` is pyte's shifted private-mode bit for the alternate screen (erases there never arm a collapse, and reflow never touches it); `7 << 5` is DECAWM (autowrap) — no autowrap, no reflow; resize debounce (the grid is rebuilt once per drag gesture); font fallback list; scrollback rows per wheel notch |
| `pick_font()` | function | First available monospace family |
| `is_blank_row(screen, row)` / `trim_blank_history(screen)` | functions | Blank-row predicate (plain default spaces only — a colored space still paints) and the scrollback trim it drives: drops the oldest leading blank rows (the post-purge "letterbox" artifact) before wheel-up paging can reveal them |
| `TerminalWidget` | class (QWidget) | The terminal window. Signals: `child_exited`. Methods: `_font_for(bold, italics)` (cached QFont variants), `_retune_paging()` (set pyte's page `ratio` so one `prev_page`/`next_page` call moves `WHEEL_LINES_PER_NOTCH` rows at any window size), `_on_readable()` (socket-notifier: read → feed → repaint; EOF → `child_exited`), `keyPressEvent()` (encode key; feed `LineTracker`; on arm, snapshot screen via `capture_screen_text`; write to PTY), `wheelEvent()` (accumulate fractional wheel deltas into rows; wheel-up trims leading blank rows via `trim_blank_history`, then pages with `prev_page`/`next_page`; repaint), `start_intro()` (build `intro.Animation`, start timer), `_anim_tick()` (QTimer callback: tick current animation, stop when done or window hidden; **freeze while the history view is active** so scrolling back can't kill or repaint over it), `_on_screen_erase(screen, how)` (**the erase hook**: consumes a pending `clear` arm within `ARM_TIMEOUT`, skips the alternate screen, starts `CollapseAnimation`; re-parks cursor + `repaint_current()` for later erases in the same transaction within `REPOSITION_WINDOW`), `resizeEvent()` (snap back to the live bottom, freeze the animation timer, restart the debounce timer, letterboxed repaint), `_commit_resize()` (the debounced settle: purge a running animation's history rows → `core.reflow` on a width change (skipped on the alternate screen / without DECAWM) → `session.resize` → `_retune_paging` → `anim.rescale()` so the black hole survives resizes), `_sync_title()` (500 ms timer: window title from `screen.title`), `closeEvent()` (stop timers/notifier), `paintEvent()` / `_paint_row()` / `_paint_run()` / `_paint_cursor()` (QPainter: bg fill, styled runs, per-cell glyphs, underline/strikethrough, block cursor) |
| `main(argv)` | function | Hand-rolled arg parsing (`--colorscheme FILE`, `--no-intro`, positional shell), palette load, `Session` + widget wiring, optional intro, `app.exec()` |

**Edit here for:** the window itself — painting, fonts, key-event plumbing,
title, resize, CLI flags, and the glue between keystrokes/erases and the
animations. The collapse *animation* lives in `collapse.py`; the intro
animation in `intro.py`; key *encoding* in `keys.py`.

### palette.py — GUI colors

| Name | Kind | Purpose |
|---|---|---|
| `DEFAULT_COLORS` … `DEFAULT_BACKGROUND_INTENSE` | constants | The bundled "Accretion" ember 16-color palette + default fg/bg (derived from blackhole.py's blackbody ramp) |
| `load_default_palette()` | function | Fresh `Palette` with the bundled defaults |
| `Palette` | class | `colors[16]`, `background`, `foreground`, `*_intense`; `resolve_rgb(spec, bold, is_background)` → `(r, g, b)` for a pyte color spec, applying the Konsole bold→intense convention to foregrounds only |
| `_parse_rgb(value)` | function | `"r,g,b"` → validated tuple or ValueError |
| `load_colorscheme(path)` | function | Parse a Konsole `.colorscheme` file (modern `[Color0Intense]` sections and legacy flat `[General]` keys; missing entries fall back to defaults) |

**Edit here for:** default colors, colorscheme file support, or the
bold/intense convention in the GUI.

### keys.py — Qt key event → PTY bytes (pure, testable)

| Name | Kind | Purpose |
|---|---|---|
| `_ARROW_FINALS`, `_HOME_END`, `_TILDE_KEYS`, `_SS3_FKEYS`, `_CSI_FKEYS` | dicts | Qt.Key_* → xterm escape tables |
| `modifier_flags(event)` | function | `(ctrl, alt, shift, meta)` booleans from a `QKeyEvent` — shared by `encode_key` and the GUI's line-tracker feeding so both see the same modifiers |
| `encode_key(event)` | function | Extract (key, text, flags) from a `QKeyEvent`, delegate to `_encode`; returns bytes or None |
| `_modifier_param(...)` | function | xterm modifier number (1 = none) |
| `_encode(key, text, ctrl, alt, shift, meta)` | function | The actual translation: modifier-channel keys first (Alt folded into the param), then Alt-as-ESC-prefix fallback (letters derived from key codes because Qt suppresses `text()` under Alt), then Enter/Backspace/Tab/Escape, Ctrl combos, then plain UTF-8 text |

**Edit here for:** keyboard support (new keys, kitty protocol, modifyOtherKeys,
copy/paste shortcuts — see the module docstring's "Not covered" list).

### blackhole.py — the animation engine (vendored, standalone-runnable)

Vendored from `../blackhole/blackhole_v2.py` with one Singularitty deviation:
`Scene` accepts a precomputed `lens`, and `get_lens()` caches lens maps by
camera geometry. Treat it as a library/engine: it knows nothing about
terminals, pyte, or Qt. Run standalone: `python blackhole.py --help`.

| Name | Kind | Purpose |
|---|---|---|
| Geometry/color constants (`R_HORIZON`, `B_CRIT`, `R_IN`, `R_OUT`, `CAM_DIST`, `RAMP`, `BB_STOPS`, …) | constants | Physics + rendering tunables; `DEFAULT_TEXT` is the built-in demo text |
| `bb_color(T)`, `smoothstep(x)`, `disk_temperature(r)`, `disk_omega(r)`, `_build_bb_lut()`, `_temp_norm()` | functions | Blackbody LUT, easing, Novikov-Thorne-flavored temperature profile, orbital angular velocity |
| `Camera` | class | Ray directions for an nx×ny cell grid at a given elevation/FOV/distance; `uv_grid()`, `pixel_dirs()`, `to_cell(u, v)` |
| `LensMap` | class | One-time exact-Schwarzschild RK4 ray trace per cell: capture/escape status, exit directions (star field), up to 3 disk-plane crossings with Doppler+redshift factor `g` each, photon-ring glow. `_trace()`, `_make_stars()` |
| `get_lens(cam, elevation_deg)` | function | **Singularitty addition**: cache of `LensMap`s keyed by geometry (max 8, cleared wholesale) |
| `layout_text(text, nx, ny)` | function | Wrap/pad free-form text into a grid (repeats to fill) |
| `Infall` | class | Text-particle system: Paczynski-Wiita gravity + gas drag; particles release with circularizing angular momentum, flatten into the disk, die inside the horizon. `release()`, `advance(mass)`, `count`, `presence()` (smoothed polar density grid that drives disk glow), tunables as class attrs |
| `Scene` | class | Composites one frame: `step()` → `(chars ny×nx uint8, cols ny×nx×3 uint8)`. Uses `shade_disk()` (stored crossings × presence grid), bloom, tone map, stars, then `draw_particles()` (point-mass lens, primary + secondary images). Also `reset()`, `mass(t)`, `project()`, `finished` property |
| `to_256(c)`, `build_frame(chars, cols, mode)` | functions | Standalone CLI output: xterm-256 quantization; ANSI frame builder (truecolor / 256 / mono) |
| `clamp_size`, `read_text`, `term_grid`, `main` | functions | Standalone CLI plumbing |

**Edit here for:** the physics/look of the black hole itself. Do **not** wire
terminal or GUI concerns into this module. Note `Scene` consumes an
argparse-style namespace (`args.elevation/speed/fps/intro/grow/linger/seed/
no_stars`) — GUI code builds it via `intro.scene_args()`.

### intro.py — startup animation (GUI)

Persistent black hole painted into the top rows of the pyte screen. Keeps
animating while any of it is in view (tracked via the scrollback offset,
`len(screen.history.top)` minus the baseline recorded at `start()`),
stops for good when scrolled out, overwritten, or resized — purging its
rows from the scrollback on the way out so scrolling back up never
reveals frozen animation frames. Also hosts the shared paint helpers
`collapse.py` builds on.

| Name | Kind | Purpose |
|---|---|---|
| `DEFAULT_FPS`, `ANIM_HEIGHT_FRACTION`, `MIN_ANIM_ROWS`, `MAX_ANIM_ROWS`, `MAX_CATCHUP_STEPS` | constants | Sizing + bounded catch-up (≤8 steps/tick so slow windows converge) |
| `scene_args(...)` | function | SimpleNamespace mimicking blackhole's argparse defaults; callers override timeline knobs |
| `hex_color(r, g, b)` | function | Cached `(r,g,b)` → `"rrggbb"` for pyte Char foregrounds |
| `paint_frame(screen, chars, cols, offset, max_rows)` | function | Write sim frame rows into the top of the screen buffer (direct `Char` writes, no escape parsing); `offset` = rows scrolled off; `max_rows` spares bottom rows |
| `ScreenAnimation` | class (base) | Shared lifecycle for screen-painted animations: owns buffer rows `0 .. _rows-1` (fixed at `start()`). `start()` → `_build_scene()`, record the scrollback baseline (`_history_base`), paint frame 0, park cursor on the bottom row. `tick()` → bool; stops for good when scrolled out (`_scroll_offset() >= _rows`) or region overwritten (geometry change is a safety net — the GUI rescales instead), purging the animation's rows from `history.top` on every stop path (`_purge_history()`). `rescale()` rebuilds the scene for a resized screen and transplants the engine state (`frame`, `pgrid`, `t_end`, the particle system — all resolution-independent), re-parks the cursor, and re-baselines; `purge_history()` is the public pre-reflow purge. `_render_and_paint(offset)` does the wall-clock bounded catch-up (≤ `MAX_CATCHUP_STEPS`); `_region_intact(offset)` compares owned rows against the last painted frame. Subclass hooks: `_build_scene()` (required), `_scroll_offset()` (default: rows scrolled off since the baseline) |
| `Animation(ScreenAnimation)` | class | The intro: `_build_scene()` builds the ambient-disk scene at `_compute_height()` rows (fraction of screen, bounded by `MIN_ANIM_ROWS`/`MAX_ANIM_ROWS`/last row); `text=None` is the startup look |

**Edit here for:** the startup animation's behavior/sizing, or the shared
paint helpers (used by both animations).

### collapse.py — the `clear` collapse (GUI)

When Enter completes the command `clear`, the whole screen is captured and fed
to the engine: text holds briefly, breaks loose, and settles into a persistent
accretion disk. The animation owns every row except the bottom (the fresh
prompt line).

| Name | Kind | Purpose |
|---|---|---|
| `DEFAULT_FPS`, `COLLAPSE_INTRO/GROW/SPEED`, `CLEAR_COMMAND` | constants | Shorter, brisker timeline than the engine defaults; the trigger word |
| `capture_screen_text(screen)` | function | Plain-text snapshot of every screen row (taken on Enter, before the shell's erase) |
| `LineTracker` | class | Heuristic model of the line being typed; `feed(key, text, ctrl, alt, meta)` → True exactly when Enter completed `clear`. Anything unmodelled (history, completion, cursor motion) sets the line to "unknown" — deliberately conservative |
| `_PersistInfall(blackhole.Infall)` | class | Freezes the presence grid once every particle is swallowed, so the disk keeps glowing until it scrolls away |
| `CollapseAnimation(intro.ScreenAnimation)` | class | The collapse on the shared base lifecycle. `_build_scene()` refuses tiny screens, sets `_rows = lines - 1` (bottom row reserved for the fresh prompt), builds the scene and attaches a `_PersistInfall` with the snapshot lines mapped 1:1 onto rows (`_layout()`). `_scroll_offset()` re-baselines when the offset goes negative (the clear transaction can reset scrollback underneath the animation after `start()` recorded the baseline). `repaint_current()` re-paints the last frame after a *second* erase in the same clear transaction (ESC[2J then ESC[3J]) |

**Edit here for:** the collapse trigger semantics (`LineTracker`), the
collapse timeline, or how the captured text maps onto the animation.

### Test files

| File | What it covers | Run with |
|---|---|---|
| `test_units.py` | Pure logic, no PTY/display: attrs, `frame_to_ansi` SGR format, key encoding, palette + colorscheme parsing, `paint_frame`, intro Animation lifecycle + scrollback purge + `rescale`, `core.reflow` (join/rerap/history/cursor/wide chars), scrollback paging (`prev_page`/`next_page`/snap-back) + blank-row trim, erase hook, LineTracker, CollapseAnimation lifecycle + `_PersistInfall` + rescale | `.venv/bin/python test_units.py` |
| `smoke_test.py` | End-to-end TUI: runs `term.py` inside a test-owned PTY (`Emulator` class), drives a real shell — echo, UTF-8 in/out, SGR output, Ctrl+C, resize, `less`, `vim`, clean exit | `.venv/bin/python smoke_test.py` |
| `gui_smoke_test.py` | GUI offscreen (`QT_QPA_PLATFORM=offscreen`): real Session + TerminalWidget through the Qt event loop — typed command, wheel scrollback paging + snap-back + blank-row trim, full `clear` collapse (arm → animate → prompt at bottom), animation freeze while scrolled back + row purge after scroll-out, resize (propagation + reflow re-joining wrapped lines + running-animation rescale), `child_exited` | `.venv/bin/python gui_smoke_test.py` |

### Other files

| File | Purpose |
|---|---|
| `DESIGN_NOTES.md` | The "why": architecture rationale, every problem hit + root cause + fix (P1–P9+), verified pyte/PySide6/Konsole behavior reference, known limitations |
| `requirements.txt` | `pyte`, `wcwidth`, `PySide6`, `numpy` |
| `.gitignore` | `.venv/`, `__pycache__/` |

## "I want to change X — where do I edit?"

| Change | Files |
|---|---|
| New key binding / keyboard protocol | `keys.py` (+ tests in `test_units.py::KeyEncodingTests`) |
| Colors, palette file format | `palette.py` (GUI), `render_ansi.py` (TUI); shared spec parsing in `attrs.py` |
| Attribute semantics (new Char flag, reverse-video rules) | `attrs.py`, then both renderers |
| PTY / resize / scrollback / pyte workaround | `core.py` |
| Resize behavior: reflow, debounce, animation rescale | `core.py` (`reflow`), `gui.py` (`resizeEvent`/`_commit_resize`), `intro.py` (`ScreenAnimation.rescale`) |
| Scrollback wheel paging (rows per notch, freeze rules) | `gui.py` (`WHEEL_LINES_PER_NOTCH`, `wheelEvent`, `_retune_paging`); pyte paging itself in `HistoryScreen` |
| Window painting, fonts, title, CLI flags | `gui.py` |
| Startup animation sizing/lifecycle | `intro.py` (shared animation lifecycle: `ScreenAnimation` base, also in `intro.py`) |
| `clear`-collapse trigger or timeline | `collapse.py` (trigger: `LineTracker` + `gui.py` arming constants `ARM_TIMEOUT`/`REPOSITION_WINDOW`) |
| Black hole physics/look | `blackhole.py` (engine only; keep it frontend-agnostic) |
| TUI loop / host terminal integration | `term.py` |
| Frame output format (TUI) | `render_ansi.py` — and update the pinned assertions in `smoke_test.py` / `test_units.py` |

## Conventions worth knowing

- **Frontends own I/O, core owns state.** `Session` never reads stdin or
  paints; frontends never touch the PTY directly (always via `Session`).
- **Animations write `Char`s into the screen buffer**, never escape sequences;
  they stop for good (`active = False`) on overwrite/scroll-out (and on a
  geometry change only if `rescale()` was not called — the GUI's debounced
  resize rescales them instead), never resurrect, and purge their own rows
  from the scrollback on the way out (so scrolling back never reveals
  frozen frames). A resize therefore does not kill them: the engine's
  state (particles in physical coordinates, presence grid in polar bins,
  time as a frame counter) is transplanted into a scene rebuilt for the
  new geometry, and the simulation resumes where it paused. Both
  animations subclass `intro.ScreenAnimation`, which owns the
  `start()`/`tick()`/`rescale()` lifecycle, the bounded catch-up stepping,
  the region-intactness check, and the purge; subclasses only build their
  scene and (for the collapse) re-baseline the scroll offset. The GUI
  freezes ticking while the user is scrolled back through history
  (`_anim_tick`) and during a resize drag (`resizeEvent`).
- **`blackhole.py` is an engine**: numpy in, numpy out. It has no idea
  Singularitty exists except for the `get_lens` cache and the `Scene(lens=…)`
  parameter.
- **Tests pin wire formats on purpose** (e.g. `\x1b[31;49m` in
  `test_color_render`); change the format only by changing the test
  deliberately.
- Everything runs from `.venv/bin/python`; the GUI supports
  `QT_QPA_PLATFORM=offscreen` for headless testing.