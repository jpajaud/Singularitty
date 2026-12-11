#!/usr/bin/env python3
"""End-to-end smoke test for term.py.

Spawns term.py inside a pseudo-terminal (standing in for a real terminal
window), then drives it like a user would: types commands, checks output,
sends SIGINT, resizes the window, runs full-screen programs (less, vim),
and verifies a clean exit.

Usage:
    .venv/bin/python smoke_test.py
"""

import fcntl
import os
import pty
import select
import struct
import sys
import tempfile
import termios
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TIMEOUT = 15


class Emulator:
    """A handle on term.py running inside our own PTY."""

    def __init__(self, cols=80, rows=24):
        self.master, slave = pty.openpty()
        fcntl.ioctl(self.master, termios.TIOCSWINSZ,
                    struct.pack("HHHH", rows, cols, 0, 0))
        self.pid = os.fork()
        if self.pid == 0:
            # Child: become term.py's "terminal window".
            os.close(self.master)
            os.setsid()
            fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
            os.dup2(slave, 0)
            os.dup2(slave, 1)
            os.dup2(slave, 2)
            if slave > 2:
                os.close(slave)
            os.execv(sys.executable,
                     [sys.executable, os.path.join(HERE, "term.py")])
            os._exit(127)
        os.close(slave)

    def send(self, text):
        os.write(self.master, text.encode("utf-8"))

    def wait_idle(self, quiet=0.6, timeout=TIMEOUT):
        """Wait until the shell stops producing output (prompt is up).

        Input typed while bash is still starting up is discarded by
        readline's typeahead flush, so tests must wait for the shell to
        go quiet before sending commands.
        """
        buf = b""
        deadline = time.monotonic() + timeout
        last = time.monotonic()
        while True:
            now = time.monotonic()
            if buf and now - last >= quiet:
                return buf
            if now >= deadline:
                raise AssertionError(
                    f"timeout waiting for idle shell; tail: {buf[-200:]!r}")
            ready, _, _ = select.select(
                [self.master], [], [], min(0.1, deadline - now))
            if not ready:
                continue
            try:
                chunk = os.read(self.master, 65536)
            except OSError:
                chunk = b""
            if not chunk:
                raise AssertionError("term.py exited while waiting for shell")
            buf += chunk
            last = time.monotonic()

    def read_until(self, needle, timeout=TIMEOUT):
        buf = b""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    f"timeout waiting for {needle!r}; tail of output: {buf[-400:]!r}")
            ready, _, _ = select.select([self.master], [], [], remaining)
            if not ready:
                continue
            try:
                chunk = os.read(self.master, 65536)
            except OSError:
                chunk = b""
            if not chunk:
                raise AssertionError(
                    f"term.py exited while waiting for {needle!r}; "
                    f"tail of output: {buf[-400:]!r}")
            buf += chunk
            if needle in buf:
                return buf

    def resize(self, cols, rows):
        fcntl.ioctl(self.master, termios.TIOCSWINSZ,
                    struct.pack("HHHH", rows, cols, 0, 0))

    def alive(self):
        try:
            done, _ = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            return False
        return done == 0

    def wait_exit(self, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self.master], [], [], 0.5)
            if not ready:
                continue
            try:
                if not os.read(self.master, 65536):
                    break
            except OSError:
                break
        try:
            os.close(self.master)
        except OSError:
            pass
        _, status = os.waitpid(self.pid, 0)
        return os.waitstatus_to_exitcode(status)


def write_tmpfile(content):
    fd, path = tempfile.mkstemp(prefix="term_smoke_")
    with os.fdopen(fd, "w") as f:
        f.write(content)
    return path


# -- tests -------------------------------------------------------------------
# Each test uses a marker that can only appear in a command's *output*,
# never in the echoed input line (the PTY echoes what we type).

def test_plain_output(em):
    em.send("echo smoke-echo-ok | tr a-z A-Z\r")
    em.read_until(b"SMOKE-ECHO-OK")


def test_utf8_output(em):
    # printf octal escapes -> raw UTF-8 bytes on the output side only.
    # caf\303\251 = "cafe-acute", \344\275\240\345\245\275 = CJK chars.
    em.send("printf 'caf\\303\\251\\344\\275\\240\\345\\245\\275\\n'\r")
    em.read_until("café你好".encode("utf-8"))


def test_utf8_input(em):
    # "café" is typed as UTF-8; tr flips the byte for 'a' so the output
    # ("cAf" + acute-e) differs from the echoed input line.
    em.send("echo café | tr a A\r")
    em.read_until(b"cAf\xc3\xa9")


def test_color_render(em):
    # Rendered frames must carry SGR codes for colored output, proving the
    # escape was parsed and the text survived intact. The exact emission
    # format is pinned here on purpose (see render_ansi.py conventions).
    # Note: a plain-text marker would match the echoed input line, so the
    # SGR prefix is part of the needle (see DESIGN_NOTES.md, P9).
    em.send("printf '\\033[31mREDMARK\\033[0m\\n'\r")
    em.read_until(b"\x1b[31;49mREDMARK")


def test_sigint(em):
    em.send("sleep 5\r")
    time.sleep(0.3)
    em.send("\x03")  # Ctrl+C -> SIGINT to the foreground job
    time.sleep(0.2)
    em.send("echo int-ok | tr a-z A-Z\r")
    em.read_until(b"INT-OK", timeout=3)


def test_resize(em):
    em.resize(40, 10)
    time.sleep(0.3)  # let term.py process SIGWINCH and propagate the size
    em.send("stty size\r")
    em.read_until(b"10 40")
    em.resize(80, 24)
    time.sleep(0.2)


def test_less(em):
    path = write_tmpfile("line one\nline two\nline three\n")
    try:
        em.send(f"less {path}\r")
        time.sleep(0.6)
        em.send("q")  # quit less
        time.sleep(0.4)
        em.send("echo less-done | tr a-z A-Z\r")
        em.read_until(b"LESS-DONE", timeout=8)
    finally:
        os.unlink(path)


def test_vim(em):
    path = write_tmpfile("")
    try:
        em.send(f"vim -u NONE -i NONE -n {path}\r")
        time.sleep(1.2)  # vim startup
        em.send("iline1-edited\x1b:wq\r")  # insert, ESC, write+quit
        time.sleep(0.8)
        em.send("echo vim-done | tr a-z A-Z\r")
        em.read_until(b"VIM-DONE", timeout=8)
        with open(path, "rb") as f:
            content = f.read()
        assert b"line1-edited" in content, f"vim file content: {content!r}"
    finally:
        os.unlink(path)


def test_clean_exit(em):
    em.send("exit\r")
    code = em.wait_exit()
    assert code == 0, f"term.py exit code {code}, expected 0"


TESTS = [
    ("plain command output", test_plain_output),
    ("UTF-8 output (pyte decode + render)", test_utf8_output),
    ("UTF-8 input passthrough", test_utf8_input),
    ("color/SGR rendering", test_color_render),
    ("Ctrl+C sends SIGINT to shell job", test_sigint),
    ("window resize propagation", test_resize),
    ("full-screen app: less", test_less),
    ("full-screen app: vim", test_vim),
    ("clean exit", test_clean_exit),
]


def main():
    em = Emulator()
    em.wait_idle()
    passed = 0
    for name, fn in TESTS:
        try:
            fn(em)
        except Exception as exc:
            print(f"FAIL  {name}: {exc}")
            if not em.alive():
                print("      (term.py is no longer running; aborting)")
                return 1
            # term.py survived; keep going with the remaining tests
            continue
        print(f"ok    {name}")
        passed += 1
    print(f"\n{passed}/{len(TESTS)} passed")
    return 0 if passed == len(TESTS) else 1


if __name__ == "__main__":
    sys.exit(main())