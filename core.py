"""core - shared terminal session machinery.

Owns the PTY, the child shell, and the pyte screen model. Frontends
(the TUI in ``term.py``, the GUI in ``gui.py``) drive a ``Session`` and
render its screen; they own input acquisition (raw-mode stdin vs. Qt key
events) and output painting.

Also defines ``TolerantScreen``: the pyte screen subclass that survives
pyte 0.8.2's dispatch quirks (see DESIGN_NOTES.md, P1/P2), and
``reflow()``: the text re-wrapping pyte's resize does not do (the GUI
frontend calls it before ``Session.resize`` when the width changes).
"""

import fcntl
import inspect
import os
import pty
import struct
import termios
import unicodedata
from collections import deque

import pyte
from pyte.screens import StaticDefaultDict
from wcwidth import wcwidth

DEFAULT_COLS = 80
DEFAULT_ROWS = 24
CHILD_TERM = "xterm-256color"
SCROLLBACK = 1000


def winsize(rows: int, cols: int) -> bytes:
    """Pack a window size the way TIOCSWINSZ expects."""
    return struct.pack("HHHH", rows, cols, 0, 0)


def _tolerant_method(base_func):
    """Build a method wrapper that absorbs pyte's dispatch quirks.

    pyte 0.8.2 forwards every CSI parameter positionally and passes
    ``private=True`` for ``ESC [ ? ...`` sequences (vim sends e.g.
    ``ESC [ ? 4 m``). Most Screen handlers have strict signatures, so
    those calls raise TypeError. The wrapper drops keyword arguments the
    handler does not declare and truncates excess positional arguments,
    so an unknown sequence is ignored instead of crashing the emulator.
    """
    try:
        params = list(inspect.signature(base_func).parameters.values())
    except (TypeError, ValueError):
        params = None

    def method(self, *args, **kwargs):
        if params is not None:
            positional = [p for p in params
                          if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
            if positional and positional[0].name == "self":
                positional = positional[1:]  # self is already bound
            if not any(p.kind == p.VAR_POSITIONAL for p in params):
                # Slots already filled by keyword args cannot also take a
                # positional arg (e.g. erase_in_line(1, 2, private=True)
                # would bind 2 to *both* "private" slots).
                assignable = [p for p in positional if p.name not in kwargs]
                args = args[:len(assignable)]
            if not any(p.kind == p.VAR_KEYWORD for p in params):
                names = {p.name for p in params}
                kwargs = {k: v for k, v in kwargs.items() if k in names}
        return base_func(self, *args, **kwargs)

    method.__name__ = getattr(base_func, "__name__", "method")
    return method


def _build_tolerant_screen():
    """TolerantScreen = HistoryScreen with every stream event made tolerant."""
    namespace = {}
    for name in sorted(pyte.Stream.events):
        base = getattr(pyte.HistoryScreen, name, None)
        if callable(base):
            namespace[name] = _tolerant_method(base)

    # Frontend hook for display erases: the GUI uses it to spot the
    # full-screen erase a shell's `clear` emits (ESC[2J / ESC[3J) and start
    # the collapse animation. Optional per-instance callable
    # ``screen.erase_hook(screen, how)``; None (the default, and always in
    # the TUI frontend) is a no-op. Class-level rather than an instance
    # attribute because HistoryScreen re-wraps stream-event methods on
    # every attribute access.
    base_erase_display = namespace["erase_in_display"]

    def erase_in_display(self, how=0, *args, **kwargs):
        result = base_erase_display(self, how, *args, **kwargs)
        hook = getattr(self, "erase_hook", None)
        if hook is not None:
            hook(self, how)
        return result

    namespace["erase_in_display"] = erase_in_display
    return type("TolerantScreen", (pyte.HistoryScreen,), namespace)


TolerantScreen = _build_tolerant_screen()


# -- reflow ------------------------------------------------------------------
#
# pyte's Screen.resize only pads new columns and clips the overflow away
# on a shrink: soft-wrapped lines stay wrapped at the old width forever,
# and a narrowing window destroys content a re-wrap could have saved.
# `reflow` rebuilds the whole row sequence (scrollback + buffer) at the
# new width. pyte records no per-row soft-wrap flag (the `wrap` field on
# its Savepoint is unrelated), so wrap points are inferred -- see
# _row_is_wrapped and DESIGN_NOTES.md for the trade-offs.

def _row_is_wrapped(cells):
    """Heuristic soft-wrap detection for one row at the old width.

    True when the row ends in visible content (or a wide-char stub,
    which means a wide char filled the last two columns): the cursor
    reached the right margin, so the row wrapped into the next one.
    A row ending in plain spaces was not full and never wrapped.
    """
    if not cells:
        return False
    last = cells[-1]
    if last.data == "":
        return True
    return last.data not in (" ", "")


def _reflow_row(cells, new_cols, target=None, line_at=None):
    """Re-wrap one logical line's cells into rows ``new_cols`` wide.

    Wide chars are never split: one that does not fit moves to the next
    row, and pyte's empty stub cell is regenerated after each wide char
    that is not at a row end. Zero-width (combining) chars merge into
    the preceding cell, as pyte's ``draw`` does -- a leading one with
    nothing to merge into is dropped.

    ``target`` is the index (counting visible chars only, stubs
    excluded) of the character the cursor sits on; when given, the
    return carries ``(row, x)`` for it. ``line_at`` is the index of the
    first char of the cursor's own (old) row; the return carries the
    new row that char landed on (or None). Returns ``(rows, hit,
    line_row)`` where ``rows`` is a list of cell lists and ``hit`` is
    the cursor landing spot or None (target past the end of the line).
    """
    rows = []
    cur = []
    width = 0        # cells used in `cur` (wide chars count 2)
    cellno = 0       # raw cells placed in `cur`, stubs included
    cidx = 0         # visible chars placed so far
    hit = None
    line_row = None
    for ch in cells:
        data = ch.data
        if data == "":            # wide-char stub: regenerated on place
            continue
        w = wcwidth(data)
        if w < 1:                 # zero-width: combine into the previous
            if cur:
                cur[-1] = cur[-1]._replace(
                    data=unicodedata.normalize("NFC", cur[-1].data + data))
            continue
        if width + w > new_cols and cur:
            rows.append(cur)
            cur, width, cellno = [], 0, 0
        if line_at is not None and line_row is None and cidx >= line_at:
            line_row = len(rows)
        x_here = cellno
        cur.append(ch)
        width += w
        cellno += w
        if w == 2 and width < new_cols:
            cur.append(ch._replace(data=""))
            cellno += 1
        if target is not None and hit is None and cidx == target:
            hit = (len(rows), x_here)
        cidx += 1
    if cur:
        rows.append(cur)
    return rows, hit, line_row


def reflow(screen, old_cols, new_cols, new_lines):
    """Re-wrap the screen and its scrollback from ``old_cols`` to ``new_cols``.

    The sequence ``history.top`` + buffer rows is joined into logical
    lines (consecutive rows whose last cell holds visible content were
    soft-wrapped -- inferred, see ``_row_is_wrapped``), re-wrapped at
    the new width, and redistributed tail-first: the last ``new_lines``
    rows land in the buffer (fresh blanks pad the bottom when the
    content shrank), everything older stays in ``history.top`` (dropping
    off the front past its maxlen). ``history.bottom`` rows are re-wrapped
    individually -- no join across the bottom/buffer boundary. The cursor
    follows its content (a pending wrap at the old right margin parks at
    the end of the re-wrapped line instead).

    ``screen.lines``/``columns`` are left at the new geometry, so a
    subsequent ``Session.resize`` only updates its bookkeeping and the
    PTY. No-op when the width is unchanged.

    Callers must gate the call: skip on the alternate screen (vim/less;
    real terminals do not reflow it) and when DECAWM (autowrap) is off
    (nothing could have soft-wrapped). The GUI frontend calls this from
    its debounced resize commit; the TUI never does -- the host terminal
    re-wraps for itself.
    """
    if old_cols <= 0 or new_cols <= 0 or new_lines <= 0 or old_cols == new_cols:
        return
    default = screen.default_char

    def as_row(cells):
        row = StaticDefaultDict(default)
        for x, ch in enumerate(cells):
            row[x] = ch
        return row

    top = list(screen.history.top)
    rows = top + [screen.buffer[y] for y in range(screen.lines)]
    n = len(rows)

    # -- join soft-wrapped runs into logical lines ----------------------
    # A segment is (cells, first_row, [(row, offset_within_cells), ...]).
    segments = []
    cells, start, offsets = [], 0, []
    for i in range(n):
        row = [rows[i][x] for x in range(old_cols)]
        wraps = i < n - 1 and _row_is_wrapped(row)
        if wraps:
            # Drop the stub a wide char may have left at the previous
            # row's end before joining this row's cells onto it.
            while cells and cells[-1].data == "":
                cells.pop()
        offsets.append((i, len(cells)))
        cells.extend(row)
        if not wraps:
            # Trailing spaces at the end of a logical line are old row
            # padding, not content -- and re-wrapping them at a narrower
            # width would materialize phantom blank rows that survive
            # widening as interior gaps (desyncing the scrollback).
            # Strip them; a line that was all spaces keeps one blank
            # cell, so genuine interior blank lines are preserved.
            end = len(cells)
            while end and cells[end - 1].data in (" ", ""):
                end -= 1
            if end == 0 and cells:
                end = 1
            segments.append((cells[:end], start, offsets))
            cells, start, offsets = [], i + 1, []

    # -- where does the cursor sit, in logical-line coordinates? ---------
    gx, gy = screen.cursor.x, len(top) + screen.cursor.y
    cursor_seg, target, cursor_off = None, None, None
    for si, (seg_cells, seg_start, seg_offsets) in enumerate(segments):
        if seg_start <= gy <= seg_offsets[-1][0]:
            cursor_seg = si
            cursor_off = next(off for r, off in seg_offsets if r == gy)
            target = cursor_off + gx
            break

    # -- re-wrap at the new width ----------------------------------------
    new_rows = []
    hit = None
    seg_span = None            # (first_row, row_count, cursor's first row)
    for si, (seg_cells, seg_start, seg_offsets) in enumerate(segments):
        seg_rows, seg_hit, seg_line = _reflow_row(
            seg_cells, new_cols,
            target=target if si == cursor_seg else None,
            line_at=cursor_off if si == cursor_seg else None)
        base = len(new_rows)
        new_rows.extend(seg_rows)
        if si == cursor_seg:
            seg_span = (base, len(seg_rows),
                        seg_line if seg_line is not None
                        else len(seg_rows) - 1)
        if seg_hit is not None and hit is None:
            hit = (base + seg_hit[0], seg_hit[1])
    if hit is None and seg_span is not None:
        # The cursor sat in the stripped trailing padding of its line
        # (pending wrap at the old right margin, or just past the last
        # character), so its target index runs off the end of the
        # re-wrapped segment. This is the shell's input line, and its
        # SIGWINCH redraw is "\r + erase-line + reprint the whole
        # line": \r lands on column 0 of whatever physical row the
        # cursor is on, so a cursor left on a lower row of a wrapped
        # input line orphans the rows above it and duplicates the
        # prompt on every redraw. Park the cursor on the first row of
        # its own re-wrapped line instead -- that makes the redraw
        # idempotent. A single-row line keeps the exact end-of-content
        # column.
        first, count, line_row = seg_span
        if count - 1 > line_row:
            hit = (first + line_row, 0)
        else:
            x = target - line_row * new_cols
            hit = (first + line_row, max(0, min(x, new_cols - 1)))

    # Trailing visually-blank rows (the empty screen below the cursor,
    # and the space rows a re-wrap leaves behind line padding) are not
    # content: dropping them keeps real text out of the scrollback --
    # the buffer is padded with fresh blanks anyway. Interior blanks
    # (a blank line between two outputs) are content and stay.
    while new_rows and all(c.data in (" ", "") for c in new_rows[-1]):
        new_rows.pop()

    # -- redistribute: newest rows to the buffer, older to history -------
    total = len(new_rows)
    keep = max(0, total - new_lines)
    buf_rows = new_rows[keep:]
    screen.history = screen.history._replace(
        top=deque((as_row(r) for r in new_rows[:keep]),
                  maxlen=screen.history.top.maxlen),
        bottom=deque(
            (as_row(r)
             for row in screen.history.bottom
             for r in _reflow_row([row[x] for x in range(old_cols)],
                                  new_cols)[0]),
            maxlen=screen.history.bottom.maxlen))
    for y in range(new_lines):
        screen.buffer[y] = as_row(buf_rows[y]) if y < len(buf_rows) \
            else as_row(())

    # -- cursor + geometry ------------------------------------------------
    if hit is not None:
        cy, cx = hit
        screen.cursor.y = max(0, min(cy - keep, new_lines - 1))
        screen.cursor.x = max(0, min(cx, new_cols - 1))
    else:
        screen.cursor.y = max(0, min(screen.cursor.y, new_lines - 1))
        screen.cursor.x = max(0, min(screen.cursor.x, new_cols - 1))
    screen.lines, screen.columns = new_lines, new_cols
    screen.set_margins()
    screen.dirty.update(range(new_lines))


class Session:
    """A shell running on a pseudo-terminal with a pyte screen model."""

    def __init__(self, shell=None, cols=DEFAULT_COLS, rows=DEFAULT_ROWS):
        self.shell = shell or os.environ.get("SHELL") or "/bin/sh"
        self.cols, self.rows = cols, rows
        self.screen = TolerantScreen(cols, rows, history=SCROLLBACK)
        # Answer terminal queries (cursor position ESC[6n, device status,
        # device attributes) like a real terminal: pyte builds the response
        # and hands it to write_process_input, which we route back to the
        # child's stdin via the PTY master.
        self.screen.write_process_input = self._send_response
        self.stream = pyte.ByteStream(self.screen)
        self.master_fd = -1
        self.child_pid = -1
        self._warned = False

    # -- lifecycle ----------------------------------------------------------

    def spawn(self):
        """Fork the shell onto a new pseudo-terminal. Call once."""
        pid, fd = pty.fork()
        if pid == 0:
            # Child: stdin/stdout/stderr are already attached to the PTY
            # slave and we are a session leader with it as controlling tty.
            env = os.environ.copy()
            env["TERM"] = CHILD_TERM
            try:
                os.execvpe(self.shell, [os.path.basename(self.shell)], env)
            except OSError as exc:
                os.write(2, f"singularitty: cannot start {self.shell}: {exc}\r\n".encode())
                os._exit(127)
        self.child_pid = pid
        self.master_fd = fd
        # Give the shell the right size from the very start.
        fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize(self.rows, self.cols))

    def read(self, size=65536):
        """Read shell output; raises OSError when the child is gone."""
        return os.read(self.master_fd, size)

    def write_input(self, data: bytes):
        """Write keystroke bytes to the shell's PTY."""
        os.write(self.master_fd, data)

    def _send_response(self, data: str):
        """Send a pyte-generated terminal response to the child process.

        Wired as ``screen.write_process_input``. pyte calls this with the
        reply to a terminal query (e.g. ``ESC[6n`` cursor-position report);
        writing it to the PTY master delivers it to the shell's stdin, the
        same way a real terminal emulator answers.
        """
        if self.master_fd >= 0:
            try:
                os.write(self.master_fd, data.encode("utf-8"))
            except OSError:
                pass

    def feed(self, data: bytes):
        """Parse shell output into the screen model.

        Data pyte cannot parse must not kill the session. pyte
        re-initializes its parser after such errors (see DESIGN_NOTES.md,
        P2), so feeding can simply continue.
        """
        try:
            self.stream.feed(data)
        except Exception as exc:
            self._warn(f"ignored unparseable terminal data: {exc!r}")

    def resize(self, rows: int, cols: int) -> bool:
        """Resize the screen model and the PTY. Returns True if changed.

        The kernel sends SIGWINCH to the shell's foreground process group
        when the master's window size is set; the child never gets a
        signal from us directly.
        """
        if rows <= 0 or cols <= 0 or (rows, cols) == (self.rows, self.cols):
            return False
        self.rows, self.cols = rows, cols
        self.screen.resize(rows, cols)
        try:
            fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, winsize(rows, cols))
        except OSError:
            pass
        return True

    def close(self):
        """Close the PTY and reap the child. Idempotent."""
        if self.master_fd >= 0:
            try:
                os.close(self.master_fd)
            except OSError:
                pass
            self.master_fd = -1
        if self.child_pid > 0:
            try:
                os.waitpid(self.child_pid, 0)
            except (ChildProcessError, InterruptedError):
                pass
            self.child_pid = -1

    def _warn(self, message: str):
        # Report the first parse failure only, so a flood of odd data
        # cannot fill the screen (or the log) with warnings.
        if not self._warned:
            self._warned = True
            try:
                os.write(2, f"singularitty: warning: {message}\r\n".encode())
            except OSError:
                pass