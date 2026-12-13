"""intro - the persistent black hole animation for the GUI frontend.

Singularitty opens with the ray-traced accretion-disk animation from
blackhole.py (the revised exact-geodesic engine: precomputed Schwarzschild
lens map, blackbody disk, stars, photon ring) painted into the top rows
of the terminal. Unlike a splash screen, the animation is a first-class,
living part of the screen model:

* It keeps animating (a fresh frame every tick) for as long as any of
  it is in view.
* The shell is already running; its prompt is drawn at the bottom of the
  screen and the terminal is fully usable immediately — the animation
  and the shell occupy disjoint rows and never fight over content.
* As command output scrolls the screen up, the animation scrolls away
  with it: ``Animation.tick()`` re-paints the still-visible slice of the
  disk (tracked via the scrollback offset, ``len(screen.history.top)``
  minus the baseline recorded at ``start()``) and returns ``False`` —
  permanently stopping the animation — once the disk has fully scrolled
  out of view. On the way out it purges its rows from the scrollback, so
  scrolling back up never reveals frozen animation frames.
* If anything else draws over the animation region (full-screen apps
  like vim/less, a screen clear), the next tick detects that the region
  no longer holds the frame we painted and stops the animation, leaving
  the terminal in full control of the window. A window resize does not
  kill it: ``rescale()`` rebuilds the scene for the new geometry and
  transplants the simulation state, so the disk keeps turning (the
  tick's geometry check remains only as a safety net).

Painting writes cells directly into the pyte screen (one ``Char`` per
cell: the simulation's ASCII character with its truecolor hex
foreground) — feeding thousands of SGR escapes through pyte's parser at
animation rates would be far slower. The engine is cheap per frame
(the ray tracing happens once, in a cached ``blackhole.LensMap``), so
the timer can keep the animation at real time even on modest hardware:
``tick()`` steps the simulation up to the wall-clock frame it should be
at, capped to a bounded catch-up so a slow (or previously hidden)
window converges instead of spiralling.

This module also provides the shared pieces the ``clear`` collapse
animation (collapse.py) builds on: the ``ScreenAnimation`` base class
(start/tick lifecycle, catch-up stepping, region-intactness checking),
``paint_frame``, ``scene_args`` and the hex-color cache.
"""

import time
from collections import deque
from types import SimpleNamespace

import blackhole
from pyte.screens import Char

DEFAULT_FPS = 24.0

# Animation sizing: the disk covers a generous fraction of the screen so
# it reads as part of the terminal, not a banner. The cap keeps the
# lens-map cost bounded on very tall windows; the floor keeps small
# screens from getting a token strip.
ANIM_HEIGHT_FRACTION = 0.8
MIN_ANIM_ROWS = 12
MAX_ANIM_ROWS = 24

# Bounded catch-up: at most this many simulation steps per tick, so a
# slow or previously-hidden window converges to real time instead of
# stalling the event loop.
MAX_CATCHUP_STEPS = 8


def scene_args(fps=DEFAULT_FPS, elevation=blackhole.DEFAULT_ELEVATION,
               speed=12.0, intro=1.5, grow=4.0, linger=6.0, seed=1,
               no_stars=False):
    """The argparse-style namespace ``blackhole.Scene`` expects.

    Mirrors the defaults of blackhole.py's own ``main()``; callers
    override the timeline knobs they care about.
    """
    return SimpleNamespace(elevation=elevation, speed=speed, fps=fps,
                           intro=intro, grow=grow, linger=linger,
                           seed=seed, no_stars=no_stars)


# Precomputed lookup so the per-cell paint loop is pure indexing:
# (r, g, b) -> lowercase "rrggbb" hex for the pyte Char foreground.
_HEX_CACHE = {}


def hex_color(r, g, b):
    key = (r, g, b)
    s = _HEX_CACHE.get(key)
    if s is None:
        s = "%02x%02x%02x" % key
        _HEX_CACHE[key] = s
    return s


def paint_frame(screen, chars, cols, offset=0, max_rows=None):
    """Write simulation frame rows ``chars[offset:]`` into the top of ``screen``.

    ``chars`` is the (ny, nx) uint8 ASCII array and ``cols`` the (ny, nx, 3)
    uint8 RGB array returned by ``blackhole.Scene.step()``. ``offset`` is
    how many image rows have scrolled off the top of the screen since the
    frame was rendered: buffer row ``y`` receives image row ``y + offset``.
    ``max_rows`` limits how many buffer rows are written (the collapse
    animation uses it to spare the bottom row for the shell prompt).
    Cells are written straight into the screen buffer; nothing scrolls,
    so the animation stays pinned to the rows it occupies.
    """
    max_y = min(chars.shape[0] - offset, screen.lines)
    if max_rows is not None:
        max_y = min(max_y, max_rows)
    max_x = min(chars.shape[1], screen.columns)
    for y in range(max_y):
        crow = chars[y + offset].tolist()
        irow = cols[y + offset].tolist()
        line = screen.buffer[y]
        for x in range(max_x):
            r, g, b = irow[x]
            line[x] = Char(chr(crow[x]), fg=hex_color(r, g, b), bg="default")


class ScreenAnimation:
    """Shared lifecycle for animations painted into a pyte screen.

    An animation owns buffer rows ``0 .. _rows - 1`` (fixed at
    ``start()``) and follows one contract, shared by the startup intro
    (``Animation`` below) and the ``clear`` collapse
    (``collapse.CollapseAnimation``):

    * ``start()`` builds the scene (``_build_scene()``), paints frame 0
      and parks the cursor on the bottom row so the shell's prompt lands
      there. Returns ``False`` if the screen is too small to host it.
    * ``tick()`` renders and paints one frame; it returns ``False`` --
      and sets ``active = False`` for good -- when the animation has
      scrolled fully out of view (``_scroll_offset() >= _rows``), when
      its region has been overwritten by other content, or (safety net)
      when the geometry changed without ``rescale()`` being called. It
      never resurrects itself. When it stops, the animation's rows are
      purged from the scrollback (``_purge_history()``): what scrolled
      off is a frozen copy of the last painted frame, dead art nobody
      asked to keep, so scrolling back up after the animation is gone
      shows the terminal's real history instead of the disk.
    * ``rescale()`` adapts the animation to a resized screen: the
      engine's state is resolution-independent (particles in physical
      3-D coordinates, the presence field in polar bins, time as a
      frame counter), so the scene is rebuilt for the new grid and the
      old state transplanted -- the simulation resumes exactly where it
      paused instead of restarting.

    Subclasses provide ``_build_scene()`` (set ``self._scene`` and
    ``self._rows``; return ``False`` to refuse) and may override
    ``_scroll_offset()`` (default: rows scrolled off the top, counted
    from zero).
    """

    def __init__(self, screen, fps=DEFAULT_FPS,
                 elevation=blackhole.DEFAULT_ELEVATION):
        self.screen = screen
        self.fps = fps
        self.elevation = elevation
        self.active = False
        self._start = 0.0         # perf_counter at start(); frames are
        self._scene = None        # time-based so slow machines stay in step
        self._rows = 0            # buffer rows this animation owns (at start)
        self._geometry = None     # (lines, columns) the frame was painted for
        self._last = None         # last painted (chars, cols) for the check
        self._history_base = None  # len(history.top) at start(): the rows
        # appended after it are this animation's (see _purge_history)

    # -- subclass hooks ------------------------------------------------------

    def _build_scene(self):
        """Build ``self._scene`` and set ``self._rows``. False: refuse."""
        raise NotImplementedError

    def _scroll_offset(self):
        """Image rows scrolled off the top since the frame was painted."""
        return len(self.screen.history.top) - (self._history_base or 0)

    # -- lifecycle ---------------------------------------------------------

    def start(self):
        """Paint the first frame and park the cursor for the shell prompt.

        Returns ``False`` (animation stays inactive) if the screen is too
        small to host it. On success the cursor sits on the bottom row,
        so the shell's buffered prompt lands there when it is first fed.
        """
        self._geometry = (self.screen.lines, self.screen.columns)
        if not self._build_scene():
            return False
        self._start = time.perf_counter()
        # Scrollback baseline: the animation's rows are the entries that
        # get appended after this point as the screen scrolls (purge).
        self._history_base = len(self.screen.history.top)
        self._render_and_paint(0)
        self.screen.cursor.x = 0
        self.screen.cursor.y = self.screen.lines - 1
        self.active = True
        return True

    def tick(self):
        """Render and paint the next frame. Returns ``True`` if still running.

        Call once per animation frame (e.g. from a QTimer). The caller
        should repaint the screen afterwards; ``False`` means the
        animation is over and the driver can stop calling.
        """
        if not self.active:
            return False
        if (self.screen.lines, self.screen.columns) != self._geometry:
            # Resized: the frame no longer fits the geometry it was
            # painted for. Stop rather than fight the new layout.
            self._purge_history()
            self.active = False
            return False
        offset = self._scroll_offset()
        if offset >= self._rows:
            # Scrolled fully out of view: nothing left to animate.
            self._purge_history()
            self.active = False
            return False
        if not self._region_intact(offset):
            # Something else drew over the animation rows (full-screen
            # app, screen clear, ...). Yield the window to the terminal.
            self._purge_history()
            self.active = False
            return False
        self._render_and_paint(offset)
        return True

    def rescale(self):
        """Rebuild the animation for the screen's current geometry.

        Called by the GUI's resize commit, after the screen (and its
        reflowed content) is already at the new size. The engine keeps
        its state in resolution-independent form -- ``Infall`` particles
        in physical 3-D coordinates (the camera is only used to place
        them initially and to project them when rendering), the
        disk-presence field in polar bins, and time as a plain frame
        counter -- so the scene is rebuilt for the new grid via
        ``_build_scene()`` and the old state (``frame``, ``pgrid``,
        ``t_end``, and the particle system itself) is transplanted into
        it. The simulation then resumes exactly where it paused: the
        disk keeps turning at the new resolution, no restart. The only
        genuinely new piece is the per-geometry lens map, which
        ``blackhole.get_lens`` caches (~40 ms per new size, once).

        This does *not* purge the scrollback: once a resize reflow has
        re-wrapped ``history.top``, the animation's old-geometry frames
        can no longer be told apart from re-wrapped shell text, so the
        GUI calls ``purge_history()`` *before* the reflow (frames that
        already scrolled off may remain -- a bounded, documented
        artifact). The baseline is re-recorded here so the purge and
        scroll-out accounting stay correct across the resize. Returns
        ``False`` -- and stops the animation for good -- when the new
        geometry is too small to host it (subclass ``_build_scene``
        refuses). A no-op returning ``True`` when nothing changed.
        """
        if not self.active:
            return False
        geometry = (self.screen.lines, self.screen.columns)
        if geometry == self._geometry:
            return True
        old_scene = self._scene
        if not self._build_scene():
            self.active = False
            return False
        new_scene = self._scene
        new_scene.frame = old_scene.frame
        new_scene.pgrid = old_scene.pgrid
        new_scene.t_end = old_scene.t_end
        if hasattr(old_scene, "t_release"):
            new_scene.t_release = old_scene.t_release
        new_scene.sim = old_scene.sim
        if new_scene.sim is not None:
            # Infall keeps a camera reference; it is only ever used for
            # rendering-side projection, so point it at the new scene's.
            new_scene.sim.cam = new_scene.cam
        self._geometry = geometry
        self._history_base = len(self.screen.history.top)
        self._render_and_paint(0)
        # Re-park the cursor on the new bottom row, like start() does.
        # Without this the cursor stays on the old bottom row -- which
        # the taller screen turns into an animation row -- and the
        # shell's next prompt lands inside the frame, tripping the
        # region-intact check. (Cost: a prompt drawn before the resize
        # sits in the band the frame repaints over; the shell redraws
        # it on the next line.)
        self.screen.cursor.x = 0
        self.screen.cursor.y = self.screen.lines - 1
        return True

    def purge_history(self):
        """Remove this animation's rows from the scrollback (public).

        The GUI calls this before a resize reflow rewrites
        ``history.top``: afterwards the animation's old-geometry frames
        are merged into re-wrapped shell text and can no longer be
        identified, so this is the last moment they can be cleaned up.
        Idempotent in practice -- ``rescale()`` re-baselines right
        after, and every stop path purges exactly once.
        """
        self._purge_history()

    # -- internals ---------------------------------------------------------

    def _purge_history(self):
        """Remove the animation's rows from the scrollback.

        Rows that scrolled off during the animation's life are frozen
        copies of frames it painted -- dead art nobody asked to keep --
        so after the animation is gone, scrolling back up should show
        the terminal's real history, not the disk. The animation owns
        buffer rows ``0 .. _rows-1`` at start and rows leave the screen
        top-first, so its rows are exactly the ``_rows`` entries (at
        most) appended right after ``_history_base``; real content that
        scrolled off after them stays. Called on every stop path.
        """
        top = self.screen.history.top
        base = self._history_base or 0
        count = min(len(top) - base, self._rows)
        if count <= 0:
            return
        rows = list(top)            # deque has no slice deletion
        del rows[base:base + count]
        self.screen.history = self.screen.history._replace(
            top=deque(rows, maxlen=top.maxlen))

    def _render_and_paint(self, offset):
        # Step the simulation up to the wall-clock frame it should be at
        # (bounded catch-up), then paint the resulting frame, sparing the
        # rows this animation does not own.
        target = int((time.perf_counter() - self._start) * self.fps)
        frame = None
        steps = 0
        while self._scene.frame < target and steps < MAX_CATCHUP_STEPS:
            frame = self._scene.step()
            steps += 1
        if frame is None:
            frame = self._scene.step()
        chars, cols = frame
        self._last = (chars, cols)
        paint_frame(self.screen, chars, cols, offset=offset,
                    max_rows=self._rows - offset)

    def _region_intact(self, offset):
        """True while the owned rows still hold the frame we last painted.

        With ``offset`` rows having scrolled off the top, buffer row
        ``y`` must still contain the cell painted for image row
        ``y + offset``. Any difference means other content wrote over
        the animation. Only the still-visible slice of the owned region
        counts (buffer rows ``0 .. _rows - offset - 1``): rows below
        that hold shell content that rose into the region.
        """
        chars, cols = self._last
        screen = self.screen
        max_y = min(self._rows - offset, screen.lines)
        max_x = min(chars.shape[1], screen.columns)
        for y in range(max_y):
            crow = chars[y + offset].tolist()
            irow = cols[y + offset].tolist()
            line = screen.buffer[y]
            for x in range(max_x):
                r, g, b = irow[x]
                if line[x] != Char(chr(crow[x]), fg=hex_color(r, g, b),
                                   bg="default"):
                    return False
        return True


class Animation(ScreenAnimation):
    """The startup black hole animation, painted into the top of a screen.

    Usage::

        anim = Animation(session.screen)
        if anim.start():          # paints frame 0, parks the cursor below
            ...                   # (GUI: drive tick() from a QTimer)
            alive = anim.tick()   # per frame; False once it must stop

    The lifecycle contract (start/tick, stop conditions) lives in the
    ``ScreenAnimation`` base; this subclass only decides how tall the
    animation is and builds the ambient-disk scene.
    """

    def __init__(self, screen, fps=DEFAULT_FPS,
                 elevation=blackhole.DEFAULT_ELEVATION,
                 max_rows=MAX_ANIM_ROWS, text=None):
        super().__init__(screen, fps, elevation)
        self.max_rows = max_rows
        self.text = text          # None: ambient disk only (the startup look)

    def _build_scene(self):
        self._rows = self._compute_height()
        if self._rows < 1 or self.screen.columns < 1:
            return False
        nx, ny = self.screen.columns, self._rows
        cam = blackhole.Camera(nx, ny, self.elevation)
        args = scene_args(fps=self.fps, elevation=self.elevation)
        self._scene = blackhole.Scene(
            nx, ny, args, self.text, lens=blackhole.get_lens(cam, self.elevation))
        return True

    def _compute_height(self):
        """Rows the animation should occupy: a fraction of the screen,
        bounded by the floor, the hard cap, and the last row (reserved
        for the shell prompt)."""
        lines = self.screen.lines
        wanted = max(MIN_ANIM_ROWS, int(lines * ANIM_HEIGHT_FRACTION))
        return min(lines - 1, self.max_rows, wanted)
