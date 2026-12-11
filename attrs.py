"""Shared resolution of pyte cell attributes.

pyte stores per-cell foreground/background as strings:

* ``"default"`` — the terminal's default color,
* one of 16 ANSI color names (``pyte.graphics.FG_ANSI``/``FG_AIXTERM``:
  ``black``..``white``, ``brightblack``..``brightwhite``),
* or a lowercase ``rrggbb`` hex string — pyte converts *both* 256-color
  palette entries and truecolor sequences to hex before storing them.

Both frontends (ANSI/TUI in ``render_ansi.py`` and Qt/GUI in ``gui.py``
via ``palette.py``) resolve ``Char`` attributes through this module so
they agree on semantics (notably reverse-video swapping).
"""

import re

#: pyte color name -> 16-color palette index (0-7 normal, 8-15 bright).
COLOR_NAMES = {
    "black": 0,
    "red": 1,
    "green": 2,
    "brown": 3,
    "blue": 4,
    "magenta": 5,
    "cyan": 6,
    "white": 7,
    "brightblack": 8,
    "brightred": 9,
    "brightgreen": 10,
    "brightbrown": 11,
    "brightblue": 12,
    "brightmagenta": 13,
    "brightcyan": 14,
    "brightwhite": 15,
}

_HEX_RE = re.compile(r"\A[0-9a-f]{6}\Z")


def parse_hex(spec):
    """Return ``(r, g, b)`` for a pyte hex color spec, else ``None``."""
    if _HEX_RE.match(spec):
        return (int(spec[0:2], 16), int(spec[2:4], 16), int(spec[4:6], 16))
    return None


def color_index(spec):
    """Return the palette index (0-15) for a named color, else ``None``."""
    return COLOR_NAMES.get(spec)


def resolve(char):
    """Resolve a pyte ``Char`` into a renderable attribute tuple.

    Returns ``(fg, bg, bold, italics, underscore, strikethrough, blink)``
    with reverse-video already applied (fg/bg swapped). Reverse is never
    emitted as an SGR flag — colors are swapped here instead, so hosts
    can't double-apply it. The tuple works directly as a run-grouping
    key (adjacent cells with equal tuples render as one styled run).
    """
    fg, bg = char.fg, char.bg
    if char.reverse:
        fg, bg = bg, fg
    return (fg, bg, char.bold, char.italics, char.underscore,
            char.strikethrough, char.blink)