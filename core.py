"""core - shared terminal session machinery.

Owns the PTY, the child shell, and the pyte screen model. Frontends
(the TUI in ``term.py``, the GUI in ``gui.py``) drive a ``Session`` and
render its screen; they own input acquisition (raw-mode stdin vs. Qt key
events) and output painting.

Also defines ``TolerantScreen``: the pyte screen subclass that survives
pyte 0.8.2's dispatch quirks (see DESIGN_NOTES.md, P1/P2).
"""

import fcntl
import inspect
import os
import pty
import struct
import termios

import pyte

DEFAULT_COLS = 80
DEFAULT_ROWS = 24
CHILD_TERM = "xterm-256color"
SCROLLBACK = 1000


def winsize(rows: int, cols: int) -> bytes:
    """Pack a window size the way TIOCSWINSZ expects."""
    return struct.pack("HHHH", rows, cols, 0, 0)


def _tolerant_method(base_func):
    """Build a method wrapper that absorbs pyte's dispatch quirks.

    pyte 0.8.2 forwards every CSI parameter positionally and passes
    ``private=True`` for ``ESC [ ? ...`` sequences (vim sends e.g.
    ``ESC [ ? 4 m``). Most Screen handlers have strict signatures, so
    those calls raise TypeError. The wrapper drops keyword arguments the
    handler does not declare and truncates excess positional arguments,
    so an unknown sequence is ignored instead of crashing the emulator.
    """
    try:
        params = list(inspect.signature(base_func).parameters.values())
    except (TypeError, ValueError):
        params = None

    def method(self, *args, **kwargs):
        if params is not None:
            positional = [p for p in params
                          if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
            if positional and positional[0].name == "self":
                positional = positional[1:]  # self is already bound
            if not any(p.kind == p.VAR_POSITIONAL for p in params):
                # Slots already filled by keyword args cannot also take a
                # positional arg (e.g. erase_in_line(1, 2, private=True)
                # would bind 2 to *both* "private" slots).
                assignable = [p for p in positional if p.name not in kwargs]
                args = args[:len(assignable)]
            if not any(p.kind == p.VAR_KEYWORD for p in params):
                names = {p.name for p in params}
                kwargs = {k: v for k, v in kwargs.items() if k in names}
        return base_func(self, *args, **kwargs)

    method.__name__ = getattr(base_func, "__name__", "method")
    return method


def _build_tolerant_screen():
    """TolerantScreen = HistoryScreen with every stream event made tolerant."""
    namespace = {}
    for name in sorted(pyte.Stream.events):
        base = getattr(pyte.HistoryScreen, name, None)
        if callable(base):
            namespace[name] = _tolerant_method(base)

    # Frontend hook for display erases: the GUI uses it to spot the
    # full-screen erase a shell's `clear` emits (ESC[2J / ESC[3J) and start
    # the collapse animation. Optional per-instance callable
    # ``screen.erase_hook(screen, how)``; None (the default, and always in
    # the TUI frontend) is a no-op. Class-level rather than an instance
    # attribute because HistoryScreen re-wraps stream-event methods on
    # every attribute access.
    base_erase_display = namespace["erase_in_display"]

    def erase_in_display(self, how=0, *args, **kwargs):
        result = base_erase_display(self, how, *args, **kwargs)
        hook = getattr(self, "erase_hook", None)
        if hook is not None:
            hook(self, how)
        return result

    namespace["erase_in_display"] = erase_in_display
    return type("TolerantScreen", (pyte.HistoryScreen,), namespace)


TolerantScreen = _build_tolerant_screen()


class Session:
    """A shell running on a pseudo-terminal with a pyte screen model."""

    def __init__(self, shell=None, cols=DEFAULT_COLS, rows=DEFAULT_ROWS):
        self.shell = shell or os.environ.get("SHELL") or "/bin/sh"
        self.cols, self.rows = cols, rows
        self.screen = TolerantScreen(cols, rows, history=SCROLLBACK)
        # Answer terminal queries (cursor position ESC[6n, device status,
        # device attributes) like a real terminal: pyte builds the response
        # and hands it to write_process_input, which we route back to the
        # child's stdin via the PTY master.
        self.screen.write_process_input = self._send_response
        self.stream = pyte.ByteStream(self.screen)
        self.master_fd = -1
        self.child_pid = -1
        self._warned = False

    # -- lifecycle ----------------------------------------------------------

    def spawn(self):
        """Fork the shell onto a new pseudo-terminal. Call once."""
        pid, fd = pty.fork()
        if pid == 0:
            # Child: stdin/stdout/stderr are already attached to the PTY
            # slave and we are a session leader with it as controlling tty.
            env = os.environ.copy()
            env["TERM"] = CHILD_TERM
            try:
                os.execvpe(self.shell, [os.path.basename(self.shell)], env)
            except OSError as exc:
                os.write(2, f"singularitty: cannot start {self.shell}: {exc}\r\n".encode())
                os._exit(127)
        self.child_pid = pid
        self.master_fd = fd
        # Give the shell the right size from the very start.
        fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize(self.rows, self.cols))

    def read(self, size=65536):
        """Read shell output; raises OSError when the child is gone."""
        return os.read(self.master_fd, size)

    def write_input(self, data: bytes):
        """Write keystroke bytes to the shell's PTY."""
        os.write(self.master_fd, data)

    def _send_response(self, data: str):
        """Send a pyte-generated terminal response to the child process.

        Wired as ``screen.write_process_input``. pyte calls this with the
        reply to a terminal query (e.g. ``ESC[6n`` cursor-position report);
        writing it to the PTY master delivers it to the shell's stdin, the
        same way a real terminal emulator answers.
        """
        if self.master_fd >= 0:
            try:
                os.write(self.master_fd, data.encode("utf-8"))
            except OSError:
                pass

    def feed(self, data: bytes):
        """Parse shell output into the screen model.

        Data pyte cannot parse must not kill the session. pyte
        re-initializes its parser after such errors (see DESIGN_NOTES.md,
        P2), so feeding can simply continue.
        """
        try:
            self.stream.feed(data)
        except Exception as exc:
            self._warn(f"ignored unparseable terminal data: {exc!r}")

    def resize(self, rows: int, cols: int) -> bool:
        """Resize the screen model and the PTY. Returns True if changed.

        The kernel sends SIGWINCH to the shell's foreground process group
        when the master's window size is set; the child never gets a
        signal from us directly.
        """
        if rows <= 0 or cols <= 0 or (rows, cols) == (self.rows, self.cols):
            return False
        self.rows, self.cols = rows, cols
        self.screen.resize(rows, cols)
        try:
            fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, winsize(rows, cols))
        except OSError:
            pass
        return True

    def close(self):
        """Close the PTY and reap the child. Idempotent."""
        if self.master_fd >= 0:
            try:
                os.close(self.master_fd)
            except OSError:
                pass
            self.master_fd = -1
        if self.child_pid > 0:
            try:
                os.waitpid(self.child_pid, 0)
            except (ChildProcessError, InterruptedError):
                pass
            self.child_pid = -1

    def _warn(self, message: str):
        # Report the first parse failure only, so a flood of odd data
        # cannot fill the screen (or the log) with warnings.
        if not self._warned:
            self._warned = True
            try:
                os.write(2, f"singularitty: warning: {message}\r\n".encode())
            except OSError:
                pass