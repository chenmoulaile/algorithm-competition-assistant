"""Behavioral regression tests for docs/REFACTOR_SPEC.md P0-1..P0-7.

Real processes, real files, real threads; cross-platform on Windows, Linux and
macOS (uses <iostream>-only sources so Apple Clang/libc++ builds them too).

Run standalone:  python tests/test_p0.py
Run in suite:    called from tests/run_tests.py (every check goes to rt.check,
                 so P0 items count in the main suite total and CI annotations).
"""

import ctypes
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import run_tests as rt

FAILS = []
CHECKS = [0]
_SUITE_RT = None


def check(label, cond, detail=''):
    if _SUITE_RT is not None:
        _SUITE_RT.check(label, cond, detail)
        return
    CHECKS[0] += 1
    print('  %s %s %s' % ('ok  ' if cond else 'FAIL', label,
                          '' if cond else detail))
    if not cond:
        FAILS.append(label)


def _find_cxx():
    for name in ('g++', 'clang++', 'c++', 'g++.exe', 'clang++.exe'):
        found = shutil.which(name)
        if found:
            return found
    for guess in (r'D:\MSYS2\mingw64\bin\g++.exe',
                  r'C:\msys64\mingw64\bin\g++.exe',
                  r'C:\msys64\mingw64\bin\clang++.exe'):
        if os.path.isfile(guess):
            return guess
    return None


def _compile(cxx, tmp, name, source):
    src = os.path.join(tmp, name + '.cpp')
    exe = os.path.join(tmp, name + ('.exe' if os.name == 'nt' else ''))
    with io.open(src, 'w', encoding='utf-8') as f:
        f.write(source)
    proc = subprocess.run([cxx, '-O0', '-std=c++17', '-o', exe, src],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=90)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode('utf-8', 'replace'))
    return exe


def _build_fixtures(tmp, cxx):
    return {
        # Blocks on open stdin (manual paste); after EOF loops forever.
        'block': _compile(cxx, tmp, 'block', (
            '#include <iostream>\n'
            'int main(){ int x; while (std::cin >> x) {} for(;;){} return 0; }\n')),
        'spin': _compile(cxx, tmp, 'spin',
                         '#include <iostream>\nint main(){ for(;;){} return 0; }\n'),
        'crash': _compile(cxx, tmp, 'crash', (
            '#include <iostream>\n'
            'int main(){ volatile int *p = 0; *p = 42; std::cout << *p; return 0; }\n')),
    }


class _RealRunManager(object):
    """Duck-typed ProcessManager driving a real compiled binary via pipes."""

    def __init__(self, exe, limit_ms=1000):
        self.file = exe
        self.exe = exe
        self.is_run = False
        self.terminated = False
        self.process = None
        self.spawn_time = None
        self.exit_time = None
        self.stdin_closed = False
        self.output_capped = False
        self.output_taken = 0
        self._limit_ms = limit_ms
        self._read_eof = False
        self._cp = None

    def set_calls(self, *args):
        pass

    def get_time_limit_ms(self):
        return self._limit_ms

    def get_memory_limit_mb(self):
        return 256

    def set_io_spec(self, spec, text=None):
        pass

    def is_io_files(self):
        return False

    def run(self):
        self.process = subprocess.Popen(
            [self.exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, cwd=os.path.dirname(self.exe) or None,
            start_new_session=(os.name != 'nt'))
        self.is_run = True
        self.spawn_time = time.monotonic()
        self.exit_time = None
        self.stdin_closed = False
        self._read_eof = False

    def is_stopped(self):
        if self.process is None:
            return 0
        rc = self.process.poll()
        if rc is not None:
            if self.exit_time is None:
                self.exit_time = time.monotonic()
            self.is_run = False
        return rc

    def wait_for_exit(self, timeout):
        end = time.monotonic() + max(0.0, float(timeout))
        while True:
            rc = self.is_stopped()
            if rc is not None:
                return rc
            if time.monotonic() >= end:
                return None
            time.sleep(0.005)

    def write(self, s):
        try:
            if isinstance(s, str):
                s = s.encode('utf-8')
            self.process.stdin.write(s)
            self.process.stdin.flush()
        except Exception:
            pass

    def close_stdin(self):
        if self.process is not None and not self.stdin_closed:
            try:
                self.process.stdin.close()
            except Exception:
                pass
            self.stdin_closed = True

    def read(self, bfsize=65536):
        data = self.process.stdout.read1(bfsize)
        if not data:
            self._read_eof = True
        return data.decode('utf-8', 'replace') if data else ''

    def get_stderr(self):
        return ''

    def terminate(self):
        if self.process is not None and self.process.poll() is None:
            self.is_run = False
            import subprocess as _sp
            try:
                self.process.kill()
            except Exception:
                pass
        try:
            if self.process is not None:
                self.process.wait(timeout=3)
        except Exception:
            pass
        self.is_run = False

    def finish_memory_sampling(self):
        return None


def _make_tester(tm, pm, done, tests, limit_ms=1000):
    def on_stop(*a, **k):
        done['rtcode'] = a[0] if a else 0
        done['runtime'] = a[1] if len(a) > 1 else 0
        done['kw'] = k
        done['wall'] = time.monotonic()

    noop = lambda *a, **k: None
    tester = tm.CphTestManagerCommand.Tester(
        pm, noop, noop, on_stop, noop, sync_out=False,
        tests=tests, epoch=1)
    tester.running_test = 0
    return tester


def _wait_done(done, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end and 'rtcode' not in done:
        time.sleep(0.01)
    return 'rtcode' in done


def _proc_reaped(pm):
    return pm.process is not None and pm.process.poll() is not None


# ---------------------------------------------------------------------- P0-1

def test_p0_1_zero_tests_auto_run(pkg, bins):
    """P0-1 acceptance: 0-test source auto run -> terminal within TL + 1s."""
    tm = importlib.import_module(pkg + '.test_manager')
    pm = _RealRunManager(bins['block'], limit_ms=1000)
    done = {}
    tester = _make_tester(tm, pm, done, [], limit_ms=1000)
    t0 = time.monotonic()
    # Real automatic path (manual=False, exactly what make_opd/advance_chain send).
    tester.next_test(0, lambda: None, manual=False)
    tester._start_pump()
    ok = _wait_done(done, 4.0)
    elapsed = time.monotonic() - t0
    check('P0-1: 0-test source auto run on cin-loop reaches a terminal state',
          ok, 'done=%r elapsed=%.3fs' % (done, elapsed))
    check('P0-1: 0-test source verdict arrives within time_limit_ms + 1s',
          ok and elapsed < 2.0, 'elapsed=%.3fs (TL=1.0s)' % elapsed)
    check('P0-1: 0-test run is judged by the time-limit watchdog (stdin closed)',
          tester.tle_killed is True and pm.stdin_closed is True,
          'tle=%r closed=%r' % (tester.tle_killed, pm.stdin_closed))
    check('P0-1: 0-test run leaves no process behind', _proc_reaped(pm))


def test_p0_1_manual_paste_ceiling(pkg, bins, model_mod):
    """P0-1 req3: manual paste placeholder gets bounded interactive grace."""
    tm = importlib.import_module(pkg + '.test_manager')
    old_wait = model_mod._INTERACTIVE_WAIT_LIMIT_S
    pm = _RealRunManager(bins['block'], limit_ms=200)
    done = {}
    tester = _make_tester(tm, pm, done, [tm.CphTestManagerCommand.Test('')],
                          limit_ms=200)
    try:
        # Interactive paste ceiling (1s) above the judge limit (0.2s).
        model_mod._INTERACTIVE_WAIT_LIMIT_S = 1.0
        tester.awaiting_input = True
        t0 = time.monotonic()
        tester.insert_test(0)
        tester._start_pump()
        ok = _wait_done(done, 4.0)
        elapsed = time.monotonic() - t0
    finally:
        model_mod._INTERACTIVE_WAIT_LIMIT_S = old_wait
    check('P0-1: manual paste placeholder survives past the bare TL (paste grace)',
          ok and elapsed >= 0.8, 'elapsed=%.3fs' % elapsed)
    check('P0-1: independent paste ceiling terminates blocked program and reaps it',
          ok and elapsed < 2.5 and tester.tle_killed is True and _proc_reaped(pm),
          'ok=%s elapsed=%.3fs tle=%r' % (ok, elapsed, tester.tle_killed))


def test_p0_1_missing_clock_guard(pkg, bins, model_mod):
    """P0-1 req2: start_time is None on a live process -> immediate alert + TLE."""
    sublime = sys.modules['sublime']
    tm = importlib.import_module(pkg + '.test_manager')
    pm = _RealRunManager(bins['spin'], limit_ms=8000)  # TL 8s: only clock guard fires fast
    done = {}
    tester = _make_tester(tm, pm, done, [tm.CphTestManagerCommand.Test('1\n')],
                          limit_ms=8000)
    statuses = []
    saved_sm = sublime.status_message
    try:
        sublime.status_message = lambda msg: statuses.append(str(msg))
        tester.insert_test(0)
        tester._clock_start = None  # corrupt clock after spawn
        t0 = time.monotonic()
        tester._start_pump()
        ok = _wait_done(done, 4.0)
        elapsed = time.monotonic() - t0
    finally:
        sublime.status_message = saved_sm
        if not _proc_reaped(pm):
            tester.process_manager.terminate()
    warned = any('clock' in s.lower() or '计时' in s for s in statuses)
    check('P0-1: missing clock start warns and kills live process immediately',
          ok and elapsed < 2.0 and tester.tle_killed is True and warned,
          'ok=%s elapsed=%.3fs warned=%s statuses=%r' % (ok, elapsed, warned, statuses[-2:]))
    check('P0-1: missing-clock killed process is reaped', _proc_reaped(pm))


# ---------------------------------------------------------------------- P0-2

def test_p0_2_crash_is_re_(pkg, bins):
    """P0-2: crashing program judged RE fast without gdb, host mode restored."""
    pm_mod = importlib.import_module(pkg + '.Modules.ProcessManager')
    judge_mod = importlib.import_module(pkg + '.core.cph_judge')
    settings = importlib.import_module(pkg + '.core.cph_settings')
    exe = bins['crash']
    tmp = os.path.dirname(exe)
    src_cpp = os.path.join(tmp, 'crash_user.cpp')
    with io.open(src_cpp, 'w', encoding='utf-8') as f:
        f.write('// crash source placeholder for run_settings lookup\n')
    run_settings = [{
        'extensions': ['cpp'], 'compile_cmd': 'true',
        'run_cmd': '"%s"' % exe, 'time_limit_ms': 2000, 'memory_limit_mb': 256,
    }]
    saved_rs = settings.get_settings().get('run_settings')
    settings.get_settings()['run_settings'] = run_settings
    k32 = ctypes.windll.kernel32 if os.name == 'nt' else None
    old_mode = k32.GetErrorMode() if k32 is not None else None
    pm = None
    try:
        pm = pm_mod.ProcessManager(src_cpp, 'source.c++', run_settings=run_settings)
        pm.set_separate_stderr(True)
        t0 = time.monotonic()
        pm.run_file()
        rc = None
        while time.monotonic() - t0 < 4.0:
            rc = pm.is_stopped()
            if rc is not None:
                break
            time.sleep(0.01)
        elapsed = time.monotonic() - t0
        new_mode = k32.GetErrorMode() if k32 is not None else None
        verdict = judge_mod.judge(
            rc if rc is not None else 1, int(elapsed * 1000),
            time_limit_ms=2000, memory_limit_mb=256,
            stderr=pm.get_stderr() if hasattr(pm, 'get_stderr') else '',
            stdout='', expected_outputs=['1'])
        print('  info crash reaped in %.3fs rc=%r verdict=%s' % (elapsed, rc, verdict['name']),
              file=sys.stderr)
        check('P0-2: crash is reaped well under TL (<2s, no 5s WER hang)',
              rc is not None and rc != 0 and elapsed < 2.0,
              'rc=%r elapsed=%.3fs' % (rc, elapsed))
        check('P0-2: crash verdict is RE directly (no gdb replay needed)',
              verdict['name'] == 'RE', repr(verdict['name']))
        if k32 is not None:
            check('P0-2: host process error mode unchanged after child crash',
                  new_mode == old_mode, 'before=%s after=%s' % (old_mode, new_mode))
    finally:
        settings.get_settings()['run_settings'] = saved_rs
        if pm is not None:
            try:
                pm.terminate()
            except Exception:
                pass
            pm.close_stderr()
            pm.release_io_dir()


def test_p0_2_error_mode_thread_safety(pkg):
    """P0-2 req2: concurrent ChildErrorMode blocks never leak mode or race."""
    cp = importlib.import_module(pkg + '.core.cph_proc')
    state = {'mode': 0, 'calls': 0}
    errors = []

    def fake_set(mode):
        prev = state['mode']
        # Simulate non-atomic register window; the module lock must serialize it.
        time.sleep(0.0003)
        state['mode'] = mode
        state['calls'] += 1
        return prev

    orig_is_win = cp._is_windows
    orig_set = cp._set_error_mode
    stop = threading.Event()

    def worker():
        try:
            for _ in range(8):
                with cp.ChildErrorMode():
                    if state['mode'] != cp._HIDE_WER_MODE:
                        errors.append('child saw host mode %r' % state['mode'])
                    time.sleep(0.0002)
        except Exception as e:
            errors.append('%s: %s' % (type(e).__name__, e))

    try:
        cp._is_windows = lambda: True
        cp._set_error_mode = fake_set
        threads = [threading.Thread(target=worker) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        # Nested and exception-safe contexts restore the outer / original mode.
        with cp.ChildErrorMode():
            with cp.ChildErrorMode():
                if state['mode'] != cp._HIDE_WER_MODE:
                    errors.append('nested inner not hidden')
            if state['mode'] != cp._HIDE_WER_MODE:
                errors.append('nested outer not restored to hidden')
        try:
            with cp.ChildErrorMode():
                raise ValueError('boom')
        except ValueError:
            pass
    finally:
        cp._is_windows = orig_is_win
        cp._set_error_mode = orig_set
    check('P0-2: concurrent/nested/exception WER scopes never expose children to host mode',
          not errors, repr(errors[:5]))
    check('P0-2: Sublime host error mode is restored to original after all spawns',
          state['mode'] == 0 and state['calls'] > 0,
          'final mode=%r calls=%r' % (state['mode'], state['calls']))


# ---------------------------------------------------------------------- P0-3

def test_p0_3_all_kill_entry_points_skip_exited(pkg):
    """P0-3: every module's kill wrapper is guarded and delegates to kill_tree."""
    cp = importlib.import_module(pkg + '.core.cph_proc')
    chk = importlib.import_module(pkg + '.core.cph_checker')
    cal = importlib.import_module(pkg + '.core.cph_calibrate')
    stress = importlib.import_module(pkg + '.cph_stress')
    gdbt = importlib.import_module(pkg + '.core.cph_gdb_trace')
    doc = importlib.import_module(pkg + '.cph_doctor')
    pm_mod = importlib.import_module(pkg + '.Modules.ProcessManager')
    pm_obj = pm_mod.ProcessManager.__new__(pm_mod.ProcessManager)

    wrappers = [
        ('checker._reap', chk._reap),
        ('calibrate._kill_process_tree', cal._kill_process_tree),
        ('stress._kill_tree', stress._kill_tree),
        ('gdb_trace._kill_tree', gdbt._kill_tree),
        ('doctor._kill_probe_tree', doc._kill_probe_tree),
        ('ProcessManager._kill_tree', pm_obj._kill_tree),
    ]
    orig_popen = subprocess.Popen

    class _DeadProc(object):
        pid = 987654321
        def __init__(self):
            self.kills = 0
        def poll(self):
            return 0
        def kill(self):
            self.kills += 1

    popen_calls = []
    def counting_popen(*a, **k):
        popen_calls.append(a)
        return orig_popen(*a, **k)

    deads = [_DeadProc() for _ in wrappers]
    subprocess.Popen = counting_popen
    try:
        for (_, fn), p in zip(wrappers, deads):
            fn(p)
    finally:
        subprocess.Popen = orig_popen
    check('P0-3: all six kill entry points skip already-exited processes without taskkill',
          all(p.kills == 0 for p in deads) and not popen_calls,
          'kills=%r popen=%r' % ([p.kills for p in deads], popen_calls))


def test_p0_3_non_session_child_never_kills_host_group(pkg):
    """P0-3 / C-1: killing a child in OUR group must not kill our group."""
    cp = importlib.import_module(pkg + '.core.cph_proc')
    chk = importlib.import_module(pkg + '.core.cph_checker')
    doc = importlib.import_module(pkg + '.cph_doctor')
    targets = [
        ('cph_proc.kill_tree', cp.kill_tree),
        ('checker._reap', chk._reap),
        ('doctor._kill_probe_tree', doc._kill_probe_tree),
    ]
    host_pgid = os.getpgrp() if os.name != 'nt' else None
    results = []
    for label, fn in targets:
        # Deliberately NOT start_new_session: child shares the host process group.
        proc = cp.popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL)
        try:
            t0 = time.monotonic()
            fn(proc)
            elapsed = time.monotonic() - t0
            gone = cp.wait_proc(proc, timeout=2.0) is not None
        finally:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    pass
        results.append((label, gone, elapsed < 4.0))
    host_group_alive = True
    if host_pgid is not None:
        try:
            os.killpg(host_pgid, 0)
        except Exception:
            host_group_alive = False
    check('P0-3: killing non-session children reaps them without killing the host process group',
          host_group_alive and all(g and fast for _, g, fast in results),
          repr(results) + ' host_group_alive=%r' % host_group_alive)


def test_p0_3_posix_group_escalation_and_grandchildren(pkg):
    """P0-3 / 5.1: SIGKILL escalation & surviving grandchildren cleanup (POSIX)."""
    if os.name == 'nt':
        return
    cp = importlib.import_module(pkg + '.core.cph_proc')
    tmp = tempfile.mkdtemp(prefix='cph-p0-tree-')
    try:
        # Child ignores SIGTERM -> kill_tree(grace=0.2) must escalate to SIGKILL.
        # The child writes a marker AFTER installing SIG_IGN: without the
        # handshake the parent's SIGTERM can land during interpreter startup
        # (before the handler is installed) and kill it at once on a fast runner.
        ready = os.path.join(tmp, 'sig_ign_ready')
        code = ('import signal, time\n'
                'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                'open(%r, "w").write("ready")\n'
                'time.sleep(30)\n' % ready)
        proc = cp.popen([sys.executable, '-c', code], start_new_session=True,
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL)
        ready_deadline = time.monotonic() + 5.0
        while time.monotonic() < ready_deadline and not os.path.exists(ready):
            time.sleep(0.005)
        t0 = time.monotonic()
        cp.kill_tree(proc, grace=0.2)
        elapsed = time.monotonic() - t0
        gone = cp.wait_proc(proc, timeout=2.0) is not None
        ready_ok = os.path.exists(ready)
        check('P0-3: SIGTERM-ignoring process is escalated to SIGKILL within bound',
              ready_ok and gone and 0.15 < elapsed < 3.0,
              'ready=%s gone=%s elapsed=%.3f' % (ready_ok, gone, elapsed))

        # Leader spawns a background grandchild holding the group; kill_tree
        # plus cleanup_session must take the whole session down.
        pidfile = os.path.join(tmp, 'grandchild.pid')
        shell_code = ('sleep 30 & echo $! > "%s"; sleep 30\n' % pidfile)
        shell = cp.popen(['/bin/sh', '-c', shell_code], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        gpid = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                txt = open(pidfile, encoding='utf-8').read().strip()
                if txt:
                    gpid = int(txt)
                    break
            except Exception:
                pass
            time.sleep(0.05)
        cp.kill_tree(shell)
        cp.cleanup_session(shell)
        grand_gone = True
        if gpid is not None:
            g_end = time.monotonic() + 3.0
            while time.monotonic() < g_end:
                try:
                    os.kill(gpid, 0)
                    # Zombies are dead (awaiting init reap); use ps so both
                    # Linux and macOS agree regardless of init reaping speed.
                    try:
                        ps = subprocess.run(['ps', '-o', 'stat=', '-p', str(gpid)],
                                            stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, timeout=5)
                        stxt = (ps.stdout or b'').decode('ascii', 'replace').strip()
                        if not stxt or stxt.startswith('Z'):
                            break
                    except Exception:
                        pass
                    time.sleep(0.05)
                except ProcessLookupError:
                    break
                except Exception:
                    break
            else:
                try:
                    os.kill(gpid, 0)
                    grand_gone = False
                except Exception:
                    grand_gone = True
        check('P0-3: background grandchild in child session is also cleaned up',
              gpid is not None and grand_gone and shell.poll() is not None,
              'gpid=%r grand_gone=%r shell_rc=%r' % (gpid, grand_gone, shell.poll()))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------- P0-4

def test_p0_4_exit_code_clues(pkg):
    """P0-4: 137/124/142 need measured overrun, through both APIs and kernel."""
    v = importlib.import_module(pkg + '.core.cph_verdict')
    judge_mod = importlib.import_module(pkg + '.core.cph_judge')
    base = dict(runtime=10, time_limit_ms=2000, memory_limit_mb=256,
                stderr='', stdout='1', expected_output='1')
    checks = [
        ('return 137 with low memory is RE, not MLE',
         v.get_verdict_by_code(rtcode=137, memory_used_mb=10.8, **base)['name'] == 'RE'),
        ('exit 137 + measured memory overrun is MLE',
         v.get_verdict_by_code(rtcode=137, memory_used_mb=300, **base)['name'] == 'MLE'),
        ('return 124 inside limit is RE, not TLE',
         v.get_verdict_by_code(rtcode=124, **base)['name'] == 'RE'),
        ('exit 124 + measured runtime overrun is TLE',
         v.get_verdict_by_code(rtcode=124, runtime=2500, time_limit_ms=2000,
                              memory_limit_mb=256, stderr='', stdout='',
                              expected_output='1')['name'] == 'TLE'),
        ('return 142 inside limit is RE',
         v.get_verdict_by_code(rtcode=142, **base)['name'] == 'RE'),
        ('kernel judge agrees: bare return 137 -> RE',
         judge_mod.judge(137, 10, 2000, 256, '', '1', ['1'],
                         memory_used_mb=10)['name'] == 'RE'),
        ('kernel judge agrees: measured 137 -> MLE',
         judge_mod.judge(137, 10, 2000, 256, '', '1', ['1'],
                         memory_used_mb=400)['name'] == 'MLE'),
    ]
    for label, ok in checks:
        check('P0-4: ' + label, bool(ok))


# ---------------------------------------------------------------------- P0-5

def test_p0_5_stats_atomic_and_concurrent(pkg):
    """P0-5: mkstemp atomic replace, corrupt backup, independent save lock."""
    st = importlib.import_module(pkg + '.core.cph_stats')
    tmp = tempfile.mkdtemp(prefix='cph-p0-5-')
    old_env = os.environ.get('CPH_STATS_PATH')
    path = os.path.join(tmp, 'stats.json')
    os.environ['CPH_STATS_PATH'] = path
    orig_cache_lock = st._cache_lock
    try:
        st._cache = None
        st._cache_path = None
        ok1 = st.save({'problems': {}, 'history': []})
        ok2 = st.save({'problems': {'a': {'runs': 1}}, 'history': []})
        with io.open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        raw = open(path, 'rb').read()
        check('P0-5: two saves land atomically and as UTF-8 without BOM',
              ok1 and ok2 and data['problems'].get('a', {}).get('runs') == 1
              and not raw.startswith(b'\xef\xbb\xbf'), data)
        check('P0-5: no .tmp file is left next to the store',
              not [n for n in os.listdir(tmp) if n.endswith('.tmp')])

        # Concurrent saves from many threads must never produce torn JSON.
        results = []
        def writer(n):
            for k in range(8):
                results.append(st.save({'problems': {'w%d_%d' % (n, k): {'runs': k}},
                                        'history': []}))
        threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        loaded_final = json.load(io.open(path, 'r', encoding='utf-8'))
        check('P0-5: concurrent save() calls under independent save lock never tear JSON',
              all(results) and len(loaded_final['problems']) == 1
              and not [n for n in os.listdir(tmp) if n.endswith('.tmp')],
              'ok_count=%d/%d' % (sum(1 for r in results if r), len(results)))

        with io.open(path, 'w', encoding='utf-8') as f:
            f.write('{not json')
        st._cache = None
        st._cache_path = None
        loaded = st.load()
        backups = [n for n in os.listdir(tmp) if 'stats' in n and n != 'stats.json']
        check('P0-5: a corrupt stats store loads as {} and keeps a corrupt backup',
              loaded == {} and any('corrupt' in n or 'bak' in n for n in backups),
              backups)
    finally:
        if old_env is None:
            os.environ.pop('CPH_STATS_PATH', None)
        else:
            os.environ['CPH_STATS_PATH'] = old_env
        st._cache = None
        st._cache_path = None
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------- P0-6

def test_p0_6_bom_across_stores_and_bad_file_reported(pkg):
    """P0-6: BOM on __tests/.hist/.io/.limits/.stress/.std; bad __tests reported."""
    s = importlib.import_module(pkg + '.core.cph_settings')
    tmp = tempfile.mkdtemp(prefix='cph-p0-6-')
    src = os.path.join(tmp, 'p.cpp')
    std_f = os.path.join(tmp, 'std.cpp')
    gen_f = os.path.join(tmp, 'gen.cpp')
    for p in (src, std_f, gen_f):
        with io.open(p, 'w', encoding='utf-8') as f:
            f.write('// x\n')
    saved_settings = s.get_settings()
    try:
        s.init_settings(dict(saved_settings, tests_relative_dir='', tests_file_suffix='__tests'))
        tf = s.get_tests_file_path(src)
        with io.open(tf, 'wb') as f:
            f.write(b'\xef\xbb\xbf' + json.dumps([
                {'test': '1 2\n', 'correct_answers': ['3\n']}]).encode('utf-8'))
        tests = s.load_all_tests(src)
        check('P0-6: UTF-8 BOM __tests file still loads its tests',
              len(tests) == 1 and tests[0].get('test') == '1 2\n', tests)

        # Sidecar BOM tolerance through public readers (clear memory caches first).
        s.set_problem_io(src, 'files', 'add.in', 'add.out')
        io_path = s.get_io_file_path(src)
        raw_io = open(io_path, 'rb').read()
        open(io_path, 'wb').write(b'\xef\xbb\xbf' + raw_io)
        s._problem_io.pop(src, None)
        got_io = s.get_problem_io(src)

        s.set_problem_limits(src, 1500, 128)
        lim_path = s.get_limits_file_path(src)
        _prepend_bom(lim_path)
        s._problem_limits.pop(src, None)
        got_lim = s.get_problem_limits(src)

        s.record_runtime(src, 1, 321)
        h_path = s.get_hist_file_path(src)
        _prepend_bom(h_path)
        s._runtime_hist.pop(src, None)
        got_hist = s.runtime_runs(src, 1)

        s.set_stress_files(src, std_f, gen_f)
        st_path = s._stress_files_path(src)
        _prepend_bom(st_path)
        s._stress_files.pop(src, None)
        got_st = s.get_stress_files(src)

        s.set_remembered_std(src, 'c++20')
        std_p = s._remembered_std_path(src)
        _prepend_bom(std_p)
        s._remembered_std.pop(src, None)
        got_std = s.get_remembered_std(src)

        check('P0-6: .io sidecar tolerates UTF-8 BOM',
              got_io.get('mode') == 'files' and got_io.get('input') == 'add.in', got_io)
        check('P0-6: .limits sidecar tolerates UTF-8 BOM',
              got_lim.get('time_limit_ms') == 1500 and got_lim.get('memory_limit_mb') == 128,
              got_lim)
        check('P0-6: .hist sidecar tolerates UTF-8 BOM',
              321 in got_hist, got_hist)
        check('P0-6: .stress sidecar tolerates UTF-8 BOM',
              got_st == (std_f, gen_f), got_st)
        check('P0-6: .std sidecar tolerates UTF-8 BOM', got_std == 'c++20', got_std)

        # Non-UTF-8 __tests: readable reason recorded, surfaced by notify_io_error.
        bad_dir = os.path.join(tmp, 'bad')
        os.makedirs(bad_dir)
        bad_src = os.path.join(bad_dir, 'bad.cpp')
        open(bad_src, 'w').close()
        bad_tf = s.get_tests_file_path(bad_src)
        os.makedirs(os.path.dirname(bad_tf), exist_ok=True)
        bad_bytes = b'[{"test": "\xff\xfe\xc0 invalid utf8"}]'
        open(bad_tf, 'wb').write(bad_bytes)
        s.last_io_error(clear=True)
        loaded_bad = s.load_all_tests(bad_src)
        err = s.last_io_error(clear=False)
        sublime = sys.modules['sublime']
        dialogs = []
        saved_em = sublime.error_message
        try:
            sublime.error_message = lambda m: dialogs.append(str(m))
            shown = s.notify_io_error(bad_src, kind='read', always=True)
        finally:
            sublime.error_message = saved_em
        check('P0-6: non-UTF-8 tests file is not silently loaded and records UTF-8 reason',
              loaded_bad == [] and err and err.get('kind') == 'read'
              and 'UTF-8' in (err.get('reason') or ''), (loaded_bad, err))
        check('P0-6: non-UTF-8 tests failure is announced in a visible UI dialog',
              bool(dialogs) and bool(shown) and bad_tf in dialogs[0] and bad_tf in shown,
              'dialogs=%r shown=%r' % (dialogs, shown))

        # Corrupt JSON __tests is backed up before a later save can overwrite it.
        bad_tf2 = bad_tf
        corrupt_bytes = b'[{"test": "1", BROKEN'
        open(bad_tf2, 'wb').write(corrupt_bytes)
        s.last_io_error(clear=True)
        loaded_c = s.load_all_tests(bad_src)
        s.last_io_error(clear=True)
        backups = [n for n in os.listdir(os.path.dirname(bad_tf2)) if '.corrupt-' in n]
        backed_bytes = (open(os.path.join(os.path.dirname(bad_tf2), backups[0]), 'rb').read()
                        if backups else None)
        check('P0-6: corrupt tests JSON is preserved in a backup with original bytes intact',
              loaded_c == [] and len(backups) == 1 and backed_bytes == corrupt_bytes,
              (backups, backed_bytes))
    finally:
        s.init_settings(saved_settings)
        s.last_io_error(clear=True)
        shutil.rmtree(tmp, ignore_errors=True)


def test_p0_6_panel_shows_load_error_and_stops(pkg):
    """P0-6: panel displays load failure and does NOT launch empty-input run."""
    run_mod = importlib.import_module(pkg + '.core.cph_run')
    events = {'bars': [], 'cmds': [], 'started': 0}

    class _View(object):
        def window(self):
            return object()
        def run_command(self, name, args=None):
            events['cmds'].append((name, args))

    cmd = run_mod.CphRunMixin.__new__(run_mod.CphRunMixin)
    cmd.view = _View()
    cmd.delta_input = 0
    cmd.tester_epoch = 7
    cmd.set_compile_bar = lambda text, type='', chip_text=None: events['bars'].append(
        (text, type, chip_text))
    orig_notify = run_mod.notify_io_error
    try:
        run_mod.notify_io_error = lambda *a, **k: 'SAMPLE_FILE_BROKEN_DETAIL'
        run_mod._mo_apply_loaded_tests(
            cmd, [], 7, '/tmp/x.cpp', False, {}, lambda: events.__setitem__('started', 1))
    finally:
        run_mod.notify_io_error = orig_notify
    bar_ok = bool(events['bars']) and events['bars'][0][1] == 'error' and bool(events['bars'][0][2])
    body_ok = any(a and 'SAMPLE_FILE_BROKEN_DETAIL' in (a.get('text') or '')
                  for _, a in events['cmds'])
    check('P0-6: panel shows load error on error chip and in panel body, never silently runs empty',
          bar_ok and body_ok and events['started'] == 0, repr(events))


# ---------------------------------------------------------------------- P0-7

def test_p0_7_utf8_writes_and_template_encoding(pkg):
    """P0-7: plugin writes UTF-8 without BOM; template read strict UTF-8 + notice."""
    s = importlib.import_module(pkg + '.core.cph_settings')
    tmpl_mod = importlib.import_module(pkg + '.cph_template')
    cal = importlib.import_module(pkg + '.core.cph_calibrate')
    sublime = sys.modules['sublime']
    tmp = tempfile.mkdtemp(prefix='cph-p0-7-')
    src = os.path.join(tmp, '中文题目.cpp')
    open(src, 'w', encoding='utf-8').close()
    saved_settings = dict(s.get_settings())
    saved_cal_path = cal.store_path
    try:
        s.init_settings(dict(saved_settings, tests_relative_dir='',
                             tests_file_suffix='__tests', templates={}))
        s.save_tests(src, [{'test': '输入 1\n', 'correct_answers': ['答案 ✓\n']}])
        tf = s.primary_tests_path(src)
        b1 = open(tf, 'rb').read()
        b1.decode('utf-8')
        s.record_runtime(src, 1, 12)
        s.set_problem_io(src, 'files', '数据.in', '结果.out')
        s.set_problem_limits(src, 1000, 256)
        io_p = s.get_io_file_path(src)
        s.set_remembered_std(src, 'c++17')
        std_p = s._remembered_std_path(src)
        sidecars = [tf, io_p, s.get_hist_file_path(src), s.get_limits_file_path(src), std_p]
        side_detail = []
        for p in sidecars:
            raw_p = open(p, 'rb').read() if (p and os.path.isfile(p)) else b''
            side_detail.append((os.path.basename(p or '?'), bool(raw_p),
                                raw_p.startswith(b'\xef\xbb\xbf'), _decodable(raw_p)))
        side_ok = all(ex and not bom and dec for _, ex, bom, dec in side_detail)
        roundtrip = json.loads(open(tf, encoding='utf-8').read())
        rt_ok = (roundtrip[0].get('test') == '输入 1\n'
                 and roundtrip[0].get('correct_answers') == ['答案 ✓\n'])
        check('P0-7: __tests and all sidecars are written as UTF-8 without BOM (Chinese intact)',
              side_ok and rt_ok, side_detail)

        cal.store_path = lambda: os.path.join(tmp, 'machine.json')
        cal._cache.pop('factor', None)
        cal_ok = cal.save_factor(1.23, 100) and not open(cal.store_path(), 'rb').read().startswith(b'\xef\xbb\xbf')
        check('P0-7: machine calibration JSON written atomically as UTF-8 without BOM', cal_ok)

        # Template with BOM loads cleanly; invalid UTF-8 warns and never inserts mojibake.
        base = os.path.join(tmp, 'templates_base')
        os.makedirs(base)
        with open(os.path.join(base, 'good.cpp'), 'wb') as f:
            f.write(b'\xef\xbb\xbf// \xe4\xb8\xad\xe6\x96\x87\xe6\xa8\xa1\xe6\x9d\xbf\nint x;\n')
        with open(os.path.join(base, 'bad.cpp'), 'wb') as f:
            f.write(b'// gbk bytes: \xc4\xe3\xba\xc3\nint bad;\n')
        settings = s.get_settings()
        settings['algorithms_base'] = base
        settings['templates'] = {'bad': 'FALLBACK_TEMPLATE_OK'}
        errors = []
        saved_em = sublime.error_message
        try:
            sublime.error_message = lambda m: errors.append(str(m))
            cmd = tmpl_mod.CphInsertTemplateCommand.__new__(tmpl_mod.CphInsertTemplateCommand)
            good_txt = cmd._lookup('good')
            bad_txt = cmd._lookup('bad')
        finally:
            sublime.error_message = saved_em
        check('P0-7: template file with UTF-8 BOM loads cleanly without BOM char',
              good_txt is not None and '\ufeff' not in good_txt and '中文模板' in good_txt,
              repr(good_txt))
        check('P0-7: non-UTF-8 template emits readable prompt and never inserts mojibake',
              len(errors) == 1 and bad_txt == 'FALLBACK_TEMPLATE_OK'
              and '\ufffd' not in (bad_txt or '') and 'bad.cpp' in errors[0],
              'errors=%r bad_txt=%r' % (errors, bad_txt))
    finally:
        cal.store_path = saved_cal_path
        s.init_settings(saved_settings)
        shutil.rmtree(tmp, ignore_errors=True)


def _prepend_bom(path):
    with open(path, 'rb') as f:
        raw = f.read()
    with open(path, 'wb') as f:
        f.write(b'\xef\xbb\xbf' + raw)


def _decodable(b):
    try:
        b.decode('utf-8')
        return True
    except Exception:
        return False


# -------------------------------------------------------------------- runner

def _run_all_p0(pkg):
    tm = importlib.import_module(pkg + '.test_manager')
    model_mod = importlib.import_module(pkg + '.core.cph_model')
    cxx = _find_cxx()
    check('P0 suite: a C++ compiler is available on this host', bool(cxx), 'no g++/clang++')
    tmp = tempfile.mkdtemp(prefix='cph-p0-fixtures-')
    try:
        if cxx:
            bins = _build_fixtures(tmp, cxx)
            test_p0_1_zero_tests_auto_run(pkg, bins)
            test_p0_1_manual_paste_ceiling(pkg, bins, model_mod)
            test_p0_1_missing_clock_guard(pkg, bins, model_mod)
            test_p0_2_crash_is_re_(pkg, bins)
        test_p0_2_error_mode_thread_safety(pkg)
        test_p0_3_all_kill_entry_points_skip_exited(pkg)
        test_p0_3_non_session_child_never_kills_host_group(pkg)
        test_p0_3_posix_group_escalation_and_grandchildren(pkg)
        test_p0_4_exit_code_clues(pkg)
        test_p0_5_stats_atomic_and_concurrent(pkg)
        test_p0_6_bom_across_stores_and_bad_file_reported(pkg)
        test_p0_6_panel_shows_load_error_and_stops(pkg)
        test_p0_7_utf8_writes_and_template_encoding(pkg)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_p0_checks(rt_module):
    """Run every P0 behavior check inside run_tests' bootstrap and counters."""
    global rt, _SUITE_RT
    rt = rt_module
    _SUITE_RT = rt_module
    sublime = sys.modules['sublime']
    saved = (sublime.set_timeout, sublime.set_timeout_async, sublime.platform)
    sublime.set_timeout = lambda fn, delay=0: fn()
    sublime.set_timeout_async = lambda fn, delay=0: fn()
    sublime.platform = lambda: ('windows' if os.name == 'nt' else
                                ('osx' if sys.platform == 'darwin' else 'linux'))
    pkg = rt_module._LOADED_PKG
    before = rt_module.CHECKS[0]
    try:
        _run_all_p0(pkg)
    finally:
        sublime.set_timeout, sublime.set_timeout_async, sublime.platform = saved
        _SUITE_RT = None
    return rt_module.CHECKS[0] - before, []


def main():
    global rt
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    rt._install_fake_sublime()
    sublime = sys.modules['sublime']
    sublime.set_timeout = lambda fn, delay=0: fn()
    sublime.set_timeout_async = lambda fn, delay=0: fn()
    sublime.platform = lambda: ('windows' if os.name == 'nt' else
                                ('osx' if sys.platform == 'darwin' else 'linux'))
    pkg = rt._load_package()
    rt._LOADED_PKG = pkg
    _run_all_p0(pkg)
    print('%d checks, %d failures' % (CHECKS[0], len(FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
