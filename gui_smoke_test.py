#!/usr/bin/env python3
"""Offscreen smoke test for the GUI frontend (no display needed).

Drives a real Session + TerminalWidget through Qt's event loop with
QT_QPA_PLATFORM=offscreen: shell startup, typed command execution,
window resize, and child exit. Painting runs offscreen (raster); the
painter's color/key logic is covered by test_units.py instead.

Run: .venv/bin/python gui_smoke_test.py
"""

import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

import collapse
from core import Session
from gui import TerminalWidget
from palette import load_default_palette

TIMEOUT = 15


def pump(app, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.02)


def type_keys(widget, app, s):
    """Send printable characters + Enter as real key events to the widget.

    The collapse trigger lives in the widget's key handling (the line
    tracker), so the test must type through the widget, not the session.
    Events are pumped between characters so readline's echoes land before
    the snapshot is taken (as with human typing speed).
    """
    for ch in s:
        QApplication.sendEvent(
            widget, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A,
                              Qt.KeyboardModifier.NoModifier, ch))
        app.processEvents()
        time.sleep(0.01)
    QApplication.sendEvent(
        widget, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return,
                          Qt.KeyboardModifier.NoModifier, "\r"))


def wait_idle(app, session, quiet=0.6, timeout=TIMEOUT):
    """Wait until the shell stops changing the screen (prompt is up).

    Input typed while bash is still starting is discarded by readline's
    typeahead flush (DESIGN_NOTES.md, P3), so tests must wait.
    """
    last = None
    last_change = time.monotonic()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        snap = tuple(session.screen.display)
        if snap != last:
            last = snap
            last_change = time.monotonic()
        elif snap and time.monotonic() - last_change >= quiet:
            return
        time.sleep(0.02)
    raise AssertionError("shell never went idle")


def wait_for(app, session, needle, timeout=TIMEOUT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if any(needle in line for line in session.screen.display):
            return
        time.sleep(0.02)
    raise AssertionError(f"timeout waiting for {needle!r} in screen")


def main():
    app = QApplication(sys.argv)
    session = Session("/bin/bash")
    session.spawn()
    widget = TerminalWidget(session, load_default_palette())
    widget.resize(80 * widget._cell_w, 24 * widget._cell_h)
    widget.show()

    exited = []
    widget.child_exited.connect(lambda: exited.append(True))

    try:
        wait_idle(app, session)
        session.write_input(b"echo guimark | tr a-z A-Z\r")
        wait_for(app, session, "GUIMARK")
        print("ok    typed command executes and renders")

        # --- `clear` collapse: type it through the widget, the erase
        # hook starts the animation, the fresh prompt lands on the bottom
        # row, and the animation paints above it.
        type_keys(widget, app, "clear")
        anim = None
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            app.processEvents()
            a = widget._animation
            if isinstance(a, collapse.CollapseAnimation) and a.active:
                anim = a
                break
            time.sleep(0.02)
        assert anim is not None, "collapse animation never started"
        bottom = ""
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            app.processEvents()
            bottom = "".join(
                session.screen.buffer[session.rows - 1][x].data
                for x in range(session.cols))
            if "$" in bottom or "#" in bottom:
                break
            time.sleep(0.02)
        assert "$" in bottom or "#" in bottom, \
            f"no prompt on the bottom row: {bottom!r}"
        assert session.screen.cursor.y == session.rows - 1, \
            f"cursor not on the bottom row: {session.screen.cursor.y}"
        pump(app, 0.5)
        painted = sum(
            1 for y in range(session.rows - 1) for x in range(session.cols)
            if session.screen.buffer[y][x].fg != "default")
        assert painted > 100, f"collapse region not painted ({painted} cells)"
        print("ok    clear collapses the screen; prompt stays at the bottom")

        widget.resize(40 * widget._cell_w, 10 * widget._cell_h)
        pump(app, 0.3)
        assert (session.rows, session.cols) == (10, 40), \
            f"resize gave {session.rows}x{session.cols}"
        print("ok    window resize propagates to session")

        session.write_input(b"exit\r")
        deadline = time.monotonic() + 5
        while not exited and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.02)
        assert exited, "child_exited signal not emitted"
        print("ok    child exit emits child_exited")
    finally:
        widget.close()
        session.close()
        app.quit()
    print("\nGUI smoke: all passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())