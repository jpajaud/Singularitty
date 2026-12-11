"""Render a pyte screen to ANSI escape sequences (TUI frontend).

The frame is a full repaint: reset, cursor home, one styled run per group
of adjacent cells with equal attributes, erase-to-EOL per line, and a
final absolute cursor placement. Callers compare consecutive frames to
skip redundant writes.

Color conventions (matching xterm/Konsole defaults):

* Bold + a basic ANSI foreground -> the bright variant (90-97). Bold
  affects the foreground only, never the background. Konsole renders
  bold text with its "Intense" palette variants; the GUI frontend maps
  the same convention onto palette RGB values.
* Reverse video is resolved by swapping colors (see ``attrs.resolve``),
  never by emitting SGR 7.
* Every non-default run states its fg and bg explicitly (39/49 for
  default) so a run can't inherit stale state from the previous one;
  pure-default runs emit a full reset (``ESC[0m``).
* Wide (double-width) characters need no special handling: pyte stores a
  stub cell with *empty data and identical attributes* after each wide
  char (verified in ``pyte/screens.py`` draw path), so the stub merges
  into the same run and contributes no text.

256-color and truecolor specs both arrive as hex from pyte and are
emitted as truecolor (``38;2;r;g;b`` / ``48;2;r;g;b``), which every
modern terminal understands.
"""

from attrs import color_index, parse_hex, resolve

RESET = "\x1b[0m"


def _sgr(spec, base, truecolor, bold=False):
    """SGR parameter string for a color spec, or None if default.

    ``base`` is the SGR base for normal colors (30 fg / 40 bg); the
    bright variants are 60 above the normal ones (90-97 / 100-107,
    hence ``base + 52 + index`` for index >= 8). Bold brightens a basic
    foreground into its bright variant (Konsole/xterm convention);
    backgrounds are never affected.
    """
    if spec == "default":
        return None
    index = color_index(spec)
    if index is not None:
        if bold and index < 8:
            index += 8  # bold + basic color -> bright variant
        return str(base + index if index < 8 else base + 52 + index)
    rgb = parse_hex(spec)
    if rgb is not None:
        return "%d;2;%d;%d;%d" % (truecolor, *rgb)
    return None


def _run_sgr(attrs):
    """SGR sequence opening a run with the given resolved attributes."""
    fg, bg, bold, italics, underscore, strikethrough, blink = attrs
    flags = []
    if bold:
        flags.append("1")
    if italics:
        flags.append("3")
    if underscore:
        flags.append("4")
    if blink:
        flags.append("5")
    if strikethrough:
        flags.append("9")
    fg_p = _sgr(fg, 30, 38, bold)
    bg_p = _sgr(bg, 40, 48)
    if not flags and fg_p is None and bg_p is None:
        return RESET
    params = flags + [fg_p if fg_p is not None else "39",
                      bg_p if bg_p is not None else "49"]
    return "\x1b[" + ";".join(params) + "m"


def frame_to_ansi(screen):
    """Return the full-screen repaint of ``screen`` as an ANSI string."""
    out = [RESET, "\x1b[H"]
    columns = screen.columns
    buffer = screen.buffer
    for y in range(screen.lines):
        if y:
            out.append("\r\n")
        row = buffer[y]
        run_attrs = None
        run_text = []
        for x in range(columns):
            char = row[x]
            cell_attrs = resolve(char)
            if cell_attrs != run_attrs:
                if run_attrs is not None:
                    out.append(_run_sgr(run_attrs))
                    out.append("".join(run_text))
                run_attrs = cell_attrs
                run_text = []
            if char.data:
                run_text.append(char.data)
        if run_attrs is not None:
            out.append(_run_sgr(run_attrs))
            out.append("".join(run_text))
        out.append("\x1b[K")  # erase trailing content of the line
    cursor = screen.cursor
    out.append("\x1b[{};{}H".format(cursor.y + 1, cursor.x + 1))
    return "".join(out)