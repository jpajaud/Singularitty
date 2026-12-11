#!/usr/bin/env python3
"""Singularitty - a minimal terminal emulator (TUI frontend).

Runs an interactive shell inside this terminal window. The session
machinery (PTY, screen model) lives in core.py; color rendering lives in
render_ansi.py. This frontend owns raw-mode stdin, the select loop, and
SIGWINCH handling for the host terminal.

Usage:
    python term.py [shell]

The shell defaults to $SHELL, falling back to /bin/sh. (The black hole
animation is a GUI-frontend feature; this minimal frontend has no intro.)

Notes:
    * POSIX only (uses pty/termios/fcntl).
    * Rendering is a simple full repaint of the emulated screen; programs
      that flood the output (e.g. `yes`) will repaint every chunk.
    * Scrollback lines are kept by pyte.HistoryScreen but there is no
      keybinding to page through them yet.
"""

import fcntl
import os
import select
import signal
import struct
import sys
import termios
import tty

from core import DEFAULT_COLS, DEFAULT_ROWS, Session
from render_ansi import frame_to_ansi


class Terminal:
    def __init__(self, shell):
        cols, rows = self._query_size()
        self.session = Session(shell, cols=cols, rows=rows)
        self._last_frame = None
        # Self-pipe: the SIGWINCH handler pokes it so the resize is applied
        # from the main loop instead of inside the signal handler
        # (see DESIGN_NOTES.md, P5).
        self._wakeup_r, self._wakeup_w = os.pipe()
        os.set_blocking(self._wakeup_r, False)
        os.set_blocking(self._wakeup_w, False)

    # -- setup ----------------------------------------------------------

    @staticmethod
    def _host_size():
        """Return ``(rows, cols)`` of the host terminal, or None."""
        try:
            packed = fcntl.ioctl(sys.stdout, termios.TIOCGWINSZ, b"\0" * 8)
            rows, cols = struct.unpack("HHHH", packed)[:2]
            if rows > 0 and cols > 0:
                return rows, cols
        except (OSError, ValueError):
            pass
        return None

    @staticmethod
    def _query_size():
        """Return ``(cols, rows)`` of the host terminal, or sane defaults."""
        size = Terminal._host_size()
        if size is None:
            return DEFAULT_COLS, DEFAULT_ROWS
        rows, cols = size
        return cols, rows

    # -- main loop --------------------------------------------------------

    def run(self):
        self.session.spawn()
        try:
            old_attrs = termios.tcgetattr(sys.stdin)
            tty.setraw(sys.stdin)
        except termios.error:
            old_attrs = None  # stdin is not a terminal; keep cooked mode
        signal.signal(signal.SIGWINCH, self._on_winch)
        try:
            # Title the host terminal, then clear it. (The inner shell
            # will set its own title moments later, as terminals do.)
            self._write("\x1b]0;Singularitty\x07\x1b[2J\x1b[H")
            self._loop()
        finally:
            if old_attrs is not None:
                termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old_attrs)
            self._cleanup()

    def _loop(self):
        session = self.session
        stdin_fd = sys.stdin.fileno()
        fds = [session.master_fd, stdin_fd, self._wakeup_r]
        while True:
            try:
                ready, _, _ = select.select(fds, [], [])
            except InterruptedError:
                continue
            if self._wakeup_r in ready:
                os.read(self._wakeup_r, 4096)  # drain the poke
                self._apply_resize()
            if session.master_fd in ready:
                try:
                    data = session.read()
                except OSError:
                    break  # child exited (EIO on Linux)
                if not data:
                    break  # EOF: shell exited
                session.feed(data)
                self.render()
            if stdin_fd in ready:
                try:
                    data = os.read(stdin_fd, 4096)
                except OSError:
                    break
                if not data:
                    break  # stdin closed
                session.write_input(data)

    # -- resize -----------------------------------------------------------

    def _on_winch(self, signum, frame):
        try:
            os.write(self._wakeup_w, b"*")
        except OSError:
            pass

    def _apply_resize(self):
        size = self._host_size()
        if size is None:
            return
        rows, cols = size
        if self.session.resize(rows, cols):
            self._last_frame = None  # force a full redraw
            self.render()

    # -- rendering ----------------------------------------------------------

    def render(self):
        frame = frame_to_ansi(self.session.screen)
        if frame == self._last_frame:
            return
        self._last_frame = frame
        self._write(frame)

    def _write(self, text: str):
        data = text.encode("utf-8", "replace")
        while data:
            try:
                written = os.write(sys.stdout.fileno(), data)
            except OSError:
                return
            data = data[written:]

    # -- teardown ----------------------------------------------------------

    def _cleanup(self):
        signal.signal(signal.SIGWINCH, signal.SIG_DFL)
        for fd in (self._wakeup_r, self._wakeup_w):
            try:
                os.close(fd)
            except OSError:
                pass
        self.session.close()
        # Leave the host terminal clean: reset attributes, show cursor,
        # clear the emulated screen.
        self._write("\x1b[m\x1b[?25h\x1b[2J\x1b[H")


def main():
    shell = sys.argv[1] if len(sys.argv) > 1 else (os.environ.get("SHELL") or "/bin/sh")
    Terminal(shell).run()


if __name__ == "__main__":
    main()