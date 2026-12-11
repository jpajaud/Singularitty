"""Translate Qt key events into terminal input bytes (xterm conventions).

Pure functions over (key, text, modifiers) so they can be unit-tested
without a window. Coverage:

* Printable text via ``QKeyEvent.text()`` — UTF-8, compose/dead keys and
  non-Latin layouts come for free.
* Control combos: Ctrl+letter -> 0x01-0x1a, Ctrl+Space -> NUL,
  Ctrl+[ -> ESC, Ctrl+\\ -> FS.
* Alt as an ESC prefix for keys without a modifier channel (text, Enter,
  Backspace, Tab); Alt+letter derives the character from the key code
  because Qt suppresses ``text()`` while Alt is held.
* Cursor/navigation/function keys with xterm modifier parameters
  (``CSI 1;<mod><final>``), Alt folded into the modifier number
  (Alt+Up -> ``CSI 1;3A``), matching xterm.
* Numeric keypad: with NumLock on, keys arrive as ``text()``; with
  NumLock off, Qt reports the plain ``Key_*`` values (arrows, Insert,
  Home, ...) plus ``KeypadModifier``, which the tables below already
  handle. (PySide6 6.12 exposes no ``Key_Kp*`` enums at all.)

Not covered (v1): Shift+Ctrl copy/paste shortcuts (terminal semantics
win: Ctrl+Shift+C sends ^C, Ctrl+V sends literal-quote 0x16), Meta/Super
combos, kitty keyboard protocol, modifyOtherKeys.
"""

from PySide6.QtCore import Qt

# Cursor keys: Qt.Key_* -> xterm CSI final letter.
_ARROW_FINALS = {
    Qt.Key.Key_Up: "A",
    Qt.Key.Key_Down: "B",
    Qt.Key.Key_Right: "C",
    Qt.Key.Key_Left: "D",
}

# Home/End: CSI H / CSI F.
_HOME_END = {
    Qt.Key.Key_Home: "H",
    Qt.Key.Key_End: "F",
}

# Tilde-terminated keys: Qt.Key_* -> CSI parameter number.
_TILDE_KEYS = {
    Qt.Key.Key_Insert: 2,
    Qt.Key.Key_Delete: 3,
    Qt.Key.Key_PageUp: 5,
    Qt.Key.Key_PageDown: 6,
}

# F1-F4 use SS3 (ESC O P..S) without modifiers.
_SS3_FKEYS = {
    Qt.Key.Key_F1: "P",
    Qt.Key.Key_F2: "Q",
    Qt.Key.Key_F3: "R",
    Qt.Key.Key_F4: "S",
}

# F5+ use CSI <num>~.
_CSI_FKEYS = {
    Qt.Key.Key_F5: 15,
    Qt.Key.Key_F6: 17,
    Qt.Key.Key_F7: 18,
    Qt.Key.Key_F8: 19,
    Qt.Key.Key_F9: 20,
    Qt.Key.Key_F10: 21,
    Qt.Key.Key_F11: 23,
    Qt.Key.Key_F12: 24,
}


def modifier_flags(event):
    """``(ctrl, alt, shift, meta)`` booleans from a key event's modifiers."""
    mods = event.modifiers()
    return (bool(mods & Qt.KeyboardModifier.ControlModifier),
            bool(mods & Qt.KeyboardModifier.AltModifier),
            bool(mods & Qt.KeyboardModifier.ShiftModifier),
            bool(mods & Qt.KeyboardModifier.MetaModifier))


def encode_key(event):
    """Return the bytes to write to the PTY for a key press, or None."""
    return _encode(event.key(), event.text(), *modifier_flags(event))


def _modifier_param(ctrl, alt, shift, meta):
    """xterm modifier parameter (1 means 'no modifiers')."""
    n = 1
    if shift:
        n += 1
    if alt:
        n += 2
    if ctrl:
        n += 4
    if meta:
        n += 8
    return n


def _encode(key, text, ctrl, alt, shift, meta):
    # Keys with an xterm modifier channel: handle all combos here, with
    # Alt folded into the modifier number (Alt+Up -> CSI 1;3A, xterm style).
    mod = _modifier_param(ctrl, alt, shift, meta)
    if key in _ARROW_FINALS:
        letter = _ARROW_FINALS[key]
        return (f"\x1b[1;{mod}{letter}" if mod > 1 else f"\x1b[{letter}").encode()
    if key in _HOME_END:
        letter = _HOME_END[key]
        return (f"\x1b[1;{mod}{letter}" if mod > 1 else f"\x1b[{letter}").encode()
    if key in _TILDE_KEYS:
        num = _TILDE_KEYS[key]
        return (f"\x1b[{num};{mod}~" if mod > 1 else f"\x1b[{num}~").encode()
    if key in _SS3_FKEYS:
        letter = _SS3_FKEYS[key]
        return (f"\x1b[1;{mod}{letter}" if mod > 1 else f"\x1bO{letter}").encode()
    if key in _CSI_FKEYS:
        num = _CSI_FKEYS[key]
        return (f"\x1b[1;{mod}{num}~" if mod > 1 else f"\x1b[{num}~").encode()

    # Everything else: Alt becomes an ESC prefix.
    if alt:
        inner = _encode(key, text, ctrl, False, shift, meta)
        if inner:
            return b"\x1b" + inner
        # Qt suppresses text() while Alt is held; derive letters/space
        # from the key code so Alt+b still sends ESC b.
        if Qt.Key.Key_A <= key <= Qt.Key.Key_Z:
            ch = chr(key - Qt.Key.Key_A + (ord("A") if shift else ord("a")))
            return b"\x1b" + ch.encode()
        if key == Qt.Key.Key_Space:
            return b"\x1b "
        return None

    if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
        return b"\r"
    if key == Qt.Key.Key_Backspace:
        return b"\x08" if ctrl else b"\x7f"
    if key == Qt.Key.Key_Tab:
        return b"\x1b[Z" if shift else b"\t"
    if key == Qt.Key.Key_Escape:
        return b"\x1b"

    if ctrl:
        if Qt.Key.Key_A <= key <= Qt.Key.Key_Z:
            return bytes([key - Qt.Key.Key_A + 1])
        if key == Qt.Key.Key_Space:
            return b"\x00"
        if key == Qt.Key.Key_BracketLeft:
            return b"\x1b"
        if key == Qt.Key.Key_Backslash:
            return b"\x1c"

    if text and not ctrl and not meta:
        return text.encode("utf-8")
    return None