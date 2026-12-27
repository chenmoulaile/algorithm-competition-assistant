"""Process-lifecycle helpers shared by every runner.

The plugin starts child processes from six places (run, compile, checker,
interactor, gdb replay, doctor probes, stress). The Windows error-mode
handling and the "hide the console" startup info used to be copy-pasted into
each of them, and two of those copies forgot the WER suppression below.
Keeping them here makes the guarantee one place deep.
"""

import os
import subprocess


#: SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX
#: Without this a crashing child (access violation, divide by zero, abort)
#: pops a WER dialog and Windows keeps it alive ~4-5s before reaping it, so a
#: real RE was reported as TLE. The mode is per-process, so it is restored
#: right after Popen: only the spawn inherits it, Sublime itself does not keep
#: the flag.
_SEM_FAILCRITICALERRORS = 0x0001
_SEM_NOGPFAULTERRORBOX = 0x0002
_SEM_NOOPENFILEERRORBOX = 0x8000
_HIDE_WER_MODE = (_SEM_FAILCRITICALERRORS | _SEM_NOGPFAULTERRORBOX
                  | _SEM_NOOPENFILEERRORBOX)

#: Use SetErrorMode only. SetThreadErrorMode would also stop the *debugger*,
#: which is exactly what a Sublime plugin host running selectable code is
#: not allowed to change for the whole thread; SetErrorMode is the documented
#: process-default for children and is restored immediately after Popen.



def hidden_startupinfo():
    """STARTUPINFO that keeps helper consoles from flashing on Windows."""
    if sublime_platform() != 'windows':
        return None
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        return si
    except Exception:
        return None


def sublime_platform():
    """The platform tag, without importing sublime at module load."""
    try:
        import sublime
        return sublime.platform()
    except Exception:
        return 'windows' if os.name == 'nt' else ('osx' if os.name == 'posix' else os.name)


class ChildErrorMode(object):
    """Context manager: child processes started inside inherit no WER dialog.

    Use it around Popen (and nothing else):

        with ChildErrorMode():
            proc = subprocess.Popen(...)

    On POSIX it is a no-op; on Windows it saves the host's error mode, sets
    the no-dialog bits, and restores the saved value on exit, so Sublime's
    own error mode is unchanged outside the spawn.
    """

    __slots__ = ('_old', '_active')

    def __init__(self):
        self._old = None
        self._active = False

    def __enter__(self):
        if os.name != 'nt':
            return self
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            old = kernel32.SetErrorMode(_HIDE_WER_MODE)
            # SetErrorMode returns the previous mode.
            self._old = old
            self._active = True
        except Exception:
            self._active = False
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._active and self._old is not None:
            try:
                import ctypes
                ctypes.windll.kernel32.SetErrorMode(self._old)
            except Exception:
                pass
        self._active = False
        return False


def popen(args, **kwargs):
    """subprocess.Popen with the no-WER error mode applied around the spawn.

    Every process the plugin launches should go through this (or
    ChildErrorMode) so a crashing child is reaped at once and never blocks
    on Windows Error Reporting. startupinfo is always filled in (hidden
    console on Windows, None elsewhere), so a caller cannot forget it.
    """
    kwargs.setdefault('startupinfo', hidden_startupinfo())
    with ChildErrorMode():
        return subprocess.Popen(args, startupinfo=kwargs.pop('startupinfo'), **kwargs)


def kill_tree(proc):
    """Kill a process and its whole tree, bounded and never raising.

    With the poll guard from P0-3: a pid that has already exited must never
    be handed to taskkill/killpg (PID reuse would hit an unrelated process).
    """
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:
        pass
    pid = getattr(proc, 'pid', None)
    if os.name == 'nt':
        if pid:
            try:
                with ChildErrorMode():
                    subprocess.Popen(
                        ['taskkill', '/F', '/T', '/PID', str(pid)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        startupinfo=hidden_startupinfo()).wait(timeout=3)  # noqa: startupinfo
                return
            except Exception:
                pass
    else:
        try:
            import signal
            pgid = os.getpgid(pid)
            # Only take the group down when the child leads it; otherwise the
            # group is the plugin host and killpg would kill Sublime itself.
            if pgid == pid:
                os.killpg(pgid, signal.SIGKILL)
                return
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass
