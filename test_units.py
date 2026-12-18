#!/usr/bin/env python3
"""Unit tests for the rendering pipeline, key encoding, palettes, and intro.

No PTY and no display needed (QKeyEvent objects are pure value types).

Run: .venv/bin/python test_units.py   (or -m unittest test_units -v)
"""

import os
import tempfile
import unittest

import numpy as np
import pyte
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from pyte.screens import Char

import blackhole
import collapse
import gui
import intro
from attrs import color_index, parse_hex, resolve
from core import TolerantScreen, reflow
from keys import encode_key
from palette import load_colorscheme, load_default_palette
from render_ansi import frame_to_ansi


def render(feed, cols=20, lines=4):
    """Feed bytes into a fresh screen and return the rendered ANSI frame."""
    screen = pyte.Screen(cols, lines)
    stream = pyte.ByteStream(screen)
    if isinstance(feed, (bytes, str)):
        feed = [feed]
    for chunk in feed:
        stream.feed(chunk.encode("utf-8") if isinstance(chunk, str) else chunk)
    return frame_to_ansi(screen)


def _row_text(screen, row):
    """A buffer/history row as right-stripped plain text."""
    return "".join(row[x].data for x in range(screen.columns)).rstrip()


class AttrsTests(unittest.TestCase):
    def test_parse_hex(self):
        self.assertEqual(parse_hex("ff8800"), (255, 136, 0))
        self.assertIsNone(parse_hex("default"))
        self.assertIsNone(parse_hex("red"))
        self.assertIsNone(parse_hex("fff"))
        self.assertIsNone(parse_hex("FF8800"))  # pyte emits lowercase only

    def test_color_index(self):
        self.assertEqual(color_index("green"), 2)
        self.assertEqual(color_index("brightblue"), 12)
        self.assertIsNone(color_index("default"))
        self.assertIsNone(color_index("ff0000"))

    def test_resolve_applies_reverse(self):
        char = Char("x", fg="red", bg="default", reverse=True)
        fg, bg, *_ = resolve(char)
        self.assertEqual((fg, bg), ("default", "red"))

    def test_resolve_passthrough(self):
        char = Char("x", fg="green", bg="black", bold=True)
        self.assertEqual(
            resolve(char),
            ("green", "black", True, False, False, False, False))


class FrameTests(unittest.TestCase):
    def test_structure(self):
        frame = render(b"hi")
        self.assertTrue(frame.startswith("\x1b[0m\x1b[H"))
        self.assertIn("hi", frame)
        self.assertIn("\x1b[K", frame)
        self.assertTrue(frame.endswith("\x1b[1;3H"))  # cursor after "hi"

    def test_plain_run_is_full_reset(self):
        frame = render(b"hi")
        self.assertIn("\x1b[0mhi", frame)

    def test_red_foreground(self):
        frame = render(b"\x1b[31mRED\x1b[0m")
        self.assertIn("\x1b[31;49mRED", frame)

    def test_bold_green_brightens_foreground(self):
        # Konsole/xterm convention: bold + basic color -> bright variant.
        frame = render(b"\x1b[1;32mBG\x1b[0m")
        self.assertIn("\x1b[1;92;49mBG", frame)

    def test_background_blue(self):
        frame = render(b"\x1b[44mB\x1b[0m")
        self.assertIn("\x1b[39;44mB", frame)

    def test_truecolor(self):
        frame = render(b"\x1b[38;2;10;20;30mX\x1b[0m")
        self.assertIn("\x1b[38;2;10;20;30;49mX", frame)

    def test_reverse_video_swaps_without_sgr7(self):
        frame = render(b"\x1b[7;31mR\x1b[0m")
        self.assertIn("\x1b[39;41mR", frame)

    def test_italics_flag(self):
        frame = render(b"\x1b[3mI\x1b[0m")
        self.assertIn("\x1b[3;39;49mI", frame)

    def test_256color_stored_as_hex(self):
        # pyte resolves 256-color palette entries to hex before we see them;
        # palette entry 196 is ff0000.
        frame = render(b"\x1b[38;5;196mX\x1b[0m")
        self.assertIn("\x1b[38;2;255;0;0;49mX", frame)

    def test_wide_char_stub_absorbed(self):
        # The stub cell after a wide char has empty data and identical
        # attrs, so it merges into the same run and adds no text.
        frame = render("你x".encode("utf-8"))
        self.assertIn("你x", frame)

    def test_runs_split_on_attribute_change(self):
        frame = render(b"\x1b[31mAB\x1b[32mCD\x1b[0m")
        self.assertIn("\x1b[31;49mAB", frame)
        self.assertIn("\x1b[32;49mCD", frame)

    def test_deterministic(self):
        screen = pyte.Screen(20, 4)
        stream = pyte.ByteStream(screen)
        stream.feed(b"\x1b[31mX\x1b[0mY")
        self.assertEqual(frame_to_ansi(screen), frame_to_ansi(screen))


CTRL = Qt.KeyboardModifier.ControlModifier
ALT = Qt.KeyboardModifier.AltModifier
SHIFT = Qt.KeyboardModifier.ShiftModifier
META = Qt.KeyboardModifier.MetaModifier
NONE = Qt.KeyboardModifier.NoModifier


def key_event(key, text="", mods=NONE):
    return QKeyEvent(QEvent.Type.KeyPress, key, mods, text)


class KeyEncodingTests(unittest.TestCase):
    def test_printable(self):
        self.assertEqual(encode_key(key_event(Qt.Key.Key_A, "a")), b"a")

    def test_utf8_text(self):
        self.assertEqual(encode_key(key_event(Qt.Key.Key_E, "é")),
                         "é".encode("utf-8"))

    def test_shift_text(self):
        self.assertEqual(encode_key(key_event(Qt.Key.Key_A, "A", SHIFT)), b"A")

    def test_enter(self):
        self.assertEqual(encode_key(key_event(Qt.Key.Key_Return, "\r")), b"\r")

    def test_backspace_and_ctrl_backspace(self):
        self.assertEqual(encode_key(key_event(Qt.Key.Key_Backspace)), b"\x7f")
        self.assertEqual(
            encode_key(key_event(Qt.Key.Key_Backspace, "", CTRL)), b"\x08")

    def test_tab_and_backtab(self):
        self.assertEqual(encode_key(key_event(Qt.Key.Key_Tab, "\t")), b"\t")
        self.assertEqual(
            encode_key(key_event(Qt.Key.Key_Tab, "", SHIFT)), b"\x1b[Z")

    def test_escape(self):
        self.assertEqual(encode_key(key_event(Qt.Key.Key_Escape, "\x1b")), b"\x1b")

    def test_arrows_plain_and_with_modifiers(self):
        self.assertEqual(encode_key(key_event(Qt.Key.Key_Up)), b"\x1b[A")
        self.assertEqual(encode_key(key_event(Qt.Key.Key_Left, "", CTRL)),
                         b"\x1b[1;5D")
        self.assertEqual(encode_key(key_event(Qt.Key.Key_Right, "", SHIFT)),
                         b"\x1b[1;2C")

    def test_alt_arrow_uses_modifier_param(self):
        # xterm style: Alt+Up -> CSI 1;3A, not an ESC prefix.
        self.assertEqual(encode_key(key_event(Qt.Key.Key_Up, "", ALT)),
                         b"\x1b[1;3A")

    def test_navigation_keys(self):
        self.assertEqual(encode_key(key_event(Qt.Key.Key_Home)), b"\x1b[H")
        self.assertEqual(encode_key(key_event(Qt.Key.Key_End)), b"\x1b[F")
        self.assertEqual(encode_key(key_event(Qt.Key.Key_PageUp)), b"\x1b[5~")
        self.assertEqual(encode_key(key_event(Qt.Key.Key_PageDown)), b"\x1b[6~")
        self.assertEqual(encode_key(key_event(Qt.Key.Key_Insert)), b"\x1b[2~")
        self.assertEqual(encode_key(key_event(Qt.Key.Key_Delete)), b"\x1b[3~")

    def test_function_keys(self):
        self.assertEqual(encode_key(key_event(Qt.Key.Key_F1)), b"\x1bOP")
        self.assertEqual(encode_key(key_event(Qt.Key.Key_F4)), b"\x1bOS")
        self.assertEqual(encode_key(key_event(Qt.Key.Key_F5)), b"\x1b[15~")
        self.assertEqual(encode_key(key_event(Qt.Key.Key_F12)), b"\x1b[24~")

    def test_ctrl_combos(self):
        self.assertEqual(encode_key(key_event(Qt.Key.Key_C, "", CTRL)), b"\x03")
        self.assertEqual(encode_key(key_event(Qt.Key.Key_D, "", CTRL)), b"\x04")
        self.assertEqual(encode_key(key_event(Qt.Key.Key_Space, "", CTRL)), b"\x00")
        self.assertEqual(
            encode_key(key_event(Qt.Key.Key_BracketLeft, "", CTRL)), b"\x1b")

    def test_alt_prefix_for_text_and_enter(self):
        # Qt suppresses text() under Alt; letters derive from the key code.
        self.assertEqual(encode_key(key_event(Qt.Key.Key_B, "", ALT)), b"\x1bb")
        self.assertEqual(encode_key(key_event(Qt.Key.Key_Return, "", ALT)),
                         b"\x1b\r")

    def test_keypad_enter(self):
        # The numeric-keypad Enter is Qt.Key.Enter (no Kp* enums exist
        # in PySide6 6.12).
        self.assertEqual(encode_key(key_event(Qt.Key.Key_Enter, "\r")), b"\r")

    def test_unhandled_combo_returns_none(self):
        self.assertIsNone(encode_key(key_event(Qt.Key.Key_T, "", META)))


class PaletteTests(unittest.TestCase):
    def test_default_is_accretion_palette(self):
        # "Accretion" ember theme derived from blackhole.py's COLOR_STOPS.
        p = load_default_palette()
        self.assertEqual(p.colors[0], (14, 10, 10))
        self.assertEqual(p.colors[1], (170, 50, 30))
        self.assertEqual(p.colors[2], (142, 152, 98))
        self.assertEqual(p.colors[10], (196, 208, 134))
        self.assertEqual(p.colors[15], (255, 246, 214))
        self.assertEqual(p.background, (22, 17, 17))
        self.assertEqual(p.foreground, (190, 180, 166))
        self.assertEqual(p.foreground_intense, (255, 246, 214))

    def test_resolve_default_and_bold(self):
        p = load_default_palette()
        self.assertEqual(p.resolve_rgb("default"), (190, 180, 166))
        self.assertEqual(p.resolve_rgb("default", bold=True), (255, 246, 214))
        self.assertEqual(p.resolve_rgb("default", is_background=True), (22, 17, 17))

    def test_resolve_bold_brightens_named_foreground_only(self):
        p = load_default_palette()
        self.assertEqual(p.resolve_rgb("green"), (142, 152, 98))
        self.assertEqual(p.resolve_rgb("green", bold=True), (196, 208, 134))
        self.assertEqual(
            p.resolve_rgb("green", bold=True, is_background=True), (142, 152, 98))

    def test_resolve_hex(self):
        p = load_default_palette()
        self.assertEqual(p.resolve_rgb("ff8800"), (255, 136, 0))

    def _write_scheme(self, content):
        fd, path = tempfile.mkstemp(suffix=".colorscheme")
        with os.fdopen(fd, "w") as f:
            f.write(content)
        self.addCleanup(os.unlink, path)
        return path

    def test_load_colorscheme_section_format(self):
        path = self._write_scheme(
            "[Color1]\nColor=1,2,3\n"
            "[Color1Intense]\nColor=9,9,9\n"
            "[Background]\nColor=10,10,10\n"
            "[Foreground]\nColor=20,20,20\n"
            "[General]\nDescription=Test\n")
        p = load_colorscheme(path)
        self.assertEqual(p.colors[1], (1, 2, 3))
        self.assertEqual(p.colors[9], (9, 9, 9))       # bright variant slot
        self.assertEqual(p.colors[2], (142, 152, 98))  # untouched -> default
        self.assertEqual(p.background, (10, 10, 10))
        self.assertEqual(p.foreground, (20, 20, 20))

    def test_load_colorscheme_legacy_flat_format(self):
        path = self._write_scheme(
            "[General]\nColor0=7,7,7\nColor15=1,1,1\n"
            "Background=2,2,2\nForeground=3,3,3\n")
        p = load_colorscheme(path)
        self.assertEqual(p.colors[0], (7, 7, 7))
        self.assertEqual(p.colors[15], (1, 1, 1))
        self.assertEqual(p.colors[1], (170, 50, 30))   # untouched -> default
        self.assertEqual(p.background, (2, 2, 2))
        self.assertEqual(p.foreground, (3, 3, 3))

    def test_load_colorscheme_rejects_bad_values(self):
        path = self._write_scheme("[Color0]\nColor=999,0,0\n")
        with self.assertRaises(ValueError):
            load_colorscheme(path)


class IntroTests(unittest.TestCase):
    def test_paint_frame_writes_char_and_color(self):
        screen = pyte.Screen(10, 4)
        chars = np.full((4, 10), ord("#"), dtype=np.uint8)
        cols = np.zeros((4, 10, 3), dtype=np.uint8)
        cols[:] = (255, 246, 214)
        intro.paint_frame(screen, chars, cols)
        char = screen.buffer[0][0]
        self.assertEqual(char.data, "#")
        self.assertEqual(char.fg, "fff6d6")
        self.assertEqual(char.bg, "default")

    def test_paint_frame_offset(self):
        # offset=2: buffer row 0 receives image row 2, row 1 receives row 3.
        screen = pyte.Screen(10, 4)
        chars = np.full((4, 10), ord(" "), dtype=np.uint8)
        cols = np.zeros((4, 10, 3), dtype=np.uint8)
        chars[2] = ord("@")
        cols[2] = (255, 246, 214)
        intro.paint_frame(screen, chars, cols, offset=2)
        self.assertEqual(screen.buffer[0][0].data, "@")
        self.assertEqual(screen.buffer[0][0].fg, "fff6d6")
        self.assertEqual(screen.buffer[1][0].data, " ")
        self.assertEqual(screen.buffer[1][0].fg, "000000")

    def test_paint_frame_max_rows_spares_bottom_rows(self):
        # The collapse animation uses max_rows to leave the bottom row
        # (the fresh prompt line) untouched.
        screen = pyte.Screen(10, 4)
        chars = np.full((4, 10), ord("#"), dtype=np.uint8)
        cols = np.zeros((4, 10, 3), dtype=np.uint8)
        intro.paint_frame(screen, chars, cols, max_rows=3)
        self.assertEqual(screen.buffer[2][0].data, "#")
        self.assertEqual(screen.buffer[3][0].data, " ")  # untouched default

    def _started(self, cols=20, lines=6, max_rows=2):
        """A TolerantScreen plus an Animation started on it (height 2)."""
        screen = TolerantScreen(cols, lines, history=100)
        anim = intro.Animation(screen, max_rows=max_rows)
        self.assertTrue(anim.start())
        stream = pyte.ByteStream(screen)
        return screen, anim, stream

    def test_start_paints_and_parks_cursor_at_bottom(self):
        screen, anim, _ = self._started()
        self.assertTrue(anim.active)
        # Cursor parked on the bottom row so the shell prompt lands there.
        self.assertEqual((screen.cursor.x, screen.cursor.y), (0, 5))
        # Top rows painted with truecolor animation cells.
        self.assertNotEqual(screen.buffer[0][0].fg, "default")
        self.assertEqual(screen.buffer[0][0].bg, "default")

    def test_tick_runs_while_visible_and_stops_when_scrolled_out(self):
        screen, anim, stream = self._started()
        self.assertTrue(anim.tick())          # nothing scrolled off yet
        stream.feed(b"\n")                    # one row scrolls off the top
        self.assertEqual(len(screen.history.top), 1)
        self.assertTrue(anim.tick())          # one row still in view
        stream.feed(b"\n")                    # the last row scrolls off
        self.assertFalse(anim.tick())         # out of view -> stop for good
        self.assertFalse(anim.active)
        self.assertFalse(anim.tick())         # stays stopped

    def test_tick_stops_when_region_overwritten(self):
        # A full-screen app (or any content) drawing over the animation
        # region makes the next tick yield the window to the terminal.
        _, anim, stream = self._started()
        stream.feed(b"\x1b[2J")
        self.assertFalse(anim.tick())
        self.assertFalse(anim.active)

    def test_tick_stops_on_resize(self):
        screen, anim, _ = self._started()
        screen.resize(10, 20)  # window grew; geometry changed under the frame
        self.assertFalse(anim.tick())
        self.assertFalse(anim.active)

    def test_start_refuses_tiny_screen(self):
        screen = TolerantScreen(20, 1, history=100)
        anim = intro.Animation(screen)
        self.assertFalse(anim.start())
        self.assertFalse(anim.active)
        self.assertFalse(anim.tick())

    def test_rescale_rebuilds_and_carries_state(self):
        # A resize no longer kills the animation: the scene is rebuilt
        # for the new geometry with the simulation state transplanted
        # (frame counter, presence grid, particles), so it keeps running.
        screen, anim, _ = self._started()      # 20x6, max_rows=2
        anim.tick()
        old_scene = anim._scene
        frame = old_scene.frame
        screen.resize(30, 10)                  # (lines, columns)
        self.assertTrue(anim.rescale())
        self.assertTrue(anim.active)
        self.assertIsNot(anim._scene, old_scene)
        self.assertGreaterEqual(anim._scene.frame, frame)
        self.assertEqual(anim._geometry, (30, 10))
        # The new frame is painted over the resized screen...
        self.assertNotEqual(screen.buffer[0][0].fg, "default")
        # ...and ticking continues (geometry + region checks pass).
        self.assertTrue(anim.tick())

    def test_rescale_is_noop_when_geometry_unchanged(self):
        screen, anim, _ = self._started()
        scene = anim._scene
        self.assertTrue(anim.rescale())
        self.assertIs(anim._scene, scene)

    def test_rescale_stops_when_new_geometry_too_small(self):
        screen, anim, _ = self._started()
        screen.resize(1, 20)                   # no row left to host it
        self.assertFalse(anim.rescale())
        self.assertFalse(anim.active)

    def test_purge_history_removes_owned_rows(self):
        # Public purge: the GUI calls it before a resize reflow rewrites
        # the scrollback, which is the last moment the animation's
        # old-geometry frames can be identified.
        screen, anim, stream = self._started()  # _rows = 2
        stream.feed(b"\n")                      # animation row 0 -> history
        self.assertTrue(anim.tick())
        self.assertEqual(len(screen.history.top), 1)
        anim.purge_history()
        self.assertEqual(len(screen.history.top), 0)

    def test_scroll_out_purges_animation_rows_from_history(self):
        # Once the animation has scrolled fully out of view and stopped
        # for good, its rows must leave the scrollback too -- scrolling
        # back up must not reveal frozen animation frames.
        screen, anim, stream = self._started()   # _rows = 2
        stream.feed(b"\n")                       # animation row 0 -> history
        self.assertTrue(anim.tick())
        stream.feed(b"\n")                       # animation row 1 -> history
        self.assertEqual(len(screen.history.top), 2)
        self.assertFalse(anim.tick())            # out of view -> stop
        self.assertEqual(len(screen.history.top), 0)   # ...and purge

    def test_purge_keeps_older_history(self):
        # Only the animation's own rows are purged: scrollback that
        # existed before it started stays reachable.
        screen = TolerantScreen(20, 6, history=100)
        stream = pyte.ByteStream(screen)
        for i in range(1, 10):
            stream.feed(f"old{i}\r\n".encode())
        self.assertEqual(len(screen.history.top), 4)   # old1..old4
        anim = intro.Animation(screen, max_rows=2)
        self.assertTrue(anim.start())
        stream.feed(b"\n\n")                     # both animation rows scroll out
        self.assertFalse(anim.tick())
        self.assertEqual(
            [_row_text(screen, row) for row in screen.history.top],
            ["old1", "old2", "old3", "old4"])


class ScrollbackTests(unittest.TestCase):
    """pyte HistoryScreen paging -- what gui.py's wheelEvent drives."""

    def _scrolled(self, lines=12, cols=20, rows=6):
        screen = TolerantScreen(cols, rows, history=100)
        stream = pyte.ByteStream(screen)
        for i in range(lines):
            stream.feed(f"L{i:02d}\r\n".encode())
        return screen, stream

    def test_prev_page_shows_history_next_page_returns(self):
        screen, _ = self._scrolled()
        self.assertGreater(len(screen.history.top), 0)
        screen.prev_page()
        self.assertLess(screen.history.position, screen.history.size)
        # Paging up pushes the live bottom rows aside ...
        self.assertNotIn("L11", "".join(screen.display))
        # ... and paging back down restores the live view.
        while screen.history.position < screen.history.size:
            screen.next_page()
        self.assertIn("L11", "".join(screen.display))

    def test_new_output_snaps_back_to_the_bottom(self):
        # pyte's before_event returns the view to the live screen on any
        # stream event -- in practice the shell's echo of the next
        # keystroke is what makes scrolling up transient.
        screen, stream = self._scrolled()
        screen.prev_page()
        self.assertLess(screen.history.position, screen.history.size)
        stream.feed(b"x")
        self.assertEqual(screen.history.position, screen.history.size)

    def test_is_blank_row(self):
        screen = TolerantScreen(10, 1, history=10)
        blank = {x: Char(" ") for x in range(10)}
        colored = dict(blank)
        colored[3] = Char(" ", bg="red")     # paints a block: not blank
        text = {x: Char("x") for x in range(10)}
        self.assertTrue(gui.is_blank_row(screen, blank))
        self.assertFalse(gui.is_blank_row(screen, colored))
        self.assertFalse(gui.is_blank_row(screen, text))

    def test_trim_drops_leading_blank_rows_only(self):
        screen = TolerantScreen(10, 2, history=10)
        blank = {x: Char(" ") for x in range(10)}
        content = {x: Char("x") for x in range(10)}
        colored = {x: Char(" ", bg="red") for x in range(10)}
        screen.history.top.extend([blank, blank, content, colored, blank])
        gui.trim_blank_history(screen)
        # Stops at the first non-blank row; blanks after content stay.
        self.assertEqual(len(screen.history.top), 3)
        self.assertEqual(
            "".join(screen.history.top[0][x].data for x in range(10)),
            "xxxxxxxxxx")

    def test_letterbox_blanks_land_at_top_of_scrollback(self):
        # Model-level repro of the visible artifact: the rows an
        # animation never owns (its reserved band, blank early in a
        # session) scroll into the scrollback right after it. The
        # purge removes the animation's rows, the blanks remain -- and
        # trim_blank_history (driven by wheel-up) drops them before
        # paging up can reveal them.
        screen = TolerantScreen(20, 6, history=100)
        anim = intro.Animation(screen, max_rows=2)
        self.assertTrue(anim.start())
        stream = pyte.ByteStream(screen)
        stream.feed(b"\n\n")              # scroll the 2 intro rows off
        self.assertFalse(anim.tick())     # stop for good + purge
        self.assertEqual(len(screen.history.top), 0)
        stream.feed(b"\n\n")              # the blank band follows
        self.assertEqual(len(screen.history.top), 2)
        self.assertTrue(all(gui.is_blank_row(screen, row)
                            for row in screen.history.top))
        gui.trim_blank_history(screen)
        self.assertEqual(len(screen.history.top), 0)


class ReflowTests(unittest.TestCase):
    """core.reflow: text re-wrapping on width change (the GUI resize)."""

    @staticmethod
    def _text(screen, y):
        return "".join(screen.buffer[y][x].data
                       for x in range(screen.columns)).rstrip()

    def _fed(self, chunks, cols, lines, history=100):
        screen = TolerantScreen(cols, lines, history=history)
        stream = pyte.ByteStream(screen)
        for chunk in chunks:
            stream.feed(chunk)
        return screen

    def test_widen_joins_soft_wrapped_line(self):
        # At 10 columns both lines fill their row and soft-wrap; widened
        # to 20 they must re-join into a single line.
        screen = self._fed([b"ABCDEFGHIJ\r\nKLMNOPQRST\r\n"], 10, 4)
        reflow(screen, 10, 20, 4)
        self.assertEqual(self._text(screen, 0), "ABCDEFGHIJKLMNOPQRST")
        self.assertEqual(self._text(screen, 1), "")
        self.assertEqual(len(screen.history.top), 0)

    def test_narrow_reraps_instead_of_clipping(self):
        # A 16-char line on a 20-col screen never wrapped; narrowing to
        # 8 re-wraps it into two full rows -- nothing is lost (pyte's
        # plain resize would clip the right half away).
        screen = self._fed([b"ABCDEFGHIJKLMNOP\r\n"], 20, 3)
        reflow(screen, 20, 8, 3)
        self.assertEqual([self._text(screen, y) for y in range(3)],
                         ["ABCDEFGH", "IJKLMNOP", ""])

    def test_short_rows_never_join(self):
        # Rows that do not end in content at the margin stay separate.
        screen = self._fed([b"AB\r\nCD\r\n"], 10, 3)
        reflow(screen, 10, 20, 3)
        self.assertEqual((self._text(screen, 0), self._text(screen, 1)),
                         ("AB", "CD"))

    def test_history_rows_rejoin_on_widen(self):
        # The scrollback re-wraps too: wrapped lines that already
        # scrolled off come back as single rows.
        screen = self._fed(
            [b"AAAAAAAAAA\r\nBBBBBBBBBB\r\n\r\n"] + [b"x\r\n"] * 6,
            10, 4)
        self.assertGreater(len(screen.history.top), 0)
        reflow(screen, 10, 20, 4)
        texts = ["".join(row[x].data for x in range(20)).rstrip()
                 for row in screen.history.top]
        self.assertIn("AAAAAAAAAABBBBBBBBBB", texts)

    def test_cursor_follows_its_content(self):
        screen = self._fed([b"ABCDEFGHIJ\r\nKLMNOPQRST\r\n"], 10, 4)
        screen.cursor.x, screen.cursor.y = 5, 1   # mid second row
        reflow(screen, 10, 20, 4)
        # The rows joined into buffer row 0; the cursor is 15 chars in.
        self.assertEqual((screen.cursor.x, screen.cursor.y), (15, 0))

    def test_pending_wrap_at_margin_lands_after_last_char(self):
        # Cursor sitting at x == columns (pending wrap): after a widen it
        # lands right after the last character, still on the same line.
        screen = self._fed([b"ABCDEFGHIJ"], 10, 2)
        self.assertEqual(screen.cursor.x, 10)
        reflow(screen, 10, 20, 2)
        self.assertEqual((screen.cursor.x, screen.cursor.y), (10, 0))

    def test_cursor_at_line_end_parks_on_first_row_when_wrapped(self):
        # Cursor past the last character (in the trailing padding that
        # reflow strips) on a line that re-wraps to several rows: park
        # on the line's first row. The shell's SIGWINCH redraw is
        # "\r + erase-line + reprint", so a cursor left on a lower row
        # would orphan the rows above it and duplicate the prompt.
        screen = self._fed([b"ABCDE"], 10, 2)
        self.assertEqual(screen.cursor.x, 5)
        reflow(screen, 10, 4, 2)
        self.assertEqual((screen.cursor.x, screen.cursor.y), (0, 0))

    def test_cursor_at_line_end_keeps_offset_when_unwrapped(self):
        # Single-row line: the cursor keeps its exact end-of-content
        # column (pending wrap at the old margin -> just past the last
        # character at the new width).
        screen = self._fed([b"ABCDE"], 10, 2)
        reflow(screen, 10, 20, 2)
        self.assertEqual((screen.cursor.x, screen.cursor.y), (5, 0))

    def test_wide_char_is_never_split(self):
        # 你 occupies two cells; on a 3-col screen the second one has no
        # room for its stub. Re-wrapping must keep both glyphs whole.
        screen = self._fed(["你你".encode("utf-8")], 3, 2)
        reflow(screen, 3, 5, 2)
        self.assertEqual(self._text(screen, 0), "你你")

    def test_noop_when_width_unchanged(self):
        screen = self._fed([b"AB\r\n"], 10, 2)
        reflow(screen, 10, 10, 5)
        self.assertEqual((screen.lines, screen.columns), (2, 10))
        self.assertEqual(self._text(screen, 0), "AB")

    def test_round_trip_leaves_no_phantom_blanks(self):
        # Shrink splits lines, widen re-joins them: the blank rows that
        # the narrower re-wrap created out of old row padding must not
        # survive as interior gaps (they desync the scrollback and leave
        # dead space between real content).
        cmd = "x" * 92
        long = "L" * 160
        screen = self._fed(
            [cmd.encode() + b"\r\n", long.encode() + b"\r\n", b"prompt$"],
            80, 6)
        reflow(screen, 80, 40, 6)
        reflow(screen, 40, 80, 6)
        self.assertEqual(len(screen.history.top), 0)
        self.assertEqual(
            [self._text(screen, y) for y in range(6)],
            [cmd[:80], cmd[80:], "L" * 80, "L" * 80, "prompt$", ""])

    def test_interior_blank_rows_survive(self):
        # A blank line typed between two outputs is content: stripping
        # padding must not eat it.
        screen = self._fed([b"a\r\n\r\nb\r\n"], 10, 4)
        reflow(screen, 10, 20, 4)
        self.assertEqual([self._text(screen, y) for y in range(4)],
                         ["a", "", "b", ""])

    def test_shrink_pads_bottom_with_blanks(self):
        # Widening joins rows and frees space at the bottom: the buffer
        # keeps its height, padded with blank rows.
        screen = self._fed([b"0123456789\r\nabcdefghij\r\n"], 10, 4)
        reflow(screen, 10, 20, 4)
        self.assertEqual(self._text(screen, 0), "0123456789abcdefghij")
        self.assertEqual([self._text(screen, y) for y in (1, 2, 3)],
                         ["", "", ""])


class EraseHookTests(unittest.TestCase):
    """core.TolerantScreen dispatches display erases to screen.erase_hook."""

    def test_hook_receives_erase_mode(self):
        # A typical `clear` sequence: home, erase display, erase scrollback.
        screen = TolerantScreen(10, 4, history=10)
        seen = []
        screen.erase_hook = lambda s, how: seen.append(how)
        pyte.ByteStream(screen).feed(b"\x1b[H\x1b[2J\x1b[3J")
        self.assertEqual(seen, [2, 3])

    def test_hook_fires_after_the_erase(self):
        # The GUI re-parks the cursor when it sees the erase, so the hook
        # must run only after the screen was actually cleared.
        screen = TolerantScreen(10, 4, history=10)
        states = []
        screen.erase_hook = lambda s, how: states.append(
            "".join(s.buffer[0][x].data for x in range(10)))
        pyte.ByteStream(screen).feed(b"AB\x1b[2J")
        self.assertEqual(states, ["          "])

    def test_no_hook_is_noop(self):
        screen = TolerantScreen(10, 4, history=10)
        pyte.ByteStream(screen).feed(b"\x1b[2J")  # must not raise

    def test_other_events_do_not_fire_hook(self):
        screen = TolerantScreen(10, 4, history=10)
        seen = []
        screen.erase_hook = lambda s, how: seen.append(how)
        pyte.ByteStream(screen).feed(b"\x1b[2K\x1b[1;1H")
        self.assertEqual(seen, [])


class LineTrackerTests(unittest.TestCase):
    """collapse.LineTracker: Enter-with-`clear` is the arm signal."""

    def _type(self, tracker, s):
        for ch in s:
            tracker.feed(Qt.Key.Key_A, ch)

    def test_plain_clear_triggers_on_enter(self):
        t = collapse.LineTracker()
        self._type(t, "clear")
        self.assertTrue(t.feed(Qt.Key.Key_Return, "\r"))

    def test_keypad_enter_also_triggers(self):
        t = collapse.LineTracker()
        self._type(t, "clear")
        self.assertTrue(t.feed(Qt.Key.Key_Enter, "\r"))

    def test_other_commands_do_not_trigger(self):
        for cmd in ("clearx", "earl", "cls", "clear -f", ""):
            t = collapse.LineTracker()
            self._type(t, cmd)
            self.assertFalse(t.feed(Qt.Key.Key_Return, "\r"), cmd)

    def test_trailing_and_leading_space_trimmed(self):
        t = collapse.LineTracker()
        self._type(t, " clear ")
        self.assertTrue(t.feed(Qt.Key.Key_Return, "\r"))

    def test_backspace_correction(self):
        t = collapse.LineTracker()
        self._type(t, "clear")
        t.feed(Qt.Key.Key_Backspace, "")       # -> "clea"
        t.feed(Qt.Key.Key_A, "r")              # -> "clear"
        self.assertTrue(t.feed(Qt.Key.Key_Return, "\r"))

    def test_tracker_resets_after_enter(self):
        t = collapse.LineTracker()
        self._type(t, "clear")
        self.assertTrue(t.feed(Qt.Key.Key_Return, "\r"))
        self.assertFalse(t.feed(Qt.Key.Key_Return, "\r"))

    def test_ctrl_c_and_ctrl_u_reset_the_line(self):
        for key in (Qt.Key.Key_C, Qt.Key.Key_U):
            t = collapse.LineTracker()
            self._type(t, "clea")
            t.feed(key, "", ctrl=True)
            self._type(t, "r")
            self.assertFalse(t.feed(Qt.Key.Key_Return, "\r"))

    def test_navigation_makes_the_line_unknown(self):
        # History recall (Up) then typing: the tracker cannot know the
        # recalled text, so Enter must never trigger.
        for key in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Tab,
                    Qt.Key.Key_Delete, Qt.Key.Key_Home):
            t = collapse.LineTracker()
            t.feed(key, "")
            self._type(t, "clear")
            self.assertFalse(t.feed(Qt.Key.Key_Return, "\r"), key)

    def test_tab_with_text_is_unknown(self):
        # Qt may report text="\t" for Tab; completion must still poison
        # the line rather than append to it.
        t = collapse.LineTracker()
        self._type(t, "clea")
        t.feed(Qt.Key.Key_Tab, "\t")
        self._type(t, "r")
        self.assertFalse(t.feed(Qt.Key.Key_Return, "\r"))

    def test_alt_and_meta_make_the_line_unknown(self):
        t = collapse.LineTracker()
        self._type(t, "cle")
        t.feed(Qt.Key.Key_A, "", alt=True)
        self._type(t, "ar")
        self.assertFalse(t.feed(Qt.Key.Key_Return, "\r"))


class CollapseTests(unittest.TestCase):
    """collapse.CollapseAnimation: the `clear` screen-collapse."""

    def _started(self, content=b"hello world\r\n", cols=20, lines=6):
        screen = TolerantScreen(cols, lines, history=100)
        pyte.ByteStream(screen).feed(content)
        anim = collapse.CollapseAnimation(
            screen, collapse.capture_screen_text(screen))
        self.assertTrue(anim.start())
        return screen, anim

    def test_capture_includes_every_line(self):
        screen = TolerantScreen(20, 4, history=10)
        pyte.ByteStream(screen).feed(b"one\r\ntwo\r\n\x1b[4;1Hfour")
        lines = collapse.capture_screen_text(screen)
        self.assertEqual(len(lines), 4)
        self.assertEqual((lines[0], lines[1], lines[2], lines[3]),
                         ("one", "two", "", "four"))

    def test_start_parks_cursor_and_spares_bottom_row(self):
        # The bottom row belongs to the fresh prompt: never painted over.
        screen = TolerantScreen(20, 6, history=100)
        pyte.ByteStream(screen).feed(b"\x1b[6;1Hmyprompt$")
        anim = collapse.CollapseAnimation(
            screen, collapse.capture_screen_text(screen))
        self.assertTrue(anim.start())
        self.assertEqual((screen.cursor.x, screen.cursor.y), (0, 5))
        bottom = "".join(screen.buffer[5][x].data for x in range(20))
        self.assertTrue(bottom.startswith("myprompt$"))

    def test_frame_zero_reproduces_snapshot_text(self):
        # Particles start exactly where the captured text was.
        screen, anim = self._started(content=b"SNAPSHOTLINE\r\n")
        row = "".join(screen.buffer[0][x].data for x in range(20))
        self.assertIn("SNAPSHOTLINE", row)

    def test_empty_screen_falls_back_to_default_text(self):
        screen = TolerantScreen(20, 6, history=100)
        anim = collapse.CollapseAnimation(
            screen, collapse.capture_screen_text(screen))
        self.assertTrue(anim.start())
        self.assertGreater(anim._scene.sim.count, 0)

    def test_tick_stops_when_scrolled_out(self):
        screen, anim = self._started()
        stream = pyte.ByteStream(screen)
        stream.feed(b"\x1b[6;1H")     # cursor to the bottom row
        n = 0
        while anim.tick():
            stream.feed(b"\n")        # each LF at the bottom scrolls a row off
            n += 1
            self.assertLess(n, 10, "animation never stopped")
        self.assertFalse(anim.active)
        self.assertEqual(n, 5)        # _rows = lines - 1

    def test_scroll_out_purges_animation_rows_from_history(self):
        # Same contract as the intro: once stopped for good, the rows it
        # scrolled off are gone from the scrollback -- no frozen frames
        # left to scroll up into.
        screen, anim = self._started()
        stream = pyte.ByteStream(screen)
        stream.feed(b"\x1b[6;1H")     # cursor to the bottom row
        while anim.tick():
            stream.feed(b"\n")
        self.assertFalse(anim.active)
        self.assertEqual(len(screen.history.top), 0)

    def test_tick_stops_when_region_overwritten(self):
        screen, anim = self._started()
        pyte.ByteStream(screen).feed(b"\x1b[2J")
        self.assertFalse(anim.tick())
        self.assertFalse(anim.active)

    def test_tick_stops_on_resize(self):
        screen, anim = self._started()
        screen.resize(10, 20)
        self.assertFalse(anim.tick())
        self.assertFalse(anim.active)

    def test_start_refuses_tiny_screen(self):
        screen = TolerantScreen(20, 3, history=10)
        anim = collapse.CollapseAnimation(screen, ["x", "y", "z"])
        self.assertFalse(anim.start())
        self.assertFalse(anim.active)

    def test_rescale_carries_particles_and_keeps_running(self):
        # The collapse survives a resize: the same particle system (with
        # its physical positions and the frozen-presence subclass) is
        # transplanted into a scene rebuilt for the new geometry, so the
        # letters keep falling where they were -- no restart.
        screen, anim = self._started()          # 20x6, _rows = 5
        anim.tick()
        old_scene = anim._scene
        old_sim = old_scene.sim
        frame = old_scene.frame
        screen.resize(30, 10)                   # (lines, columns)
        self.assertTrue(anim.rescale())
        self.assertTrue(anim.active)
        self.assertIs(anim._scene.sim, old_sim)
        self.assertGreaterEqual(anim._scene.frame, frame)
        self.assertEqual(anim._rows, 29)        # new lines - 1 (prompt row)
        self.assertTrue(anim.tick())            # still running

    def test_rescale_refuses_tiny_new_geometry(self):
        screen, anim = self._started()
        screen.resize(2, 20)                    # ny < 4: refuse
        self.assertFalse(anim.rescale())
        self.assertFalse(anim.active)

    def test_persist_infall_freezes_presence_after_infall(self):
        # Once every particle is swallowed, presence() must keep returning
        # the last non-zero grid so the disk persists instead of fading.
        cam = blackhole.Camera(20, 6, 10.0)
        rng = np.random.default_rng(1)
        sim = collapse._PersistInfall(
            cam, ["AB", "CD", "", "", "", ""], 12.0, 24.0, rng)
        self.assertEqual(sim.count, 4)
        sim.pos[:] = np.array([8.0, 0.0, 0.0])   # park in the disk region
        self.assertGreater(sim.presence().sum(), 0)
        sim.release()
        sim.pos[:] = np.array([1.0, 0.0, 0.0])   # inside the horizon
        sim.advance(1.0)
        self.assertEqual(sim.count, 0)
        self.assertGreater(sim.presence().sum(), 0)   # frozen, not zeros


if __name__ == "__main__":
    unittest.main()