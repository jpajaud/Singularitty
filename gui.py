#!/usr/bin/env python3
"""Singularitty - windowed terminal emulator frontend (PySide6).

Opens a real window containing the terminal instead of taking over your
existing terminal session. The session machinery lives in core.py;
colors come from palette.py (the bundled "Accretion" ember palette by
default); key translation lives in keys.py.

Usage:
    python gui.py [shell] [--colorscheme FILE] [--no-intro]

On startup the black hole animation (intro.py) settles into the top of
the terminal and keeps playing while it is in view; the prompt appears
at the bottom of the screen immediately. --no-intro disables it.

Typing ``clear`` collapses the screen into the black hole (collapse.py):
every line -- output and prompt alike -- is captured when Enter is
pressed and fed to the simulation as it erases, so the text appears to
break loose and settle into a rotating accretion disk. A fresh prompt
line is always created at the very bottom, so the terminal stays usable
throughout; the disk persists until it scrolls out of the window.

Works on X11 and Wayland (target: KDE Plasma). For headless logic
tests: QT_QPA_PLATFORM=offscreen.

Notes:
    * Full repaint per output chunk; pyte tracks dirty lines
      (screen.dirty) if this ever needs optimizing.
    * Scrollback (pyte HistoryScreen, 1000 lines) is navigable with the
      mouse wheel / touchpad scroll (``wheelEvent``); paging up trims
      leading blank rows (``trim_blank_history``) so the top of the
      scrollback shows real content, the view snaps back to the live
      screen on any new output, and the animations freeze while the
      history view is active (they purge their own rows from the
      scrollback once they stop -- see intro.ScreenAnimation).
    * Window resizes are debounced (``RESIZE_SETTLE_MS``): the grid is
      rebuilt once the drag settles, re-wrapping text to the new width
      (``core.reflow`` -- wrapped lines re-join when widening, re-wrap
      instead of clipping when narrowing; the alternate screen is never
      reflowed). A running animation freezes during the drag and is
      rescaled onto the new geometry at commit, so the black hole
      survives resizes without restarting.
    * The cursor is a steady block; blink is not rendered.
    * Bold follows the Konsole convention: intense palette variants
      (see palette.py), not a bold font weight.
"""

import sys
import time

from PySide6.QtCore import Qt, QSocketNotifier, QTimer, Signal
from PySide6.QtGui import (QColor, QFont, QFontDatabase, QFontMetrics,
                           QPainter, QPen)
from PySide6.QtWidgets import QApplication, QWidget

import intro
from attrs import resolve
from collapse import CollapseAnimation, LineTracker, capture_screen_text
from core import DEFAULT_COLS, DEFAULT_ROWS, Session, reflow
from keys import encode_key, modifier_flags
from palette import load_colorscheme, load_default_palette

APP_NAME = "Singularitty"

# `clear` collapse arming: the keystroke tracker arms a collapse on
# Enter-with-`clear`; the shell's full-screen erase must arrive within
# this window to consume it (a stale arm is ignored). The re-park window
# covers `clear` variants that home the cursor after the erase.
ARM_TIMEOUT = 2.0
REPOSITION_WINDOW = 0.5
# pyte stores private modes shifted left by 5 bits (see pyte.modes);
# ?1049h is the alternate screen vim/less switch to -- never a shell
# `clear`, so erases taken there never arm a collapse.
ALT_SCREEN_MODE = 1049 << 5
# DECAWM (autowrap), same encoding: without it nothing soft-wraps, so a
# width change must not reflow (every full row would look "wrapped").
DECAWM_MODE = 7 << 5

# Resize debounce: the window resize is committed this long after the
# last resizeEvent. Reflow infers wrap points and a plain pyte resize
# would clip content a shrink could have re-wrapped, so the grid is
# only rebuilt once per drag gesture, never per pixel.
RESIZE_SETTLE_MS = 150

FONT_CANDIDATES = ("DejaVu Sans Mono", "Liberation Mono", "Noto Sans Mono",
                   "Hack", "Nimbus Mono PS", "monospace")
FONT_SIZE = 11

# Scrollback paging: pyte's prev_page()/next_page() move
# ceil(lines * ratio) rows per call; retune the default 0.5 ratio (a
# half-screen jump) to a few rows per wheel notch so mouse/touchpad
# scrolling feels like a real terminal.
WHEEL_LINES_PER_NOTCH = 3


def is_blank_row(screen, row):
    """True when every cell of a buffer/history row is visually empty.

    A space carrying a non-default fg/bg still paints (a colored block),
    so only plain default spaces (and wide-char stubs) count as blank.
    """
    return all(row[x].data in (" ", "")
               and row[x].fg == "default" and row[x].bg == "default"
               for x in range(screen.columns))


def trim_blank_history(screen):
    """Drop leading (oldest) blank rows from the scrollback.

    When a stopped animation purges its own rows (intro.py), the screen
    rows it never owned -- the reserved band below it, blank early in a
    session -- scroll into the scrollback right behind them and surface
    as a block of blank space above the first real line when scrolling
    up. Those blanks are dead space: they are the oldest entries, so
    they are trimmed before paging up can reveal them. Real content is
    never touched (the trim stops at the first non-blank row).
    """
    top = screen.history.top
    while top and is_blank_row(screen, top[0]):
        top.popleft()


def pick_font():
    """First available monospace family from the candidate list."""
    families = set(QFontDatabase.families())
    for name in FONT_CANDIDATES:
        if name in families:
            return QFont(name, FONT_SIZE)
    font = QFont()
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setPointSize(FONT_SIZE)
    return font


class TerminalWidget(QWidget):
    """Paints a pyte screen and forwards keystrokes to a Session."""

    child_exited = Signal()

    def __init__(self, session, palette, parent=None):
        super().__init__(parent)
        self.session = session
        self.palette = palette
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setContentsMargins(0, 0, 0, 0)
        self.setFont(pick_font())
        fm = QFontMetrics(self.font())
        self._cell_w = max(1, fm.horizontalAdvance("M"))
        self._cell_h = max(1, fm.height())
        self._ascent = fm.ascent()
        self._font_variants = {}
        self._notifier = QSocketNotifier(
            session.master_fd, QSocketNotifier.Type.Read, self)
        self._notifier.activated.connect(self._on_readable)
        self._title_timer = QTimer(self)
        self._title_timer.setInterval(500)
        self._title_timer.timeout.connect(self._sync_title)
        self._title_timer.start()
        # Animation state: the startup intro and the `clear` collapse
        # share one timer; whichever animation is current gets ticked.
        self._tracker = LineTracker()
        self._pending_collapse = None   # (lines, armed_at): Enter -> erase
        self._animation = None          # current intro/collapse animation
        self._reposition_until = 0.0
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(int(1000 / intro.DEFAULT_FPS))
        self._anim_timer.timeout.connect(self._anim_tick)
        # Resize debounce timer: resizeEvent only freezes the animation
        # and repaints the old grid; _commit_resize applies the new
        # geometry (reflow + Session.resize + animation rescale) once
        # the drag settles.
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(RESIZE_SETTLE_MS)
        self._resize_timer.timeout.connect(self._commit_resize)
        session.screen.erase_hook = self._on_screen_erase
        self._retune_paging()
        self._scroll_accum = 0.0   # fractional wheel rows, see wheelEvent

    def _retune_paging(self):
        """Make one prev_page()/next_page() call move WHEEL_LINES_PER_NOTCH.

        pyte pages by ``ceil(lines * ratio)`` rows, so the ratio is kept
        as a fraction of the current height: a wheel notch is the same
        number of rows at any window size.
        """
        screen = self.session.screen
        screen.history = screen.history._replace(
            ratio=WHEEL_LINES_PER_NOTCH / screen.lines)

    # -- font helpers -------------------------------------------------------

    def _font_for(self, bold, italics):
        key = (bold, italics)
        font = self._font_variants.get(key)
        if font is None:
            font = QFont(self.font())
            font.setBold(bold)
            font.setItalic(italics)
            self._font_variants[key] = font
        return font

    # -- I/O ------------------------------------------------------------------

    def _on_readable(self):
        try:
            data = self.session.read()
        except OSError:
            data = b""
        if not data:
            self._notifier.setEnabled(False)
            self.child_exited.emit()
            return
        self.session.feed(data)
        self.update()

    def keyPressEvent(self, event):
        data = encode_key(event)
        if data is not None:
            ctrl, alt, _shift, meta = modifier_flags(event)
            if self._tracker.feed(
                    event.key(), event.text(),
                    ctrl=ctrl, alt=alt, meta=meta):
                # Enter completed the command `clear`: capture the screen
                # now -- before the shell's echo, scroll and erase touch
                # it -- and arm the collapse. The erase hook starts it.
                self._pending_collapse = (
                    capture_screen_text(self.session.screen),
                    time.perf_counter())
            self.session.write_input(data)
            event.accept()
        else:
            super().keyPressEvent(event)

    def wheelEvent(self, event):
        """Scrollback: mouse wheel / touchpad scroll pages through history.

        Wheel up (positive delta) shows older lines via pyte's
        ``prev_page()``, wheel down returns toward the live screen with
        ``next_page()``. Deltas accumulate fractionally -- a mouse sends
        one 120-unit notch, a touchpad a stream of small increments --
        so slow drags scroll smoothly instead of in jumps. Paging up
        first trims leading blank rows from the scrollback
        (``trim_blank_history``). The view snaps back to the live bottom
        on any new shell output (pyte's ``before_event``), and the
        animations freeze while the history view is active (see
        ``_anim_tick``).
        """
        self._scroll_accum += (event.angleDelta().y() / 120.0
                               * WHEEL_LINES_PER_NOTCH)
        rows = int(self._scroll_accum)
        if rows:
            self._scroll_accum -= rows
            screen = self.session.screen
            if rows > 0:
                trim_blank_history(screen)
                for _ in range(rows):
                    screen.prev_page()
            else:
                for _ in range(-rows):
                    screen.next_page()
            self.update()
        event.accept()

    # -- animation -----------------------------------------------------------

    def start_intro(self):
        """Start the startup black hole animation (called by main()).

        Paints the first frame and parks the cursor on the bottom row so
        the shell's buffered prompt lands there; the timer then keeps the
        animation ticking. The `clear` collapse replaces it later.
        """
        anim = intro.Animation(self.session.screen)
        if anim.start():
            self._animation = anim
            self._anim_timer.start()

    def _anim_tick(self):
        anim = self._animation
        if anim is None or not self.isVisible():
            return  # hidden window: don't burn CPU on frames
        history = self.session.screen.history
        if history.position < history.size:
            # The user is reading scrollback: freeze the animation --
            # ticking would repaint frames over the history rows and
            # the region-intact check would kill it for good. The view
            # returns to the bottom via wheel-down or any new output
            # (pyte's before_event), and the animation resumes.
            return
        if not anim.tick():
            self._animation = None
            self._anim_timer.stop()
        self.update()

    def _on_screen_erase(self, screen, how):
        """core erase hook: start the collapse when `clear` erases the screen.

        The keystroke tracker arms a collapse on Enter-with-``clear``;
        the shell's full-screen erase (ESC[2J / ESC[3J) consumes the arm
        and starts the animation, which parks the cursor on the bottom
        row so the shell's fresh prompt lands there. Erases from anything
        else -- vim/less on the alternate screen, a stale arm, DECCOLM's
        internal erase -- are ignored.
        """
        if how not in (2, 3):
            return
        now = time.perf_counter()
        pending = self._pending_collapse
        if pending is not None:
            self._pending_collapse = None
            lines, armed_at = pending
            if now - armed_at > ARM_TIMEOUT:
                return                  # stale arm: not this shell's clear
            if ALT_SCREEN_MODE in screen.mode:
                return                  # alternate screen: not a shell clear
            anim = CollapseAnimation(screen, lines)
            if anim.start():
                self._animation = anim
                self._reposition_until = now + REPOSITION_WINDOW
                self._anim_timer.start()
        anim = self._animation
        if (isinstance(anim, CollapseAnimation)
                and now < self._reposition_until):
            # A later erase in the same clear transaction (ESC[3J after
            # ESC[2J) wiped every row before this hook ran: re-park the
            # cursor for the fresh prompt line and repaint the frame.
            screen.cursor.x = 0
            screen.cursor.y = screen.lines - 1
            anim.repaint_current()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        screen = self.session.screen
        # Leave any history view first: pyte's resize clips buffer rows
        # from the top, which would mangle a scrollback view.
        while (screen.history.position < screen.history.size
               and screen.history.bottom):
            screen.next_page()
        # The geometry change is *not* applied here: reflow infers wrap
        # points and a plain pyte resize clips what a shrink could have
        # re-wrapped, so both wait for the drag to settle (debounced),
        # and the animations freeze meanwhile -- ticking would repaint
        # frames over rows that are about to be re-wrapped. Until then
        # the old grid keeps painting, letterboxed in the new window.
        self._anim_timer.stop()
        self._resize_timer.start()
        self.update()

    def _commit_resize(self):
        """Apply a settled window resize: reflow, resize, rescale.

        Order matters. A running animation first purges its
        old-geometry frames from the scrollback (the reflow would make
        them unidentifiable), then the screen is re-wrapped at the new
        width (reflow rebuilds scrollback + buffer; skipped on the
        alternate screen and with autowrap off, where nothing can or
        should re-wrap), then ``Session.resize`` updates the bookkeeping
        and propagates the new size to the PTY (the kernel sends
        SIGWINCH to the shell), and finally the animation is rescaled
        onto the new geometry -- after the reflow, which would otherwise
        mangle its rows -- so the black hole keeps running through
        resizes instead of stopping.
        """
        screen = self.session.screen
        cols = max(1, self.width() // self._cell_w)
        rows = max(1, self.height() // self._cell_h)
        anim = self._animation
        if anim is not None and anim.active:
            # The animation's old-geometry frames leave the scrollback
            # *before* the reflow rewrites it -- once merged into
            # re-wrapped shell text they can no longer be identified.
            anim.purge_history()
        if (cols != screen.columns
                and DECAWM_MODE in screen.mode
                and ALT_SCREEN_MODE not in screen.mode):
            reflow(screen, screen.columns, cols, rows)
        if self.session.resize(rows, cols):
            self._retune_paging()
        if anim is not None and anim.active:
            if not anim.rescale():
                # New geometry too small to host it: stop for good.
                self._animation = None
            else:
                self._anim_timer.start()
        self.update()

    def _sync_title(self):
        # The shell sets its own title via OSC sequences; keep the
        # project name visible alongside it.
        title = self.session.screen.title
        full = f"{APP_NAME} — {title}" if title else APP_NAME
        if full != self.windowTitle():
            self.setWindowTitle(full)

    def closeEvent(self, event):
        self._notifier.setEnabled(False)
        self._title_timer.stop()
        self._anim_timer.stop()
        self._resize_timer.stop()
        super().closeEvent(event)

    # -- painting ---------------------------------------------------------------

    def paintEvent(self, _event):
        painter = QPainter(self)
        screen = self.session.screen
        painter.fillRect(self.rect(), QColor(*self.palette.background))
        for y in range(screen.lines):
            top = y * self._cell_h
            if top >= self.height():
                break
            self._paint_row(painter, screen, y, top)
        self._paint_cursor(painter, screen)

    def _paint_row(self, painter, screen, y, top):
        row = screen.buffer[y]
        columns = screen.columns
        x = 0
        while x < columns:
            attrs = resolve(row[x])
            x2 = x + 1
            while x2 < columns and resolve(row[x2]) == attrs:
                x2 += 1
            self._paint_run(painter, row, top, attrs, x, x2)
            x = x2

    def _paint_run(self, painter, row, top, attrs, x0, x1):
        fg, bg, bold, italics, underscore, strikethrough, _blink = attrs
        palette = self.palette
        # Background (skip when it matches the widget's base fill).
        bg_rgb = palette.resolve_rgb(bg, is_background=True)
        if bg_rgb != palette.background:
            painter.fillRect(x0 * self._cell_w, top,
                             (x1 - x0) * self._cell_w, self._cell_h,
                             QColor(*bg_rgb))
        # Text, one cell at a time so mixed-width glyphs stay aligned.
        fg_rgb = palette.resolve_rgb(fg, bold=bold)
        painter.setFont(self._font_for(bold, italics))
        painter.setPen(QColor(*fg_rgb))
        for cx in range(x0, x1):
            data = row[cx].data
            if data and data != " ":
                painter.drawText(cx * self._cell_w, top + self._ascent, data)
        # Decorations.
        if underscore or strikethrough:
            painter.setPen(QPen(QColor(*fg_rgb)))
            if underscore:
                ly = top + self._cell_h - 1
                painter.drawLine(x0 * self._cell_w, ly, x1 * self._cell_w, ly)
            if strikethrough:
                ly = top + self._cell_h // 2
                painter.drawLine(x0 * self._cell_w, ly, x1 * self._cell_w, ly)

    def _paint_cursor(self, painter, screen):
        cursor = screen.cursor
        if cursor.hidden:
            return
        if not (0 <= cursor.x < screen.columns
                and 0 <= cursor.y < screen.lines):
            return
        attrs = resolve(cursor.attrs)
        fg, bg, bold, italics = attrs[0], attrs[1], attrs[2], attrs[3]
        left = cursor.x * self._cell_w
        top = cursor.y * self._cell_h
        painter.fillRect(left, top, self._cell_w, self._cell_h,
                         QColor(*self.palette.resolve_rgb(fg, bold=bold)))
        data = screen.buffer[cursor.y][cursor.x].data
        if data and data != " ":
            painter.setFont(self._font_for(bold, italics))
            painter.setPen(
                QColor(*self.palette.resolve_rgb(bg, is_background=True)))
            painter.drawText(left, top + self._ascent, data)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    shell = None
    colorscheme = None
    intro_enabled = True
    i = 0
    while i < len(argv):
        if argv[i] == "--colorscheme" and i + 1 < len(argv):
            colorscheme = argv[i + 1]
            i += 2
        elif argv[i] == "--no-intro":
            intro_enabled = False
            i += 1
        else:
            shell = argv[i]
            i += 1

    palette = (load_colorscheme(colorscheme) if colorscheme
               else load_default_palette())

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setDesktopFileName("singularitty")

    session = Session(shell)  # shell=None -> $SHELL -> /bin/sh
    session.spawn()
    widget = TerminalWidget(session, palette)
    widget.resize(DEFAULT_COLS * widget._cell_w,
                  DEFAULT_ROWS * widget._cell_h)
    widget.setWindowTitle(APP_NAME)
    widget.child_exited.connect(widget.close)
    app.aboutToQuit.connect(session.close)
    widget.show()
    widget.setFocus()
    if intro_enabled:
        # Persistent animation: paint the first frame now (with the cursor
        # parked on the bottom row so the shell's buffered prompt lands
        # there), then keep ticking from the widget's timer. Shell output
        # flows from the start — the animation and the shell occupy
        # disjoint rows. Typing `clear` later swaps in the collapse.
        widget.start_intro()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()