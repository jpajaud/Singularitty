# Design Notes — Singularitty Terminal Emulator

Reference document for anyone (human or agent) extending this project into a
more advanced terminal emulator. It covers the architecture, the design
choices behind it, and — most importantly — every issue hit during
development, its root cause, and the fix. Facts about `pyte` were verified
against **pyte 0.8.2** (with `wcwidth` 0.9.6) on **Python 3.13 / Linux**;
facts about **PySide6 6.12.1** and the **Konsole 25.04** color scheme were
verified the same way (see §6). Re-verify if dependency versions change.

The project is named **Singularitty** (its earlier internal name was
`term`; the checkout directory may still carry that name until renamed).
It has grown a second phase (color + GUI): `core.Session` is now
shared by two frontends — the TUI (`term.py`, runs inside an existing
terminal) and the GUI (`gui.py`, opens its own window via PySide6) —
and a persistent black hole animation in the GUI (section 7) that
typing `clear` collapses the whole screen into (section 8).

## File map

| File | Purpose |
|---|---|
| `core.py` | Shared session machinery: PTY + child shell + pyte screen model (`Session`), `TolerantScreen` (pyte bug workarounds + the display-erase hook, sections 7–8) |
| `term.py` | TUI frontend: raw-mode stdin, select loop, SIGWINCH self-pipe. Run: `.venv/bin/python term.py [shell]` |
| `render_ansi.py` | TUI renderer: pyte screen → ANSI/SGR full-repaint frames |
| `attrs.py` | Shared `Char` attribute resolution (color name/hex parsing, reverse-video swap) |
| `gui.py` | GUI frontend (PySide6): window, QPainter grid painting, key events, animation driving (intro + `clear` collapse). Run: `.venv/bin/python gui.py [shell] [--colorscheme FILE] [--no-intro]` |
| `palette.py` | GUI colors: bundled "Accretion" ember default + `.colorscheme` parser |
| `blackhole.py` | ASCII black hole ray-tracer — the revised v2 engine (exact Schwarzschild geodesics traced once into a cached lens map, blackbody disk, stars, photon ring, text-particle infall; vendored from `../blackhole/blackhole_v2.py`; still runnable standalone) |
| `intro.py` | Persistent black hole animation painted into the top of the screen; scroll-aware, stops when out of view or overwritten; also the shared paint helpers for the collapse (see section 7) |
| `collapse.py` | The `clear` collapse: captures the whole screen and feeds it to the black hole; keystroke trigger, persistent disk (see section 8) |
| `keys.py` | Pure `QKeyEvent` → PTY byte encoder (xterm conventions) |
| `smoke_test.py` | TUI end-to-end harness (runs term.py in a PTY). `.venv/bin/python smoke_test.py` |
| `gui_smoke_test.py` | GUI offscreen integration test (`QT_QPA_PLATFORM=offscreen`), including the `clear` collapse |
| `test_units.py` | Unit tests: attribute resolution, SGR renderer, key encoding, palette, intro, erase hook, line tracker, collapse |
| `requirements.txt` | `pyte`, `wcwidth`, `PySide6`, `numpy` |

---

## 1. Architecture

This section describes the TUI path (unchanged since phase 1, except that
the session machinery moved to `core.py` and rendering became
color-aware — see §6). The GUI path replaces the host-terminal I/O and
renderer with Qt (window, `QSocketNotifier`, QPainter) but reuses the
same `core.Session`.

```
user's terminal ◄─ raw I/O ─► term.py ◄─ master fd ─► [kernel PTY] ◄─ slave ─► $SHELL
                                │
                                ├─ core.Session: pyte.ByteStream + TolerantScreen
                                ├─ select loop (master, stdin, wakeup pipe)
                                └─ render_ansi.frame_to_ansi(): full color repaint
```

Single process, single thread, no libraries beyond `pyte` (TUI path). Data flow:

1. `pty.fork()` spawns `$SHELL` on a new PTY; the child becomes a session
   leader with the PTY slave as controlling terminal (job control works).
2. The host terminal is put into raw mode (`tty.setraw`), restored in
   `finally` — **never** let an exception leave the host in raw mode.
3. One `select.select()` loop multiplexes three fds:
   - **master fd readable** → `os.read` → `stream.feed(bytes)` → render.
   - **stdin readable** → `os.read` → `os.write(master_fd)` (byte-transparent
     passthrough; the shell's own line discipline does echo/canonical/signal
     processing for its side).
   - **wakeup pipe readable** → a `SIGWINCH` arrived; apply the resize from
     the main loop (see Problem P5).
4. Rendering is a full repaint: cursor-home, repaint each line of
   `screen.display`, erase-rest-of-line per line, place the host cursor at
   the emulated cursor position. Skipped entirely when
   `(display, cursor.y, cursor.x)` is unchanged from the last frame.

### Key design decisions

- **`pyte` for the emulation core.** Pure Python, maintained (Selectel),
  implements VT100/VT220/VT520 parsing and the screen model. The hard part
  of a terminal emulator (decades of escape-sequence edge cases) is solved;
  its remaining bugs are localized enough to work around *from the outside*
  (see P1/P2) rather than by patching the library.
- **No patching of `pyte` in site-packages.** Fixes live in `term.py`
  (`TolerantScreen` + the `stream.feed` safety net) so they survive package
  reinstalls and upgrades. If a future pyte fixes its dispatch bugs, the
  adapters are harmless pass-throughs.
- **Single-threaded select loop.** Everything worth polling is an fd; threads
  would add synchronization problems (signal safety, rendering races) with no
  benefit at this scale.
- **`HistoryScreen` over `Screen`.** Scrollback (1000 lines) is kept for
  free; pagination (`next_page`/`prev_page` exist on the class) is a future
  feature — nothing is wired to keys yet.
- **`TERM=xterm-256color` in the child env.** `pyte` does not set or handle
  `TERM`/locale for the child; without a valid `TERM`, vim/less fail or
  misbehave on terminfo lookups. `xterm-256color` terminfo exists on essentially
  every Linux system and pyte understands its SGR extensions.
- **`argv[0] = basename(shell)`** when exec'ing. Bash's default prompt uses
  `$0` (`\s-\v\$`); exec'ing with the full path would render prompts like
  `/bin/bash-5.3$`.
- **Two-layer robustness against pyte bugs** (P1 + P2): adapt handler
  signatures, *and* catch anything that still escapes around `stream.feed`.
  A single weird sequence from an app must never kill the user's session.

---

## 2. Issues encountered and solutions

Each entry: **Symptom → Root cause → Fix → Gotchas.**

### P1. pyte crashes on private CSI sequences — vim died the emulator

**Symptom.** Running vim through the emulator raised
`TypeError: Screen.select_graphic_rendition() got an unexpected keyword
argument 'private'` and term.py exited. less was fine; vim was not.

**Root cause.** Captured vim's raw PTY output (2082 bytes) and fed it through
pyte chunk-by-chunk to isolate: vim sends `ESC [ ? 4 m` (a *private* SGR).
pyte's CSI dispatcher passes `private=True` as a keyword argument to the
handler for **every** `ESC [ ? ...` sequence, but most `Screen` handlers have
strict signatures that don't declare it. A systematic audit (all CSI finals ×
variants `?1;2X`, `1;2X`, `?2026X`) showed **56 crashing
sequence/handler combinations** in pyte 0.8.2 — the bug class is much wider
than the one vim happened to hit. Examples:

```python
pyte.ByteStream(pyte.HistoryScreen(80, 24)).feed(b"\x1b[?4m")
# TypeError: select_graphic_rendition() got an unexpected keyword argument 'private'
# (also: multi-param non-private forms like ESC [ 1;2 A crash on positional overflow)
```

**Fix.** `TolerantScreen` in `term.py`: a `pyte.HistoryScreen` subclass whose
every stream-event method is replaced (generated at import time by iterating
`pyte.Stream.events`) with an adapter that:

1. drops keyword arguments the underlying handler doesn't declare
   (kills `private=True` for handlers without a `private` parameter), and
2. truncates positional arguments to the number of positional slots *not
   already filled by a keyword argument*.

Result of the same audit afterwards: **2 remaining crashes** (P2 — a pyte
internal bug the signature adapter cannot fix).

**Gotchas** (each cost a debugging cycle):

- **Overriding `_make_wrapper` in a subclass does nothing.**
  `HistoryScreen.__getattribute__` calls `HistoryScreen._make_wrapper(self,
  attr, value)` — a hardcoded class reference. Class-level method overrides
  are the least invasive hook: instance attribute access still goes through
  `HistoryScreen.__getattribute__`, so the `before_event`/`after_event`
  history bookkeeping wrappers still apply.
- **`self` is already bound at call time.** The dispatcher calls the *bound*
  method, so when counting positional slots from `inspect.signature` of the
  unbound base function, skip the first parameter if it's named `self`.
  (First version of the adapter counted `self` and never truncated.)
- **Positional/keyword slot collisions.** `erase_in_line` is declared
  `(how=0, private=False)`. A call `erase_in_line(1, 2, private=True)` binds
  `2` to the `private` slot *and* passes `private=True` as a keyword →
  "got multiple values for argument 'private'". The adapter must exclude
  slots already filled by kwargs when deciding how many positional args fit.
- **Handlers that *do* declare `private`** (e.g. `erase_in_line`,
  `erase_in_display`) must keep receiving it — only drop kwargs the handler
  doesn't declare.

### P2. pyte internal bug: `ESC [ ? 2026 J/K` → `UnboundLocalError`

**Symptom.** Two audit sequences still crash after `TolerantScreen`:
`ESC [ ? 2026 J` and `ESC [ ? 2026 K` (private erase variants) raise
`UnboundLocalError: cannot access local variable 'interval'` inside
pyte's `erase_in_display`/`erase_in_line` bodies.

**Root cause.** A genuine pyte 0.8.2 bug in handler *bodies* (not
signatures) — no argument adapter can fix it.

**Fix.** Second robustness layer in `Terminal._loop`:

```python
try:
    self.stream.feed(data)
except Exception as exc:
    self._warn(f"ignored unparseable terminal data: {exc!r}")
```

This is safe **because pyte re-initializes its parser after any exception**:
`Stream._send_to_parser` catches, calls `_initialize_parser()` (resetting the
FSM coroutine — see pyte PR #101), then re-raises. Verified: feeding
`b"before " + b"\x1b[?2026J" + b"after"` renders `before after` correctly.
The warning is written to stderr **once** (`_warned` flag) so a flood of odd
data can't spam the screen. Note the screen model may retain partial effects
of the aborted sequence — acceptable for an emulator that prioritizes
survival over fidelity.

**Takeaway for future work.** Both layers are needed: the adapter fixes the
common class (signature mismatches) cheaply and keeps semantics correct; the
try/except is the catch-all for pyte-internal breakage. Don't remove either.

### P3. Typeahead typed during shell startup is silently lost

**Symptom.** First smoke test failed: the command sent immediately after
spawning was echoed but never executed; the prompt appeared afterwards with
no output.

**Root cause.** Bytes written to the PTY while bash is still starting sit in
the line discipline's input buffer; when readline initializes it discards
pending typeahead. This is **standard terminal behavior** (real emulators
like xterm show the same effect) — `term.py` was *correct*; the test was
racing.

**Fix.** Test-side: `Emulator.wait_idle()` waits until the shell has produced
output and then gone quiet for 0.6 s before tests type anything.

**Gotchas.**

- An earlier version waited for a prompt pattern `"$ "` — this shell's prompt
  ends with `$` and **no trailing space** (`jon@host:path$`, cursor at the
  next column), so the pattern never matched. Prompt-format matching is
  brittle across shells/user configs; the idle heuristic is shell-agnostic.
- Related observation: input written *before* `term.py` sets the host slave
  to raw mode is echoed back by the line discipline (default canonical+ECHO)
  and appears in the output stream. Harmless, but it means output can contain
  echoes of your own input — see P9.

### P4. UTF-8 split across PTY read chunks

**Risk.** `os.read` on a PTY can return a chunk boundary in the middle of a
multi-byte character, corrupting decoding.

**Resolution — no custom code needed.** `pyte.ByteStream` decodes with
`codecs.getincrementaldecoder("utf-8")("replace")` internally (verified in
`pyte/streams.py`), so split sequences are handled correctly. **Feed raw
bytes**, never `str`: `ByteStream.feed(str)` raises
`TypeError: can't concat str to bytes`. (This bit the first version of the
audit script, not the emulator.) Verified end-to-end by the smoke tests:
output-side `printf` with octal-escaped UTF-8 (`café你好`, incl. double-width
CJK via `wcwidth`) and input-side UTF-8 typing both round-trip.

### P5. SIGWINCH handling: why a self-pipe, not a flag, not in-handler work

**Constraints.**

- Doing the resize (ioctl + `screen.resize` + redraw) *inside* the signal
  handler risks re-entrancy with the main loop's rendering.
- Setting a flag and checking it after `select` **doesn't work reliably**:
  per PEP 475, Python retries `select` automatically after a signal handler
  runs, so with no further I/O the loop would block again and never process
  the flag until the next keystroke/output.

**Fix.** Self-pipe wakeup: the handler writes one byte to a non-blocking
pipe; the pipe's read end is one of the three `select` fds; when it wakes the
loop, `_apply_resize()` reads the current size from `TIOCGWINSZ` on stdout,
resizes the screen, propagates to the child PTY, and forces a full redraw.
Multiple rapid resizes coalesce naturally (drain the pipe, apply once, read
the *current* size).

### P6. PTY window-size propagation and session topology

**What must happen.** Two directions, both via `TIOCSWINSZ`:

- **At spawn:** set the size on the master fd immediately after `pty.fork()`
  so the shell starts with the right geometry (otherwise programs that query
  the size at startup see the PTY's default, often 0×0).
- **On resize:** `ioctl(master_fd, TIOCSWINSZ, ...)` — the kernel then sends
  `SIGWINCH` to the *foreground process group of that PTY* (the shell and its
  jobs). You never signal the child yourself.

**Topology facts that matter for testing.**

- `pty.fork()` makes the child a **session leader in a new session** — the
  shell's job control and foreground pgrp are independent of term.py.
- `SIGWINCH` from a PTY master resize goes only to that PTY's foreground
  pgrp. In the smoke harness, the child (term.py) must do `os.setsid()` +
  `ioctl(slave, TIOCSCTTY, 0)` *before* exec, so term.py's pgrp is the
  foreground pgrp of the harness's PTY and receives the resize signal.
- `stty size` prints **rows cols** (not cols rows) — the resize test asserts
  `b"10 40"` after resizing to 40×10.

### P7. Rendering artifacts

Issues found while writing the renderer (all fixed in `Terminal.render`):

- **Trailing newline after the last line scrolls the screen by one row every
  frame** (visible scroll-jitter on each repaint). Fix: join lines with
  `\r\n` *between* lines only; never emit a newline after the last line.
- **Trailing padding:** pyte's `display` lines are space-padded to full
  width. `line.rstrip()` + `\x1b[K` (erase-to-EOL) per line is cheaper and
  artifact-free versus painting all 80 columns.
- **Partial writes:** `os.write` to a tty may write less than requested;
  `_write` loops until the buffer is drained. Writes go through `os.write`
  (unbuffered) rather than `sys.stdout` to avoid flush-ordering issues.
- **Redundant repaints:** frames are compared as
  `(display, cursor.y, cursor.x)`; `pyte`'s `display` property builds a
  *fresh list* on each call, so holding the previous frame for comparison is
  safe (no aliasing).
- **Unknown CSI finals are ignored, not crashed:** pyte silently drops finals
  not in its dispatch table (verified: `ESC [ 8;24;80t`, `ESC [ ? 1016u`,
  `ESC [ s` all feed cleanly) — modern sequences won't break parsing, they
  just won't do anything until implemented.

### P8. Child lifecycle and terminal restoration

- **Exit detection:** `os.read(master)` returns `b""` on EOF (all slave fds
  closed → shell exited) and raises `OSError` (EIO on Linux) if the child is
  already gone. Both break the loop.
- **Reaping:** `os.waitpid(child_pid, 0)` in `_cleanup`. The master fd is
  closed *first* — if the shell is somehow still alive (e.g. stdin-EOF exit
  path), closing the master makes it die on EIO, so the blocking `waitpid`
  can't hang.
- **Raw mode:** saved attrs restored with `TCSADRAIN` in `finally`. If stdin
  isn't a tty (piped input), `termios.tcgetattr` raises `termios.error` —
  caught, and the emulator continues in cooked mode instead of dying.
- **Final state:** cleanup writes `ESC[m ESC[?25h ESC[2J ESC[H` so the host
  terminal is left clean (attributes reset, cursor shown, screen cleared).

### P9. Test markers must differ from echoed input

The PTY echoes typed input into the output stream twice over: the line
discipline echoes before term.py sets raw mode (P3), and readline echoes
thereafter. A test that sends `echo FOO` and waits for `FOO` would match the
*echo* of the command, not its output — a false pass even if output is
completely broken. **Fix:** every test marker is transformed so the output
differs from the echoed input, e.g. `echo smoke-echo-ok | tr a-z A-Z` waits
for `SMOKE-ECHO-OK`. Apply this rule to any new test.

### P10. `pyte` API gotchas (verified against 0.8.2 source)

- **Argument order flips between constructor and resize:**
  `Screen/HistoryScreen(columns, lines, ...)` but
  `screen.resize(lines, columns)`. Easy to get backwards; the resize test
  (P6) is what catches it.
- `HistoryScreen(columns, lines, history=100, ratio=0.5)` — `history` is the
  **total** number of history lines, split between top and bottom queues.
  term.py uses `history=1000`.
- `HistoryScreen` pagination: `next_page()`/`prev_page()` exist and are
  history-aware (`before_event`/`after_event` keep the screen at the history
  bottom for all other events — which also makes any new output snap the
  view back to the live screen). The GUI drives them from `wheelEvent` at
  row granularity (`history.ratio` retuned to a few rows per notch); the TUI
  has **no binding** — see limitations.
- `ByteStream` is the bytes-input stream (`Stream` is text-only); its
  incremental UTF-8 decoder uses `"replace"` error handling.
- `pyte.Stream.events` is the frozenset of handler names — this is the
  iteration set used to generate `TolerantScreen`; keep using it if you add
  handlers or upgrade pyte.
- `pyte` also ships `DiffScreen` (diff-iterator API) — a candidate for the
  rendering upgrade path, but note it is *not* a `HistoryScreen` subclass, so
  combining it with scrollback requires wrapping/composition.

---

## 3. Verified pyte 0.8.2 behavior reference

| Behavior | Status |
|---|---|
| Plain SGR (`ESC [ 1;31 m ...`) | Works |
| Private modes `?1049h/l`, `?2026h`, `?1006h` etc. (`ESC [ ? ... h/l`) | Work (`set_mode`/`reset_mode` declare `private`) |
| Private SGR `ESC [ ? 4 m` (vim) | Crashed raw → fixed by `TolerantScreen` |
| Multi-param sequences `ESC [ 1;2 A` etc. | Crashed raw (positional overflow) → fixed by `TolerantScreen` |
| Private erase `ESC [ ? 2026 J/K` | Still crashes (pyte internal `UnboundLocalError`) → caught by feed safety net |
| Unknown CSI finals (`t`, `s`, `u`, `w`, ...) | Silently ignored, no crash |
| Split multi-byte UTF-8 across `feed()` calls | Handled (incremental decoder) |
| Double-width chars (CJK) | Handled via `wcwidth`; `display` skips wide-char stubs |
| Parser state after exception | Re-initialized (`_send_to_parser` / PR #101) — stream stays usable |
| `screen.display` | Property, fresh list per call; lines space-padded to `columns` |
| Alternate screen (vim/less `?1049h`) | Works end-to-end (verified by smoke tests) |

---

## 4. Known limitations and upgrade paths

Ordered roughly by expected impact for a "more advanced" emulator.
(Items 1–2 were the phase-2 plan's top entries; color is **done** — see §6.)

1. **Rendering performance.** Full repaint per output chunk; flooding
   programs (`yes`) repaint constantly (both frontends). Paths: (a) line/cell
   diffing against the previous frame (TUI already skips identical frames),
   (b) pyte tracks dirty lines in `screen.dirty` (a set of row indices,
   cleared by the consumer) — natural fit for GUI partial repaints,
   (c) pyte's `DiffScreen` (needs composition with `HistoryScreen` for
   scrollback), (d) `curses` for double-buffered TUI output.
2. **Scrollback navigation.** History is recorded (`HistoryScreen`, 1000
   lines). The **GUI is wired**: `wheelEvent` pages through it at row
   granularity (mouse wheel and touchpad), new output snaps back to the
   live bottom via pyte's `before_event`, animations freeze while the
   history view is active, and a stopped animation purges its rows from
   the scrollback so scrolling up never reveals frozen frames. The **TUI**
   still can't page through history: wire `next_page`/`prev_page` to key
   combos (intercept in the `term.py` select loop).
3. **No mouse support.** pyte parses mouse-tracking mode sets (`?1000h` etc.)
   but neither frontend captures host mouse events (needs
   `ESC [ ? 1000/1006 h` sent to the *child*, X10/SGR mouse encoding, and
   host-side capture: raw-mode stdin for TUI, `mousePressEvent`/wheel for
   GUI) nor forwards anything.
4. **Cursor visibility/blink.** The GUI honors `cursor.hidden` (steady block,
   no blink); the TUI always shows the host cursor at the emulated position.
5. **No copy/paste or window-management shortcuts.** GUI: Ctrl+Shift+C/V send
   terminal semantics (`^C`, literal-quote) rather than clipboard operations;
   Meta/Super combos are ignored. Add a shortcut layer in `keyPressEvent`
   before `encode_key` if wanted.
6. **No progressive-enhancement protocols** (kitty keyboard, bracketed paste
   is parsed by pyte but not surfaced, synchronized output `?2026` is a
   no-op, bold font-weight rendering is replaced by Konsole-style intense
   colors — see §6).
7. **POSIX only** (`pty`/`termios`/`fcntl`). A Windows port needs ConPTY.
8. **Minimal configuration.** Shell via argv/`$SHELL`; GUI palette via
   `--colorscheme FILE` (plus env-free defaults); scrollback size, font
   family/size (`gui.py: FONT_CANDIDATES/FONT_SIZE`), and geometry are
   module constants.

When extending, keep the invariants that the tests protect: byte-transparent
input passthrough, resize propagation, raw-mode restoration on every exit
path, emulator survival on unparseable data, and output-only test markers.

---

## 5. Testing notes

Three suites, all runnable headlessly:

| Suite | Command | Covers |
|---|---|---|
| `test_units.py` | `.venv/bin/python test_units.py` | attrs resolution, SGR frame renderer, key encoding, palette parsing, intro animation, erase hook, line tracker, collapse (no PTY, no display) |
| `smoke_test.py` | `.venv/bin/python smoke_test.py` | TUI end-to-end in a real PTY (~15 s, exit 0 = pass) |
| `gui_smoke_test.py` | `.venv/bin/python gui_smoke_test.py` | GUI logic offscreen (`QT_QPA_PLATFORM=offscreen`): startup, command execution, `clear` collapse, resize, child exit |

`smoke_test.py` notes (for extending it):

- The harness runs `term.py` inside its own PTY (`openpty` + fork; child does
  `setsid` + `TIOCSCTTY`, dups slave to 0/1/2, execs `sys.executable
  term.py`). Parent talks to the master fd.
- **Always `em.wait_idle()` (or equivalent) before typing** — typeahead
  during shell startup is lost (P3).
- **Markers must be output-only** (P9): transform the command so its output
  differs from its echo (`| tr a-z A-Z`, `printf` with octal escapes, etc.).
  Color tests additionally pin the exact SGR emission (e.g.
  `\x1b[31;49mREDMARK`) — update the needle if renderer conventions change.
- Timing knobs that currently work (raise them if the test machine is slow):
  `wait_idle(quiet=0.6)`, vim startup `1.2 s`, post-`:wq` `0.8 s`, less
  startup `0.6 s`, resize settle `0.3 s` before `stty size`.
- The SIGINT test uses a **3 s timeout** against a `sleep 5` on purpose: if
  `Ctrl+C` (byte `\x03` passthrough → kernel ISIG on the shell's PTY) works,
  the marker arrives fast; if not, the test fails instead of passing after
  the sleep ends.
- Full-screen app tests assert real effects, not just "it ran": the vim test
  reads back the file vim wrote (`line1-edited`). Prefer effect assertions
  for new tests.
- `Emulator.alive()` (non-blocking `waitpid`) lets the suite abort early if
  term.py dies mid-run instead of producing cascading confusing timeouts.
---

## 6. Phase 2: color and the GUI frontend — decisions and verified facts

### 6.1 Why "Konsole colors" was mostly a renderer fix

Konsole does not colorize hostnames/paths itself — the *shell* does. This
project's `~/.bashrc` (Debian default) sets:

```
PS1='...\[\033[01;32m\]\u@\h\[\033[00m\]:\[\033[01;34m\]\w\[\033[00m\]\$ '
```

(bold green `user@host`, bold blue path — active whenever `$TERM` matches
`*color*`, and the emulator sets `TERM=xterm-256color`). The phase-1
renderer painted `screen.display` (text only), discarding every attribute,
so the colors never reached the screen. The fix walks `screen.buffer`
instead and emits SGR runs. Konsole "looks like Konsole" because it
renders those same codes against its palette; the GUI frontend goes one
step further and owns the palette outright.

### 6.2 Attribute model (verified against pyte 0.8.2 source)

- `pyte.screens.Char` is a NamedTuple:
  `(data, fg, bg, bold, italics, underscore, strikethrough, reverse, blink)`.
- `fg`/`bg` are **strings**: `"default"`, one of 16 color names
  (`black..white`, `brightblack..brightwhite` from `pyte.graphics`), or a
  lowercase `rrggbb` hex string. **256-color and truecolor both arrive as
  hex** — pyte resolves `38;5;n` through its own 256-palette and `38;2;r;g;b`
  directly (see `select_graphic_rendition`).
- `screen.title` is set by OSC 0/2 (`set_title`); the GUI window title
  reads it (the bashrc PS1 already emits `\e]0;...\a`).
- **Wide-char stubs**: after a `wcwidth==2` char, pyte stores a stub cell
  with `data=""` and *identical attributes* (draw path, screens.py). Both
  renderers therefore need no width logic: the stub merges into the same
  run/fill and contributes no text.
- `screen.dirty` is a `set[int]` of changed row indices (consumer clears
  it) — the natural hook for GUI partial repaints if full repaints ever
  get slow.

### 6.3 Shared resolution, two outputs (`attrs.py`)

`attrs.resolve(char)` applies reverse-video by **swapping fg/bg** (never
by emitting SGR 7 — hosts would double-apply) and returns a 7-tuple that
doubles as the run-grouping key. Both frontends consume it:

- `render_ansi.py` (TUI) → SGR parameter strings.
- `palette.py` (GUI) → `(r, g, b)` tuples via the palette.

**TUI emission conventions** (pinned by `test_units.py` and the smoke
test's exact-needle assertion):

- Runs group adjacent cells with equal resolved attrs; each run states
  fg and bg explicitly (`39`/`49` for default) so no run inherits stale
  state; pure-default runs emit `\x1b[0m`.
- Flags: bold `1`, italics `3`, underscore `4`, blink `5`, strikethrough `9`
  (blink is emitted but most hosts ignore it).
- **Bold + basic ANSI fg → bright variant** (30–37 → 90–97); bold never
  affects bg. This matches xterm/Konsole defaults and is what makes the
  `01;32` prompt render as *bright* green.
- Hex specs emit truecolor (`38;2;r;g;b` / `48;2;r;g;b`) — 256-color and
  truecolor are indistinguishable by the time we see them, and every
  modern terminal accepts truecolor.
- Frames start `\x1b[0m\x1b[H`; lines joined with `\r\n` *between* lines
  only (a trailing newline would scroll the screen every repaint — P7);
  `\x1b[K` per line; absolute cursor placement last. TUI `render()` diffs
  the frame string and skips identical repaints.

### 6.4 The Konsole palette (verified, not from memory)

The planning phase flagged "verify the palette against an authoritative
source"; that proved essential. The Debian `konsole` package (25.04.2)
ships **no `.colorscheme` files** (defaults are compiled into the binary
as Qt resources), and this machine had none — so the values were fetched
from the KDE repository: `KDE/konsole data/color-schemes/Linux.colorscheme`
("Linux Colors", the classic Konsole default). Current values — note they
are **not** the old 0/85/170/255 VGA steps:

```
0 (0,0,0)        1 (178,24,24)   2 (24,178,24)   3 (178,104,24)
4 (24,24,178)    5 (178,24,178)  6 (24,178,178)  7 (178,178,178)
8 (104,104,104)  9 (255,84,84)   10 (84,255,84)  11 (255,255,84)
12 (84,84,255)   13 (255,84,255) 14 (84,255,255) 15 (255,255,255)
Background (0,0,0)   Foreground (178,178,178)
ForegroundIntense (255,255,255)  BackgroundIntense (104,104,104)
```

**File format** (also verified): the modern `.colorscheme` is
*section-based*, not the flat `Color0=r,g,b` format one might assume:

```ini
[Color1]
Color=178,24,24
[Color1Intense]
Color=255,84,84
[Background]
Color=0,0,0
[Foreground]
Color=178,178,178
[General]
Description=Linux Colors
```

`palette.load_colorscheme()` accepts this format *and* legacy flat-key
files (missing entries fall back to the bundled defaults). To match a
user's actual Konsole exactly: export/copy their scheme file and pass
`gui.py --colorscheme FILE`.

**Konsole's bold semantics** (from the same file): bold text uses the
*Intense* variants — `ForegroundIntense` for default fg, `ColorNIntense`
for basic colors. `Palette.resolve_rgb(spec, bold=...)` mirrors this
(bold brightens fg only). The TUI expresses the same idea via 90–97 SGR
codes and lets the host decide the RGB.

**Update:** the bundled default is no longer "Linux Colors". It was
replaced by "Accretion", an ember theme aligned with the ASCII black
hole animation (`singularitty/blackhole.py`): its 16 colors are
stretches of that script's truecolor ramp (shadow `(10,4,2)` → deep
ember `(95,22,8)` → orange `(205,72,20)` → bright orange `(255,160,60)`
→ white-hot `(255,246,214)`), and the background is a dark ashy grey
with a hint of red `(22,17,17)` instead of pitch black. Konsole
"Linux Colors" remains available via `--colorscheme` (export it from
Konsole, or reconstruct from the values above).

### 6.5 GUI frontend (PySide6 6.12.1, verified facts)

- **`QSocketNotifier(fd, Type.Read)`** integrates the PTY master fd into
  Qt's event loop (documented for arbitrary fds, not just sockets); one
  notifier per fd per type. EOF → disable notifier → `child_exited`
  signal → window close.
- **Resize needs no SIGWINCH plumbing in the GUI**: Qt delivers
  `resizeEvent`; the handler computes cols/rows from cell metrics and
  calls `Session.resize()` (which does the `TIOCSWINSZ` ioctl; the kernel
  signals the shell). The TUI keeps the self-pipe design (P5).
- **`Session.resize()` returns whether the size changed** so callers skip
  redundant repaints.
- **PySide6 6.12 exposes no `Qt.Key.Key_Kp*` enums** (verified: zero
  matches in `QtCore.abi3.so`). No real loss: with NumLock on, keypad
  keys arrive via `QKeyEvent.text()`; with NumLock off, Qt reports the
  plain `Key_*` values plus `KeypadModifier` — already covered by the
  tables in `keys.py`. Keypad Enter is `Key_Enter`.
- `QKeyEvent.text()` returns the generated Unicode (empty under
  Ctrl/Alt/Meta) — printable text, UTF-8, and compose/dead keys all come
  from it; Alt+letter needs a key-code fallback because text is
  suppressed.
- `QKeyEvent` objects construct fine without a `QApplication` — key
  encoding is unit-testable headlessly.
- Painting: per-cell `drawText` (not per-run strings) so mixed-width
  glyphs stay cell-aligned; bg filled per run (stubs included, so wide
  chars get correct two-cell backgrounds); underline/strikethrough drawn
  as lines; steady block cursor honoring `cursor.hidden`. Font: first
  available of DejaVu Sans Mono / Liberation Mono / Noto Sans Mono / Hack /
  Nimbus Mono PS at 11 pt (`gui.py` constants); cell metrics from
  `QFontMetrics.horizontalAdvance("M")` / `.height()` / `.ascent()`.
- Window title: `Singularitty`, or `Singularitty — <shell title>` once
  the shell sets one via OSC (synced on a 500 ms timer).
- `app.setDesktopFileName("singularitty")` still sets the Wayland/KDE
  app-id. A bundled `singularitty.desktop` launcher entry used to ship
  alongside it (install by copying to `~/.local/share/applications/`);
  it has been deleted — its `Exec=` path pointed at the pre-rename
  checkout and nothing kept it current. Recreate it if desktop-launcher
  integration is wanted again, with an absolute `Exec=` path matching
  wherever the project lives.
- Environment: KDE Plasma 6.3.6, Debian 13 (trixie), **Wayland** session —
  plain Qt windows are unrestricted there; nothing in this design needs
  X11-only APIs.

### 6.6 Key encoding (`keys.py`) conventions

xterm-style: cursor/nav/function keys carry the modifier in the CSI
parameter (`Alt+Up` → `ESC[1;3A`, `Ctrl+Up` → `ESC[1;5A`); Alt on keys
without a modifier channel becomes an ESC prefix (`Alt+b` → `ESC b`,
`Alt+Enter` → `ESC CR`); Ctrl+letter → control codes; F1–F4 → SS3,
F5+ → `CSI <num>~`. Deliberate v1 gaps (documented in the module
docstring): no clipboard shortcuts (Ctrl+Shift+C sends `^C`), no
Meta/Super handling, no kitty keyboard protocol.

---

## 7. The persistent black hole animation (GUI)

### 7.1 What it is

On startup the GUI paints the ray-traced accretion-disk animation from
`blackhole.py` (the revised v2 engine, vendored from
`../blackhole/blackhole_v2.py`: exact Schwarzschild null-geodesic lens
map, blackbody disk colors, stars, photon ring) into the top of the
screen (`intro.Animation`). It covers a generous fraction of the window
— `ANIM_HEIGHT_FRACTION` (0.8) of the rows, floored at `MIN_ANIM_ROWS`
(12) and capped at `MAX_ANIM_ROWS` (24) to keep the lens-map cost
bounded — so it reads as part of the terminal rather than a banner, and
scales with the window. It is not a splash screen: it keeps animating —
a fresh frame every timer tick — for as long as any of it is in view,
and the terminal is fully usable from the first moment. `--no-intro`
disables it. The TUI frontend has no animation; it stays minimal.

The layout is deliberate: animation in the top rows, the shell prompt
at the **bottom** of the screen, empty rows between. They occupy
disjoint screen regions, so the animation and the shell never fight
over content — command output scrolls up through the gap and only
touches the animation by scrolling it off the top.

### 7.2 Stopping: three ways out, all permanent

`Animation.tick()` (driven by a `QTimer` in `gui.py`) returns `False`
— and the timer stops — when:

* **Scrolled out of view.** pyte's `HistoryScreen` appends the top row
  to `history.top` on every scroll-up, so
  `len(screen.history.top)` counts how many rows have scrolled off the
  top. The animation is painted with a matching row offset
  (`paint_frame(screen, img, offset)`), so it scrolls away intact while
  still animating; once `offset >= height`, nothing is left to show.
* **Overwritten.** Each tick verifies the region still holds the frame
  it last painted (cell-by-cell Char comparison). A full-screen app
  (vim/less), a screen clear, or anything else drawing over the rows
  fails this check, and the animation yields the window to the
  terminal for good. (Verified: vim starts → animation stops → vim
  owns the window → shell still usable after `:qa!`.)
* **Resized** (safety net). The GUI's debounced resize commit calls
  `rescale()` (§9), which rebuilds the scene for the new geometry and
  transplants the simulation state, so the animation normally never
  sees a geometry change; the tick's geometry check remains for any
  path that resizes the screen directly (and is what the unit tests
  pin).

While the window is hidden (`isVisible()` false) the tick skips
rendering, so a minimized window burns no CPU on unseen frames.

### 7.3 Prompt placement and terminal queries

`Animation.start()` parks the screen cursor on the bottom row before
any shell output is fed, so the shell's buffered prompt lands there —
the terminal is ready immediately, no keypress needed (the old design's
"prompt appears only after a keypress" is gone; it no longer pauses
shell output at all). Relatedly, `Session` now wires
`screen.write_process_input` to the PTY master, so pyte's answers to
terminal queries (`ESC[6n` cursor-position reports, device status,
device attributes) actually reach the shell instead of going nowhere.

### 7.4 Painting: direct cell writes, not SGR feeds

Each frame is painted by writing one `pyte.screens.Char` per cell (the
engine's ASCII character with its truecolor hex foreground, default
background) directly into `screen.buffer`; feeding the equivalent SGR
escapes through pyte's parser at animation rates would be far slower.
The v2 engine inverted the cost structure: the ray-trace happens once,
in a `LensMap` cached per camera geometry by `blackhole.get_lens()`
(~40 ms at 80×19–23 on the dev machine), and each frame is cheap
vectorized shading of the stored crossings plus particles (~1 ms).
`Animation.tick()` still keeps motion real-time: it steps the
simulation up to the wall-clock frame it should be at (`perf_counter`
elapsed × fps), with a bounded catch-up (`MAX_CATCHUP_STEPS`) so a slow
or previously hidden window converges instead of stalling the event
loop or running in slow motion.

### 7.5 Testing

Unit tests pin `paint_frame` (character, hex color, row offset,
`max_rows`), `Animation.start()` (cursor parked at the bottom), and all
three stop conditions (scroll-out via synthetic linefeeds, overwrite via
`ESC[2J`, resize — the tick safety net, §9) — including the scrollback
purge on every stop path — plus the too-small-screen refusal and the
`rescale()` state transplant. The full behavior
was verified end-to-end offscreen: prompt at the bottom with no
keypress, animation still running past the old 5 s cap, commands and
readline editing working mid-animation, permanent stop after scrolling
out, and the vim handoff.

---

## 8. The `clear` collapse (GUI)

### 8.1 What it is

Typing `clear` collapses the whole screen into the black hole
(`collapse.CollapseAnimation`). When Enter completes the command
`clear`, every screen row — command output *and* the prompt line alike
— is snapshotted before the shell's echo, scroll and erase touch it.
The snapshot becomes the simulation's text particles: frame zero
reproduces the screen exactly (the engine maps captured rows 1:1 onto
screen cells through the same camera that placed them), the text holds
for a beat, then breaks loose, spirals into the hole and settles into a
rotating accretion disk built from the original letters.

The animation covers the whole window **except the bottom row**, which
stays free for the fresh prompt line: the erase hook parks the cursor on
the bottom row when the shell's erase arrives, so the shell's own PS1
output lands there — no matter where the old input line happened to be
(a prompt in the middle of the screen is consumed like any other row,
and the new input line is always created at the very bottom). The shell
stays fully usable throughout: typing echoes on the bottom row while the
disk turns above it.

Once every particle is swallowed the disk **persists** (like the intro)
and scrolls away with subsequent output; the animation stops for good
only when the whole animation has scrolled out of the window or when
its region is overwritten (a window resize rescales it instead — §9).
An empty screen falls back to the engine's built-in `DEFAULT_TEXT` so
the effect always happens.

When an animation stops, its rows are **purged from the scrollback**
(`ScreenAnimation._purge_history`): what scrolled off is a frozen copy
of the last painted frame, so after the animation is gone, scrolling
back up shows the terminal's real history instead of the disk. Only the
animation's own rows are removed (the `_rows` entries appended right
after the baseline recorded at `start()`); real content that scrolled
off after them stays. Because paging through history would otherwise
trip the region-intact check and kill the animation just from
scrolling, the GUI also **freezes ticking while the history view is
active** (`_anim_tick` checks `history.position`) — the animation
resumes when the view returns to the bottom (wheel-down or any new
output, which pyte's `before_event` snaps back for free).

The purge leaves one artifact of its own: the screen rows the animation
never owned (the intro's reserved band below it, blank early in a
session) scroll into the scrollback right behind it and surface as a
block of blank space above the first real line. The GUI's `wheelEvent`
therefore trims **leading blank rows** from the scrollback before
paging up (`gui.trim_blank_history`): they are the oldest entries, so
trimming them before they can be revealed is lossless for real content
(the trim stops at the first non-blank row; blanks *after* content stay).

### 8.2 Trigger: keystroke tracker + erase hook

The trigger is two-part, because full-screen erases come from many
sources and must not all collapse the screen:

* **`LineTracker`** (`collapse.py`) watches the line being typed, fed
  every key event from `TerminalWidget.keyPressEvent`. Enter on exactly
  `clear` (whitespace-trimmed) arms the collapse and snapshots the
  screen. Editing operations the tracker cannot model — history recall,
  completion, cursor motion, word deletion, Alt/Meta prefixes — put the
  line in an *unknown* state; Enter after unknown never triggers.
  Deliberately conservative: a missed collapse is just a normal clear,
  a false one would eat the screen. Known limitations: an aliased
  `clear`, `clear -f`, or a history-recalled `clear` will not trigger.
* **The erase hook** (`core.py`): `TolerantScreen.erase_in_display`
  calls an optional per-instance `screen.erase_hook(screen, how)` after
  every display erase. `gui.py` wires it to the widget: a full-screen
  erase (`how` 2 or 3) consumes a *fresh* arm (within `ARM_TIMEOUT`,
  2 s) and starts the collapse — unless the alternate screen is active
  (`1049 << 5` in `screen.mode`: vim/less startup, not a shell clear).
  Erases without an arm (DECCOLM's internal erase, vim, …) are ignored.

### 8.3 The clear transaction: why the frame needs repainting

The shell's `clear` emits more than one full-screen erase: xterm's
terminfo is `clear=\E[H\E[2J` (verified with `infocmp`), and some
configurations append `\E[3J`. The hook fires *after* pyte has erased
every row, so:

1. `ESC[2J` → hook starts the collapse, paints frame zero, parks the
   cursor on the bottom row.
2. `ESC[3J` → pyte erases every row **again** (wiping frame zero) and
   resets the scrollback — *then* the hook fires. Any further erase
   inside the `REPOSITION_WINDOW` (0.5 s) re-parks the cursor and calls
   `CollapseAnimation.repaint_current()`, which repaints the last frame
   without advancing the simulation. The frame survives the whole
   sequence, in either erase order.
3. The shell's PS1 lands on the bottom row (cursor parked there), and
   readline's relative cursor tracking stays consistent — the same
   "let the shell place its own prompt" principle as the intro's parked
   cursor (§7.3).

Scroll tracking copes with the transaction's side effects: the collapse
baselines `len(screen.history.top)` on its **first tick** (after the
transaction finished), re-baselines if a scrollback reset shrinks it
below the baseline, and stops when the offset reaches the painted row
count. The boundary row (shell content that rose into the region after
a scroll) is excluded from painting and the intact-check, exactly as in
the intro.

### 8.4 The persistent disk: `_PersistInfall`

The scene's disk glow is driven by particle density (the presence
grid). Once the last letter crosses the horizon the density would fall
to zero and the disk would fade out — so `_PersistInfall` (a thin
`blackhole.Infall` subclass) freezes the last non-zero presence grid
and keeps returning it after `count == 0`. The scene's smoothed
presence field converges to the frozen grid, and the disk keeps glowing
and rotating (via the engine's disk turbulence, which is driven by
simulation time) until the animation scrolls out. `Scene.finished` is
deliberately ignored.

### 8.5 GUI wiring

`TerminalWidget` owns everything: the `LineTracker`, the arm slot, the
current animation (intro *or* collapse — a collapse replaces a running
intro), one `QTimer` shared by both, and the erase-hook connection.
`start_intro()` starts the startup animation; the erase hook starts the
collapse timer on demand (so `--no-intro` still gets collapses). The
collapse is painted into the pyte buffer like the intro — no separate
widget — so it *is* terminal content: same font, same palette, same
grid, and shell output naturally takes the window back.

### 8.6 Testing

`LineTrackerTests` pin the trigger state machine (match, near-misses,
backspace correction, Ctrl+C/U resets, navigation/Tab poisoning, Alt
poisoning). `CollapseTests` pin the capture (every row including the
prompt), cursor parking + bottom-row exemption, frame-zero reproduction
of the snapshot, the `DEFAULT_TEXT` fallback, all three stop conditions
(scroll-out takes exactly `lines - 1` scrolls), the tiny-screen
refusal, and `_PersistInfall`'s freeze. `gui_smoke_test.py` runs the
whole flow offscreen: type `clear` through real key events, the erase
hook starts the animation, the fresh prompt and cursor are on the
bottom row, and the region above is painted.

---

## 9. Resize: reflow and animation rescale (GUI)

### 9.1 The problem

Resizing the window changed the grid but never the *text*: pyte's
`Screen.resize` pads new columns and clips the right edge on a shrink,
so a line soft-wrapped at 80 columns stayed wrapped at 80 columns
forever, and narrowing a window destroyed content a re-wrap could have
saved ("whatever is on the terminal stays fixed"). The resize plumbing
itself (resizeEvent → Session.resize → TIOCSWINSZ → SIGWINCH) was
already fine and tested; what was missing was re-wrapping — and a
policy for the animations, which the old design killed on any resize.

### 9.2 Reflow: `core.reflow`

pyte records no per-row soft-wrap flag (the `wrap` field on its
`Savepoint` is the pending-wrap cursor state, unrelated), so wrap
points are **inferred**: a row counts as wrapped when its last cell
holds visible content (or a wide-char stub, meaning a wide char filled
the last two columns) — the cursor hit the right margin. The whole row
sequence (`history.top` + buffer) is joined into logical lines, re-wrapped
at the new width (wcwidth-aware; wide chars are never split and get a
regenerated stub cell; combining marks merge into the previous cell),
and redistributed **tail-first**: the newest `new_lines` rows land in
the buffer, overflow stays in `history.top` (dropping past its maxlen).

Two stripping rules keep padding from masquerading as content:

* **per logical line:** trailing spaces (and wide-char stubs) are
  stripped from each joined line before re-wrapping. Without this, the
  padding spaces of an old wide row re-wrap into *real blank rows* at
  the narrow width; widening then leaves them as interior gaps and the
  scrollback desyncs (the "extra space" bug: shrink splits a line,
  widen re-joins it, and the split's blank companion survives between
  content rows). A line that was all spaces keeps one blank cell, so
  genuine interior blank lines are preserved.
* **sequence level:** trailing visually-blank rows (the empty screen
  below the cursor) are dropped before distribution — otherwise the
  blanks a re-wrap leaves would push real content into the scrollback
  (caught by `test_narrow_reraps_instead_of_clipping`).

The cursor follows its content through the join and re-wrap. When it
sat in the stripped trailing padding of its line (pending wrap at the
old margin, or just past the last character — the shell's input line),
the exact target runs off the re-wrapped segment and the fallback
anchors it on the **first row of its own re-wrapped line** when that
line now spans several rows; single-row lines keep the exact
end-of-content column. The first-row anchoring is deliberate (§9.6):
the shell's SIGWINCH redraw is "\r + erase-line + reprint", and \r
lands on column 0 of whatever row the cursor is on — a cursor left on
a lower row of a wrapped input line orphans the rows above it and
duplicates the prompt on every redraw. `history.bottom` rows re-wrap
individually — no join across the bottom/buffer boundary, whose
adjacency is unknowable.

**Known artifacts of inference** (all bounded, none data-destroying):

* a line that *legitimately* ends with a character in the very last
  column is indistinguishable from a wrapped one and gets joined with
  the next line (rare; heals on the next full redraw of that region);
* a combining mark stranded at a re-wrap boundary with nothing to
  merge into is dropped (pyte would have merged it into the previous
  row's last cell);
* callers gate the call: the alternate screen (vim/less — real
  terminals don't reflow it either) and DECAWM-off (nothing could have
  wrapped; every full row would look "wrapped") skip reflow entirely,
  and row-count-only changes need none.

The TUI never reflows: the host terminal re-wraps for itself, so
`term.py`'s SIGWINCH path is untouched.

### 9.3 Debounced commit: `gui._commit_resize`

`resizeEvent` no longer resizes anything. It snaps back out of any
history view, freezes the animation timer, repaints the old grid
letterboxed, and (re)starts a single-shot timer (`RESIZE_SETTLE_MS`,
150 ms). The commit then runs, in this order:

1. **purge** a running animation's history rows (`purge_history()`) —
   after the reflow rewrites `history.top`, its old-geometry frames are
   merged into re-wrapped shell text and can no longer be identified;
2. **reflow** on a width change (gates above);
3. **`Session.resize`** — bookkeeping + TIOCSWINSZ (SIGWINCH to the
   shell); pyte's own resize is a no-op afterwards, the screen is
   already at the new geometry;
4. **`anim.rescale()`** — after the reflow, which would otherwise
   mangle the animation's rows;
5. repaint.

Why debounce at all: reflow is inference-based and a plain pyte
resize is lossy on a shrink, so applying either per pixel of a drag
would both thrash and destroy content; once per gesture is correct.
Side benefit: the shell gets one SIGWINCH per gesture instead of one
per pixel (fewer full redraws of ncurses apps).

### 9.4 Animations survive: `ScreenAnimation.rescale`

The engine's state turned out to be almost entirely
**resolution-independent**, so a resize can transplant it instead of
restarting the simulation (the user-visible "disk re-forms" failure
mode only happens if you rebuild *from the captured text*):

* `Infall` particles live in **physical 3-D coordinates**; the camera
  is used only to place them initially and to project them when
  rendering. The same particle system drops into a scene built for the
  new grid and the letters re-project at the new resolution.
* the disk-presence field `pgrid` is **polar-binned**
  (`NR_BINS × NA_BINS`), independent of the character grid;
* time is a plain **frame counter** (`t = frame / fps`) and disk
  shading is a deterministic function of time + lens + `pgrid`.

So `rescale()` rebuilds the scene via the subclass `_build_scene()`
(which recomputes `_rows` and still refuses tiny screens) and copies
`frame`, `pgrid`, `t_end`/`t_release`, and the `sim` object itself
from the old scene; the simulation then resumes exactly where it
paused. The only genuinely new piece is the per-geometry `LensMap`
ray-trace (~40 ms per new size, cached by `blackhole.get_lens`) — once
per settled gesture, off the hot path. The star field differs slightly
between geometries (`LensMap._make_stars` is per-camera); it reads as
background noise.

Two ordering bugs found while wiring this up, both pinned by tests:

* **cursor re-park**: `rescale()` must park the cursor on the *new*
  bottom row. Otherwise it stays on the old bottom row — which a
  taller screen turns into an animation row — and the shell's next
  prompt lands inside the frame, tripping the region-intact check and
  killing the animation one tick after the resize (this is exactly
  what the first integration run showed). Cost: a prompt drawn before
  the resize sits in the band the frame repaints over; the shell
  redraws it on the next line.
* **purge before reflow** (§9.3 step 1): the purge accounting
  (`_history_base` + `_rows`) is only valid against the pre-reflow
  scrollback. Frames that already scrolled off may remain after a
  resize — bounded, documented, and only for the old geometry.

The GUI freezes ticking during the drag (`resizeEvent` stops the
animation timer) so no frame is painted over rows that are about to be
re-wrapped, and the tick's geometry check stays as a safety net for
resizes that bypass the commit path.

### 9.5 Testing

`ReflowTests` pin the join/rerap semantics (widen joins, narrow
re-wraps without clipping, short rows never join, scrollback re-joins,
cursor follows content, pending-wrap and end-of-line cursor anchoring,
wide chars unsplit, no-op on unchanged width, blank padding on shrink,
interior blanks survive) and the full shrink→widen **round trip**
(`test_round_trip_leaves_no_phantom_blanks`: the layout must come back
byte-identical, history empty). `IntroTests` / `CollapseTests` pin
`rescale()` (state carried, scene rebuilt, ticks continue, tiny-screen
refusal, no-op when unchanged) and the public `purge_history()`.
`gui_smoke_test.py` runs it end-to-end offscreen: a 150-char line
wrapped at 80 columns re-joins into a 100-column row after a widened
resize, the resize still propagates to the session, and a running
intro survives a drag (frozen mid-gesture, rescaled at commit, frames
advancing afterwards).

### 9.6 Known limitation: the shell's stale redraw after a widen

When the input line (the shell prompt) *wrapped* at the old width and
re-wraps to *fewer* rows at the new one, bash's readline can eat one
content row above the prompt. Mechanism, captured from the wire:
readline's forced SIGWINCH redraw is `\r ESC[K` — and, while it still
tracks the input line as occupying two display rows (its wrap state
from when it last *painted* the line, not from a fresh size query),
`\r ESC[A ESC[K` for the row above too — then it reprints the prompt.
In a non-reflowing terminal (verified with a plain PTY resize) both
cleared rows are the prompt's own wrapped rows, so it is harmless;
after a reflow the prompt is one row and the "row above" is real
content, which is erased and replaced by the reprinted prompt.

No cursor anchoring avoids it (the clear always covers the cursor row
plus one, per readline's tracked rows), and the obvious mitigation —
signal the PTY first, let the redraw land on the old screen, reflow
once the redraw arrives — trades one race for another (the redraw can
span multiple reads; reflowing between chunks mis-wraps its tail, and
a fixed-delay timer is a guess that fails whenever the shell is slow).
zsh/fish redraw differently again, so nothing here is verifiable
across shells. It is therefore **documented, not mitigated**: it costs
one row of content, only when the prompt wraps at the old width, only
on a widen, and the next full-screen redraw heals it. Revisit if users
hit it with their prompt widths.
