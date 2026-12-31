"""Algorithm Competition Assistant - unified child process lifecycle.

One place for:
* hidden console startup info on Windows;
* per-spawn Windows error mode (no WER crash dialog), serialized across threads
  because SetErrorMode() is process-wide, and always restored afterwards;
* poll() guards before any kill and safe process-group cleanup on POSIX (never
  signal the plugin host's own process group);
* exact per-child peak RSS on POSIX via wait4(2) rusage, plus OS peak polling on
  Windows, without fighting Popen.wait()/poll().

Pure standard library, Python 3.8 and 3.14 compatible. Every OS-level branch uses
``os.name`` / ``sys.platform``, never ``sublime.platform()`` (tests fake the latter).
"""

import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import nullcontext

_SEM_FAILCRITICALERRORS = 0x0001
_SEM_NOGPFAULTERRORBOX = 0x0002
_SEM_NOOPENFILEERRORBOX = 0x8000
_HIDE_WER_MODE = (_SEM_FAILCRITICALERRORS | _SEM_NOGPFAULTERRORBOX
                  | _SEM_NOOPENFILEERRORBOX)

# SetErrorMode is process-wide on Windows: without serializing the whole
# SetErrorMode -> Popen -> restore window, two concurrent spawns can restore the
# wrong value and leave Sublime's own error mode changed for the whole session.
_ERROR_MODE_LOCK = threading.RLock()
_FALLBACK = object()

# Captured at import time: tests may temporarily swap subprocess.Popen for a
# counting wrapper, and isinstance() needs the real class, not the wrapper.
_REAL_POPEN = subprocess.Popen if isinstance(subprocess.Popen, type) else None


def is_popen(proc):
    """True when proc is a real subprocess.Popen instance."""
    return _REAL_POPEN is not None and isinstance(proc, _REAL_POPEN)


def _is_windows():
    """Real OS check (indirect so cross-platform unit tests can stub it)."""
    return os.name == 'nt'


def sublime_platform():
    """The platform tag, kept for callers that only want a label."""
    try:
        import sublime
        return sublime.platform()
    except Exception:
        return 'windows' if os.name == 'nt' else ('osx' if sys.platform == 'darwin' else 'linux')


def hidden_startupinfo():
    """STARTUPINFO that keeps helper consoles from flashing on Windows."""
    if os.name != 'nt':
        return None
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        return si
    except Exception:
        return None


def _set_error_mode(mode):
    """Call kernel32.SetErrorMode (separate function so tests can stub it)."""
    import ctypes
    return ctypes.windll.kernel32.SetErrorMode(mode)


class ChildErrorMode(object):
    """Context manager: children spawned inside inherit no WER dialog mode.

    On Windows a re-entrant process-wide lock covers save -> set -> Popen ->
    restore, so concurrent worker threads cannot interleave restores or leave
    Sublime's own error mode set to _HIDE_WER_MODE. POSIX is a no-op.
    """

    __slots__ = ('_old', '_active', '_locked')

    def __init__(self):
        self._old = None
        self._active = False
        self._locked = False

    def __enter__(self):
        if not _is_windows():
            return self
        _ERROR_MODE_LOCK.acquire()
        self._locked = True
        try:
            self._old = _set_error_mode(_HIDE_WER_MODE)
            self._active = True
        except Exception:
            self._active = False
            self._locked = False
            _ERROR_MODE_LOCK.release()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._locked:
            try:
                if self._active and self._old is not None:
                    _set_error_mode(self._old)
            except Exception:
                pass
            finally:
                self._active = False
                self._locked = False
                _ERROR_MODE_LOCK.release()
        return False


def popen(args, **kwargs):
    """subprocess.Popen with hidden console and no-WER error mode.

    Also records the child's own POSIX process-group id when the caller asked
    for ``start_new_session=True``: that id stays safe to clean up even after
    the session leader itself exits and its PID is reused.
    """
    startupinfo = kwargs.pop('startupinfo', None) or hidden_startupinfo()
    own_session = bool(kwargs.get('start_new_session')) and os.name != 'nt'
    with ChildErrorMode():
        proc = subprocess.Popen(args, startupinfo=startupinfo, **kwargs)
    if own_session:
        try:
            proc._cph_own_pgid = proc.pid
            proc._cph_pgid = proc.pid
        except Exception:
            pass
    return proc


def _status_to_exitcode(status):
    """Shell-style exit code from a wait(2) status (works on Python 3.8)."""
    if os.WIFSIGNALED(status):
        return -os.WTERMSIG(status)
    if os.WIFEXITED(status):
        return os.WEXITSTATUS(status)
    return status


def _wait4_once(proc):
    try:
        pid, status, usage = os.wait4(proc.pid, os.WNOHANG)
    except (ChildProcessError, OSError, AttributeError):
        return _FALLBACK
    if pid == 0:
        return None
    try:
        proc.returncode = _status_to_exitcode(status)
    except Exception:
        return _FALLBACK
    rss = getattr(usage, 'ru_maxrss', 0) or 0
    # Linux reports ru_maxrss in KiB, macOS in bytes.
    proc._cph_peak_rss_bytes = int(rss if sys.platform == 'darwin' else rss * 1024)
    return proc.returncode


def poll_proc(proc):
    """Reap-aware poll: like proc.poll(), and on POSIX captures rusage peak RSS.

    Uses os.wait4(WNOHANG) under Popen's own _waitpid_lock, then records
    ``proc.returncode`` so subsequent Popen.wait()/poll() calls return it
    without waiting again. Never deadlocks with a concurrent Popen.wait().
    """
    if proc is None:
        return None
    if (os.name != 'nt' and is_popen(proc)
            and getattr(proc, 'returncode', None) is None
            and hasattr(os, 'wait4')):
        lock = getattr(proc, '_waitpid_lock', None)
        ctx = lock if lock is not None else nullcontext()
        with ctx:
            if getattr(proc, 'returncode', None) is not None:
                return proc.returncode
            result = _wait4_once(proc)
        if result is not _FALLBACK:
            return result
    try:
        return proc.poll()
    except Exception:
        return getattr(proc, 'returncode', None)


def wait_proc(proc, timeout=None):
    """Wait until proc exits or timeout seconds pass; return exit code or None."""
    if proc is None:
        return None
    deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
    while True:
        rc = poll_proc(proc)
        if rc is not None:
            return rc
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            return None
        delay = 0.005
        if deadline is not None:
            delay = min(delay, max(0.0, deadline - now))
        time.sleep(max(0.001, delay))


def peak_rss_bytes(proc):
    """Exact per-child peak RSS captured by wait4 on POSIX (0 when unknown)."""
    try:
        return int(getattr(proc, '_cph_peak_rss_bytes', 0) or 0)
    except Exception:
        return 0


def _host_pgid():
    try:
        return os.getpgrp()
    except Exception:
        return -1


def _valid_group(pgid):
    return bool(isinstance(pgid, int) and pgid > 1 and pgid != _host_pgid())


def _safe_pgid(proc):
    """A POSIX process group safe to signal, or None.

    Either the recorded own-session group of this child, or a live group whose
    leader really is this child (pgid == pid). Never the plugin host's group.
    """
    if os.name == 'nt' or proc is None:
        return None
    recorded = getattr(proc, '_cph_own_pgid', None)
    if _valid_group(recorded):
        return recorded
    pid = getattr(proc, 'pid', None)
    if not pid:
        return None
    try:
        pgid = os.getpgid(pid)
    except Exception:
        return None
    return pgid if (pgid == pid and _valid_group(pgid)) else None


def _group_exists(pgid):
    if not _valid_group(pgid):
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _signal_group(pgid, sig):
    """Signal pgid only after verifying it is not our own/host group."""
    if not _valid_group(pgid):
        return False
    try:
        os.killpg(pgid, sig)
        return True
    except Exception:
        return False


def cleanup_session(proc):
    """Kill leftover members of a child's own recorded POSIX session group.

    Safe after the leader exited (grandchildren can hold stdout open); never
    touches a process that was not spawned with start_new_session=True here.
    """
    if os.name == 'nt' or proc is None:
        return
    pgid = getattr(proc, '_cph_own_pgid', None)
    if _valid_group(pgid):
        _signal_group(pgid, signal.SIGKILL)


def _win_taskkill(proc):
    pid = getattr(proc, 'pid', None)
    if not pid:
        return False
    killer = None
    try:
        with ChildErrorMode():
            killer = subprocess.Popen(
                ['taskkill', '/F', '/T', '/PID', str(pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                startupinfo=hidden_startupinfo())
        try:
            return killer.wait(timeout=3) == 0
        except subprocess.TimeoutExpired:
            try:
                killer.kill()
            except Exception:
                pass
            return False
    except Exception:
        return False


def _reap_wait(proc, timeout=2.0):
    try:
        if os.name != 'nt':
            # Reap leader if still alive; grandchildren are not our children.
            wait_proc(proc, timeout)
        else:
            proc.wait(timeout=timeout)
    except Exception:
        pass


def kill_tree(proc, grace=0.0):
    """Kill a live process and its tree/group, bounded and never raising.

    Guarded by poll() first so an already-exited PID is never handed to
    taskkill/kill (PID reuse). ``grace`` > 0 sends SIGTERM on POSIX first and
    escalates to SIGKILL if the group or process ignores it; the recorded group
    id is used for group signals so a leader exiting mid-grace cannot turn the
    kill into a no-op or a host-group kill. On Windows taskkill failure always
    falls back to proc.kill().
    """
    if proc is None:
        return
    try:
        if poll_proc(proc) is not None:
            return
    except Exception:
        pass
    if os.name == 'nt':
        _win_taskkill(proc)
        if poll_proc(proc) is None:
            try:
                proc.kill()
            except Exception:
                pass
        _reap_wait(proc, 2.0)
        return

    pgid = _safe_pgid(proc)
    if grace and grace > 0:
        signaled = _signal_group(pgid, signal.SIGTERM) if pgid else False
        if not signaled and poll_proc(proc) is None:
            try:
                os.kill(proc.pid, signal.SIGTERM)
            except Exception:
                pass
        deadline = time.monotonic() + float(grace)
        while time.monotonic() < deadline:
            leader_gone = poll_proc(proc) is not None
            group_gone = (not _group_exists(pgid)) if pgid else leader_gone
            if leader_gone and group_gone:
                return
            time.sleep(0.02)
    _signal_group(pgid, signal.SIGKILL) if pgid else False
    if poll_proc(proc) is None:
        try:
            proc.kill()
        except Exception:
            pass
    # Any surviving grandchild in our own recorded session must not survive.
    cleanup_session(proc)
    _reap_wait(proc, 2.0)
