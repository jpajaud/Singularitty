#!/usr/bin/env python3
"""Offscreen smoke test for the GUI frontend (no display needed).

Drives a real Session + TerminalWidget through Qt's event loop with
QT_QPA_PLATFORM=offscreen: shell startup, typed command execution,
scrollback wheel paging (including the animation freeze/purge
contract), window resize (propagation, reflow, animation rescale),
and child exit.
Painting runs offscreen (raster); the painter's color/key logic is
covered by test_units.py instead.

Run: .venv/bin/python gui_smoke_test.py
"""

import os
import re
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QKeyEvent, QWheelEvent
from PySide6.QtWidgets import QApplication

import collapse
from core import Session
from gui import TerminalWidget, is_blank_row
from palette import load_default_palette
from pyte.screens import Char

TIMEOUT = 15

# Truecolor foregrounds the animation paints are "rrggbb" hex (intro's
# hex_color); used to spot animation cells left behind in scrollback.
HEX_FG = re.compile(r"[0-9a-f]{6}")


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


def wheel(widget, app, notches):
    """Send `notches` wheel notches to the widget (positive = up/older).

    One notch is 120 units of angleDelta, like a real mouse wheel; the
    widget accumulates them fractionally into whole scrollback rows.
    """
    for _ in range(abs(notches)):
        QApplication.sendEvent(widget, QWheelEvent(
            QPointF(0, 0), QPointF(0, 0), QPoint(0, 0),
            QPoint(0, 120 if notches > 0 else -120),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase, False))
        app.processEvents()
    time.sleep(0.05)
    app.processEvents()


def at_bottom(screen):
    """True while the history view is at the live (bottom) page."""
    h = screen.history
    return h.position == h.size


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

        # --- scrollback: wheel scroll pages through pyte's history ---
        session.write_input(b"for i in $(seq 1 60); do echo LINE-$i; done\r")
        wait_for(app, session, "LINE-60")
        pump(app, 0.3)
        wheel(widget, app, 3)              # 3 notches up
        assert not at_bottom(session.screen), "wheel up did not page back"
        assert "LINE-60" not in "".join(session.screen.display), \
            "view did not move into history"
        wheel(widget, app, -3)             # and back down again
        assert at_bottom(session.screen), "wheel down did not return"
        # Any new output snaps the view back, even mid-scroll.
        wheel(widget, app, 2)
        assert not at_bottom(session.screen)
        session.write_input(b"echo snapback\r")
        wait_for(app, session, "snapback")
        assert at_bottom(session.screen), "output did not snap to bottom"
        print("ok    wheel scroll pages through scrollback and snaps back")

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

        # --- the animation freezes while the history view is active ---
        session.write_input(b"for i in $(seq 1 10); do echo FILL-$i; done\r")
        wait_for(app, session, "FILL-10")
        pump(app, 0.3)
        anim = widget._animation
        assert anim is not None and anim.active, "collapse died too early"
        wheel(widget, app, 3)              # scroll back: frames must freeze
        pump(app, 0.4)
        assert not at_bottom(session.screen)
        assert widget._animation is anim and anim.active, \
            "animation did not survive a scroll-back"
        session.write_input(b"\n")         # output snaps back; it resumes
        pump(app, 0.3)
        assert at_bottom(session.screen)
        assert widget._animation is anim and anim.active, \
            "animation did not resume after snapping back"
        print("ok    animation freezes while scrolled back, resumes after")

        # --- scrolling the animation fully out purges its rows ---
        session.write_input(b"for i in $(seq 1 20); do echo GONE-$i; done\r")
        wait_for(app, session, "GONE-20")
        pump(app, 0.5)
        assert widget._animation is None, "animation should have stopped"
        # Animation cells carry truecolor hex foregrounds (intro's
        # hex_color); none may be left in the scrollback -- only the
        # terminal's real (named/default) colors survive the purge.
        for row in session.screen.history.top:
            for x in range(session.cols):
                fg = row[x].fg
                assert not HEX_FG.fullmatch(fg), \
                    f"animation row left in scrollback: {fg!r}"
        print("ok    scrolled-out animation purges its rows from history")

        # --- leading blank rows are trimmed before paging up can
        # reveal them (the letterbox artifact the purge leaves behind)
        blank = {x: Char(" ") for x in range(session.cols)}
        session.screen.history.top.extendleft([blank, blank])
        wheel(widget, app, 1)
        assert not is_blank_row(session.screen,
                                session.screen.history.top[0]), \
            "blank rows left at the head of the scrollback"
        print("ok    leading blank rows trimmed on wheel-up")

        # --- resize reflows: a line soft-wrapped at 80 columns re-joins
        # into one row when the window widens (the commit is debounced,
        # so pump past RESIZE_SETTLE_MS before asserting)
        session.write_input(b"printf 'A%.0s' $(seq 1 150); echo\r")
        wait_for(app, session, "AAAA")
        pump(app, 0.3)
        widget.resize(100 * widget._cell_w, 24 * widget._cell_h)
        pump(app, 0.5)
        assert (session.rows, session.cols) == (24, 100), \
            f"widened resize gave {session.rows}x{session.cols}"
        row_texts = ["".join(session.screen.buffer[y][x].data
                             for x in range(session.cols))
                     for y in range(session.rows)]
        assert any(t.count("A") == 100 for t in row_texts), \
            "widened window did not re-join the wrapped line"
        print("ok    widening re-joins soft-wrapped lines (reflow)")

        widget.resize(40 * widget._cell_w, 10 * widget._cell_h)
        pump(app, 0.3)
        assert (session.rows, session.cols) == (10, 40), \
            f"resize gave {session.rows}x{session.cols}"
        print("ok    window resize propagates to session")

        # --- a running animation survives a resize: frozen during the
        # drag (nothing committed mid-gesture), one clean rescale at
        # commit, still animating afterwards
        widget.start_intro()
        anim = widget._animation
        assert anim is not None and anim.active, "intro did not start"
        frame_before = anim._scene.frame
        widget.resize(60 * widget._cell_w, 20 * widget._cell_h)
        pump(app, 0.1)                    # shorter than the debounce
        assert (session.rows, session.cols) == (10, 40), \
            "resize committed mid-drag"
        assert widget._animation is anim and anim.active, \
            "animation died during the drag"
        pump(app, 0.5)                    # past the debounce
        assert (session.rows, session.cols) == (20, 60), \
            f"resized gave {session.rows}x{session.cols}"
        assert widget._animation is anim and anim.active, \
            "animation did not survive the resize"
        assert anim._scene.frame >= frame_before, "simulation restarted"
        pump(app, 0.3)
        assert widget._animation is anim and anim.active, \
            "animation died after rescaling"
        print("ok    running animation rescales across a resize")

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