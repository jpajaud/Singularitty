"""collapse - the `clear` black hole collapse for the GUI frontend.

When the user types ``clear``, every line on the screen -- the command
output *and* the prompt line itself -- is captured before the shell
erases it and fed into the black hole simulation from blackhole.py: the
text holds in place for a moment, then breaks loose, spirals into the
hole and settles into a rotating accretion disk built from the original
letters.

The pieces:

* ``capture_screen_text()`` -- plain-text snapshot of every screen row.
* ``LineTracker`` -- heuristic tracker of the line being typed; on Enter
  it reports whether the completed line was exactly ``clear``. This is
  the trigger gate: full-screen erases from other sources (vim/less
  startup, DECCOLM) never arm a collapse.
* ``CollapseAnimation`` -- paints the simulation over the whole window
  except the bottom row, which stays free for the fresh prompt line the
  shell prints after ``clear``. The captured lines map 1:1 onto the
  screen rows, so the text appears to break loose exactly where it was,
  and a new input line is always created at the very bottom -- no
  matter where the old one happened to be.

Like the startup intro (intro.py), the animation is painted directly
into the pyte screen buffer, keeps running from a QTimer, and stops for
good when its region is overwritten or -- per the persistent-disk design
-- when the whole animation has scrolled out of the window. A window
resize does *not* stop it: the shared ``intro.ScreenAnimation`` base
rescales the scene onto the new geometry and transplants the
simulation state (the captured letters keep their physical positions,
so they simply re-project at the new resolution). That whole lifecycle
lives in the base (the intro animation subclasses it too); this module
adds the collapse's scene, its scrollback re-baselining, and the
persistent disk: once every particle is swallowed the presence field
freezes (``_PersistInfall``), so the disk keeps glowing and rotating
until it scrolls away.
"""

import time

import blackhole
from PySide6.QtCore import Qt

from intro import DEFAULT_FPS, ScreenAnimation, paint_frame, scene_args

# Timeline tunables for the collapse (seconds). Shorter than the engine
# defaults: the text should read for a beat, then fall.
COLLAPSE_INTRO = 0.4     # static hold before gravity ramps up
COLLAPSE_GROW = 2.0      # hole-formation ramp
COLLAPSE_SPEED = 14.0    # simulation time scale (brisker than the 12 default)

# The word that triggers the collapse (compared after stripping).
CLEAR_COMMAND = "clear"


def capture_screen_text(screen):
    """Every line currently on screen as plain text (attributes dropped).

    Includes the prompt/input line: the collapse consumes the whole
    screen, and a fresh prompt line is created at the very bottom
    afterwards (CollapseAnimation parks the cursor there).
    """
    lines = []
    for y in range(screen.lines):
        row = screen.buffer[y]
        text = "".join(row[x].data for x in range(screen.columns))
        lines.append(text.rstrip())
    return lines


class LineTracker:
    """Heuristic tracker of the line being typed at the prompt.

    Fed every key event the GUI forwards to the shell. On Enter it
    returns ``True`` iff the completed line was exactly ``clear``
    (whitespace-trimmed) -- the arm signal for the collapse animation.
    Editing operations the tracker cannot model (history recall,
    completion, cursor motion, word deletion) put the line in an
    "unknown" state; Enter after unknown never triggers. Deliberately
    conservative: a missed collapse is just a normal clear, while a
    false one would eat the screen.
    """

    def __init__(self):
        self._line = ""

    def feed(self, key, text, ctrl=False, alt=False, meta=False):
        """Consume one key event; True when Enter completed `clear`."""
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            match = self._line is not None and self._line.strip() == CLEAR_COMMAND
            self._line = ""
            return match
        if key == Qt.Key.Key_Backspace:
            if ctrl:
                self._line = None          # delete-word: unmodelled
            elif self._line is not None:
                self._line = self._line[:-1]
            return False
        if ctrl or meta:
            # readline line-kills we can model; anything else is unknown
            if key in (Qt.Key.Key_C, Qt.Key.Key_U):
                self._line = ""
            else:
                self._line = None
            return False
        if alt:
            self._line = None              # ESC prefix: unmodelled
            return False
        if key == Qt.Key.Key_Tab:
            # Completion: the line can change arbitrarily. (Qt may report
            # text="\t" for Tab, so this must precede the text check.)
            self._line = None
            return False
        if text:
            if self._line is not None:
                self._line += text
            return False
        self._line = None                  # navigation / editing key
        return False


class _PersistInfall(blackhole.Infall):
    """Infall whose presence field freezes once every particle is gone.

    The scene's disk glow is driven by particle density; without this,
    the last swallowed letter would take the disk's light with it.
    Freezing the final presence grid lets the disk persist -- still
    rotating via the disk turbulence in ``Scene.shade_disk`` -- until
    the animation scrolls out of the window.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._frozen = None

    def presence(self):
        grid = super().presence()
        if self.count > 0:
            self._frozen = grid
            return grid
        return grid if self._frozen is None else self._frozen


class CollapseAnimation(ScreenAnimation):
    """The `clear` collapse: the whole screen falls into the black hole.

    Started from the GUI's erase hook when a full-screen erase arrives
    with a freshly armed ``clear`` keystroke. ``lines`` is the snapshot
    from ``capture_screen_text()`` taken when Enter was pressed.

    The start/tick lifecycle (and its stop conditions) comes from the
    ``intro.ScreenAnimation`` base; this subclass adds the two things
    the collapse needs on top:

    * a scene whose particles start exactly where the captured text
      was (``_build_scene`` / ``_layout``), owning every row except the
      bottom one (``_rows = lines - 1``, reserved for the fresh prompt);
    * scrollback re-baselining (``_scroll_offset``): the clear
      transaction can reset the scrollback underneath the animation,
      so offsets are counted from the first tick, not from zero.
    """

    def __init__(self, screen, lines, fps=DEFAULT_FPS,
                 elevation=blackhole.DEFAULT_ELEVATION):
        super().__init__(screen, fps, elevation)
        self.lines = list(lines)   # captured snapshot, one string per row

    # -- subclass hooks ------------------------------------------------------

    def _build_scene(self):
        screen = self.screen
        nx, ny = screen.columns, screen.lines
        if nx < 10 or ny < 4:
            # Too small to host a meaningful collapse.
            return False
        self._rows = ny - 1        # bottom row belongs to the fresh prompt
        args = scene_args(
            fps=self.fps, elevation=self.elevation,
            speed=COLLAPSE_SPEED, intro=COLLAPSE_INTRO, grow=COLLAPSE_GROW,
            seed=int(time.monotonic_ns() % (2 ** 31)))
        cam = blackhole.Camera(nx, ny, self.elevation)
        self._scene = blackhole.Scene(
            nx, ny, args, None,
            lens=blackhole.get_lens(cam, self.elevation))
        # Attach the particle system directly with the snapshot lines:
        # they map 1:1 onto the screen rows, so the text breaks loose
        # exactly where it was. (Scene.reset would instead re-wrap and
        # repeat free-form text via layout_text, moving the letters.)
        self._scene.sim = _PersistInfall(
            self._scene.cam, self._layout(nx, ny),
            args.speed, args.fps, self._scene.rng)
        return True

    def _scroll_offset(self):
        """Rows scrolled off since the animation started, re-baselined.

        The clear transaction (including any ESC[3J scrollback reset)
        can finish after ``start()`` recorded the baseline, so a reset
        underneath the animation (offset going negative) re-baselines
        against the reset scrollback instead of stopping.
        """
        offset = len(self.screen.history.top) - self._history_base
        if offset < 0:
            self._history_base = len(self.screen.history.top)
            offset = 0
        return offset

    # -- extras ----------------------------------------------------------------

    def repaint_current(self):
        """Repaint the last frame without advancing the simulation.

        The shell's ``clear`` emits more than one full-screen erase
        (``ESC[2J`` then ``ESC[3J``), and each erase wipes every row
        before the GUI's erase hook runs. The hook starts the animation
        on the first erase and calls this after any later erase in the
        same transaction, so the frame survives the whole sequence.
        """
        if not self.active or self._last is None:
            return
        offset = self._scroll_offset()
        if offset >= self._rows:
            return
        chars, cols = self._last
        paint_frame(self.screen, chars, cols, offset=offset,
                    max_rows=self._rows - offset)

    def _layout(self, nx, ny):
        """Snapshot rows as Infall input: as-is, padded to the grid.

        An empty screen falls back to the engine's built-in text so the
        effect still happens (there is nothing of the user's to consume).
        """
        lines = [ln.ljust(nx)[:nx] for ln in self.lines[:ny]]
        while len(lines) < ny:
            lines.append(" " * nx)
        if not any(ln.strip() for ln in lines):
            lines = blackhole.layout_text(blackhole.DEFAULT_TEXT, nx, ny)
        return lines