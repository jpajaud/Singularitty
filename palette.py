"""Color palettes for the GUI frontend.

Default palette: "Accretion", an ember-themed scheme aligned with the
ASCII black hole animation (singularitty/blackhole.py). Its anchors come
from that script's truecolor ramp — event-horizon shadow (10,4,2), deep
ember red (95,22,8), orange (205,72,20), bright orange (255,160,60), and
white-hot cream (255,246,214) — stretched across the 16 basic colors:
dim, ember-like normals (0-7) and Doppler-boosted, glowing brights
(8-15). The background is a dark ashy grey with a hint of red (mostly
black, but warmer than pitch black); foregrounds are warm bone/white-hot.
Values are RGB triples 0-255.

Rendering semantics:

* Bold text uses the "Intense" palette variants: a bold basic foreground
  becomes the bright variant (index + 8), and bold default foreground
  becomes ``ForegroundIntense`` (white in the default scheme).
* Backgrounds are not affected by bold.

``load_colorscheme()`` parses Konsole ``.colorscheme`` files. The modern
format is section-based::

    [Color0]
    Color=0,0,0
    [Color0Intense]
    Color=104,104,104
    [Background]
    Color=0,0,0
    [Foreground]
    Color=178,178,178

Older/legacy files use flat keys (``Color0=0,0,0`` under ``[General]``);
both are accepted. Missing entries fall back to the bundled defaults, so
partial schemes merge cleanly.
"""

import configparser
import re

from attrs import color_index, parse_hex

# "Accretion" — ember theme derived from blackhole.py's COLOR_STOPS ramp
# ((10,4,2) shadow, (95,22,8) deep ember, (205,72,20) orange,
# (255,160,60) bright orange, (255,246,214) white-hot). Normals are dim
# and ember-like; brights are the glowing, Doppler-boosted variants.
DEFAULT_COLORS = [
    (14, 10, 10),     # 0  black — warm shadow
    (170, 50, 30),    # 1  red — deep ember
    (142, 152, 98),   # 2  green — warm sage
    (204, 132, 44),   # 3  yellow — amber
    (98, 94, 176),    # 4  blue — deep-space indigo
    (178, 74, 112),   # 5  magenta — rose
    (76, 148, 148),   # 6  cyan — teal
    (180, 170, 156),  # 7  white — warm grey
    (108, 94, 90),    # 8  bright black — warm grey
    (255, 96, 56),    # 9  bright red — hot ember
    (196, 208, 134),  # 10 bright green — bright sage
    (255, 178, 78),   # 11 bright yellow — glowing amber
    (148, 142, 238),  # 12 bright blue — bright indigo
    (240, 120, 158),  # 13 bright magenta — hot rose
    (124, 210, 208),  # 14 bright cyan — bright teal
    (255, 246, 214),  # 15 bright white — white-hot
]
# Dark ashy grey with a hint of red: mostly black, warmer than pitch black.
DEFAULT_BACKGROUND = (22, 17, 17)
DEFAULT_FOREGROUND = (190, 180, 166)
DEFAULT_FOREGROUND_INTENSE = (255, 246, 214)
DEFAULT_BACKGROUND_INTENSE = (56, 46, 44)

_SECTION_RE = re.compile(r"\Acolor(\d+)(intense|faint)?\Z")
_FLAT_RE = re.compile(r"\Acolor(\d+)\Z")


def load_default_palette():
    """The bundled "Accretion" ember palette."""
    return Palette()


class Palette:
    """16-color palette plus default foreground/background."""

    def __init__(self, colors=None, background=None, foreground=None,
                 background_intense=None, foreground_intense=None):
        base = list(DEFAULT_COLORS)
        if colors:
            for i, rgb in enumerate(colors):
                if rgb is not None and 0 <= i < 16:
                    base[i] = tuple(rgb)
        self.colors = base
        self.background = tuple(background) if background else DEFAULT_BACKGROUND
        self.foreground = tuple(foreground) if foreground else DEFAULT_FOREGROUND
        self.background_intense = (tuple(background_intense) if background_intense
                                   else DEFAULT_BACKGROUND_INTENSE)
        self.foreground_intense = (tuple(foreground_intense) if foreground_intense
                                   else DEFAULT_FOREGROUND_INTENSE)

    def resolve_rgb(self, spec, bold=False, is_background=False):
        """Resolve a pyte color spec to an ``(r, g, b)`` tuple.

        ``spec`` is a pyte attribute string: ``"default"``, one of the 16
        color names, or an ``rrggbb`` hex string (256-color and truecolor
        both arrive as hex). Bold applies the Konsole "intense" convention
        to the foreground only.
        """
        if spec == "default":
            if is_background:
                return self.background
            return self.foreground_intense if bold else self.foreground
        index = color_index(spec)
        if index is not None:
            if bold and not is_background and index < 8:
                index += 8
            return self.colors[index]
        rgb = parse_hex(spec)
        if rgb is not None:
            return rgb
        return self.background if is_background else self.foreground


def _parse_rgb(value):
    parts = value.strip().split(",")
    if len(parts) != 3:
        raise ValueError(f"bad color value: {value!r}")
    rgb = tuple(int(p) for p in parts)
    if not all(0 <= c <= 255 for c in rgb):
        raise ValueError(f"color out of range: {value!r}")
    return rgb


def load_colorscheme(path):
    """Parse a Konsole ``.colorscheme`` file into a ``Palette``.

    Accepts the modern section-based format and legacy flat-key files;
    entries missing from the file fall back to the bundled defaults.
    Raises ``ValueError``/``OSError`` on unreadable or malformed files.
    """
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str  # preserve key case (legacy flat format)
    with open(path, encoding="utf-8") as f:
        parser.read_file(f)

    colors = [None] * 16
    background = foreground = None
    background_intense = foreground_intense = None

    for section in parser.sections():
        name = section.lower()
        m = _SECTION_RE.match(name)
        if m and parser.has_option(section, "Color"):
            rgb = _parse_rgb(parser.get(section, "Color"))
            index, variant = int(m.group(1)), m.group(2)
            if variant == "faint":
                continue  # faint/dim rendering is not implemented
            if variant == "intense":
                if index < 8:
                    colors[8 + index] = rgb
            elif index < 16:
                colors[index] = rgb
            continue
        # Special sections (modern format). Each match ends the section;
        # the legacy flat-key loop below only applies to other sections.
        if name == "background" and parser.has_option(section, "Color"):
            background = _parse_rgb(parser.get(section, "Color"))
            continue
        if name == "backgroundintense" and parser.has_option(section, "Color"):
            background_intense = _parse_rgb(parser.get(section, "Color"))
            continue
        if name == "foreground" and parser.has_option(section, "Color"):
            foreground = _parse_rgb(parser.get(section, "Color"))
            continue
        if name == "foregroundintense" and parser.has_option(section, "Color"):
            foreground_intense = _parse_rgb(parser.get(section, "Color"))
            continue
        # Legacy flat keys (e.g. Color0=0,0,0 under [General]).
        for key, value in parser.items(section):
            fm = _FLAT_RE.match(key.lower())
            if fm:
                index = int(fm.group(1))
                if index < 16:
                    colors[index] = _parse_rgb(value)
            elif key.lower() == "background":
                background = _parse_rgb(value)
            elif key.lower() == "foreground":
                foreground = _parse_rgb(value)

    return Palette(colors=colors, background=background, foreground=foreground,
                   background_intense=background_intense,
                   foreground_intense=foreground_intense)
