"""Five-path judge consistency test (docs/REFACTOR_SPEC.md sec 2).

The same set of cases must yield the same verdict on every judging path:

    serial      CphTestManagerCommand.on_stop  -> cph_judge.judge
    parallel    core.cph_parallel._run_one     -> cph_judge.judge
    benchmark   core.cph_parallel.run_batch    -> cph_judge.judge
    interactive core.cph_interactive.run_case  -> cph_judge.judge_interactive
    stress      cph_stress._run_stress_loop    -> cph_judge.judge

The paths are driven through their real entry points with stand-in managers
(no compile, no real program needed). Cases: AC / WA / RE / MLE / OLE / TLE
/ SK (stopped).

Run inside the main suite (tests/run_tests.py calls run_checks) or directly:
    python tests/test_judge_consistency.py
"""

import importlib
import os
import sys
import threading
import time

CASES = [
    # id, expected verdict, spec
    ('ac', 'AC', dict(stdout='42\n', answer='42\n')),
    ('wa', 'WA', dict(stdout='41\n', answer='42\n', expected_name='WA')),
    ('re', 'RE', dict(stdout='', answer='42\n', rtcode=1)),
    ('mle', 'MLE', dict(stdout='42\n', answer='42\n', memory=300)),
    ('ole', 'OLE', dict(stdout='42\n', answer='42\n', capped=True)),
    ('tle', 'TLE', dict(stdout='', answer='42\n', timed_out=True)),
    ('sk', 'SK', dict(stdout='', answer='42\n', cancelled=True)),
]


class _StopView(object):
    def erase_regions(self, *a, **k): pass
    def line(self, pt):
        return sys.modules['sublime'].Region(0, 0)
    def run_command(self, *a, **k): pass
    def show(self, *a, **k): pass
    def add_regions(self, *a, **k): pass
    def window(self): return None
    def size(self): return 0
    def sel(self): return [sys.modules['sublime'].Region(0)]


class _SerialPM(object):
    """Duck-typed manager for CphTestManagerCommand.on_stop."""
    is_run = False
    separate_stderr = False
    file = None

    def __init__(self, memory=None, terminated=False, capped=False):
        self.terminated = terminated
        self.output_capped = capped
        self._memory = memory

    def set_calls(self, *a): pass
    def get_time_limit_ms(self): return 1000
    def get_memory_limit_mb(self): return 256
    def get_peak_memory_mb(self): return self._memory
    def get_compile_cmd(self): return ''
    def get_stderr(self): return ''


class _ParPM(object):
    """Duck-typed manager for core.cph_parallel._run_one / run_batch."""

    def __init__(self, output='', rtcode=0, memory=None, capped=False,
                 hang=False, exit_after=0.02):
        self._output = output
        self._pos = 0
        self._spawn = time.monotonic()
        self._exit_after = exit_after
        self._rt = rtcode
        self._memory = memory
        self.output_capped = capped
        self._hang = hang
        self._stopped = None
        self._terminated = False

    def set_separate_stderr(self, v): pass
    def set_time_limit(self, v): pass
    def set_memory_limit(self, v): pass
    def set_io_input(self, t): pass
    def is_io_files(self): return False
    def run_file(self): pass
    def insert(self, s): pass
    def close_stdin(self): pass

    def is_stopped(self):
        if self._stopped is None and (self._terminated or not self._hang):
            if self._terminated or time.monotonic() - self._spawn >= self._exit_after:
                self._stopped = self._rt
        return self._stopped

    def wait_for_exit(self, timeout):
        end = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < end:
            if self.is_stopped() is not None:
                return self._rt
            time.sleep(0.005)
        return self._stopped

    def read(self, bfsize=None):
        if self._pos >= len(self._output):
            return ''
        chunk = self._output[self._pos:self._pos + 4096]
        self._pos += 4096
        return chunk

    def get_stderr(self): return ''
    def runtime_ms(self): return int((time.monotonic() - self._spawn) * 1000)
    def finish_memory_sampling(self): return self._memory

    def terminate(self):
        self._terminated = True
        self._stopped = self._rt if self._rt else -1

    def close_stderr(self): pass


class _FakeSolution(object):
    """Solution stand-in for core.cph_interactive.run_case."""

    def __init__(self, output='', code=0, stderr='', memory=None,
                 capped=False, never_stop=False):
        self.output = output
        self.code = code
        self.stderr_text = stderr
        self.memory = memory
        self.output_capped = capped
        self.never_stop = never_stop
        self._read = False
        self.stdin_closed = False
        self.terminated = False

    def set_separate_stderr(self, v): pass
    def set_io_spec(self, spec): pass
    def set_time_limit(self, v): pass
    def set_memory_limit(self, v): pass
    def set_output_limit(self, v): pass
    def run_file(self): pass

    def read(self, bfsize=None):
        if self._read:
            return ''
        self._read = True
        return self.output

    def insert(self, s): pass
    def close_stdin(self): self.stdin_closed = True

    def is_stopped(self):
        if self.never_stop and not self.terminated:
            return None
        return self.code

    def get_stderr(self): return self.stderr_text
    def finish_memory_sampling(self): return self.memory
    def terminate(self): self.terminated = True
    def close_stderr(self): pass


def _serial_verdict(tm, case):
    tst = tm.CphTestManagerCommand.Test('1 2\n')
    answer = case.get('answer', '')
    tst.correct_answers = set([answer]) if answer else set()
    tst.expected_output = answer
    pm = _SerialPM(memory=case.get('memory'),
                   terminated=bool(case.get('cancelled')),
                   capped=bool(case.get('capped')))
    noop = lambda *a, **k: None
    tester = tm.CphTestManagerCommand.Tester(
        pm, noop, noop, noop, noop, sync_out=False, tests=[tst], epoch=1)
    tester.running_test = 0
    tester.running_new = False
    tester.prog_out[0] = case.get('stdout', '')
    tester.tle_killed = bool(case.get('timed_out'))
    tester.output_truncated = bool(case.get('capped'))
    cmd = tm.CphTestManagerCommand.__new__(tm.CphTestManagerCommand)
    cmd.view = _StopView()
    cmd.tester = tester
    cmd.tester_epoch = 1
    cmd.dbg_file = None
    cmd.input_start = 0
    cmd.delta_input = 0
    cmd.checker_for = lambda: None
    cmd.next_runnable_index = lambda: None
    cmd.update_configs = lambda *a, **k: None
    cmd.update_summary_bar = lambda *a, **k: None
    cmd.memorize_tests = lambda *a, **k: None
    cmd.record_stats = lambda *a, **k: None
    cmd._replay_crash_async = lambda *a, **k: None
    cmd.on_stop(case.get('rtcode', 0), case.get('runtime', 10), epoch=1)
    return tester.tests[0].verdict['name']


def _par_kwargs(case):
    return dict(output=case.get('stdout', ''), rtcode=case.get('rtcode', 0),
                memory=case.get('memory'), capped=bool(case.get('capped')),
                hang=bool(case.get('timed_out')))


def _parallel_verdict(par, case):
    cancel = threading.Event()
    if case.get('cancelled'):
        cancel.set()
    tl = 60 if case.get('timed_out') else 100000
    res = par._run_one(lambda: _ParPM(**_par_kwargs(case)), '1 2\n',
                       case.get('answer', '42\n'), tl, 256, 0, False,
                       cancel=cancel)
    return res['verdict']['name']


def _benchmark_verdict(par, case):
    # Benchmark goes through run_batch(workers=1) exactly like the real
    # _benchmark_batch does (test_manager.py).
    out = {}
    done = threading.Event()

    def on_done(results):
        out['results'] = results
        done.set()

    cancel = threading.Event()
    if case.get('cancelled'):
        cancel.set()
    tl = 60 if case.get('timed_out') else 100000
    par.run_batch(lambda: _ParPM(**_par_kwargs(case)),
                  [('1 2\n', [case.get('answer', '42\n')])],
                  workers=1, time_limit_ms=tl, memory_limit_mb=256,
                  float_tolerance=0, regard_pe_as_ac=False,
                  on_done=on_done, cancel=cancel)
    done.wait(5.0)
    results = out.get('results') or [None]
    res = results[0]
    if res is None:
        return 'SK'
    return res['verdict']['name']


def _interactive_verdict(inter, case):
    expected_name = case.get('expected_name', 'AC')
    code = {'AC': 0, 'WA': 1, 'PE': 2}.get(expected_name, 0)
    inter_cmd = [sys.executable, '-c',
                 'import sys; sys.stdin.readline(); sys.exit(%d)' % code]
    if case.get('timed_out') or case.get('cancelled'):
        inter_cmd = [sys.executable, '-c', 'import time; time.sleep(5)']
    sol = _FakeSolution(output=case.get('stdout', '42\n'),
                        code=case.get('rtcode', 0),
                        stderr=case.get('stderr', ''),
                        memory=case.get('memory'),
                        capped=bool(case.get('capped')),
                        never_stop=bool(case.get('timed_out')
                                        or case.get('cancelled')))
    cancel = threading.Event()
    if case.get('cancelled'):
        cancel.set()
    tl = 150 if case.get('timed_out') else 10000
    res = inter.run_case(lambda: sol, inter_cmd, '1 2\n',
                         case.get('answer', '42\n'), tl,
                         wall_time_limit_ms=15000, memory_limit_mb=256,
                         cancel=cancel)
    return res['verdict']['name']


def _stress_outcome(text, i18n):
    def en(key):
        return i18n.STRINGS[key]['en']
    if 'Stress test passed' in text:
        return 'AC'
    if en('stress_failed').split(':')[0] in text:
        return 'WA'
    if 'your program died' in text:
        return 'RE'
    if 'user program TLE' in text:
        return 'TLE'
    if 'exceeded the memory limit' in text:
        return 'MLE'
    if 'byte cap' in text:
        return 'OLE'
    if 'Process terminated' in text:
        return 'SK'
    return 'UNKNOWN'


def _stress_verdict(stress, i18n, case):
    i18n.set_lang('en')
    chunks = []
    saved = (stress._append_stress, stress._compile_program,
             stress._run_program, stress._lang_entry,
             stress._record_stress_rounds, stress.load_all_tests,
             stress.save_tests)
    stress._append_stress = lambda sess, text: chunks.append(text)
    stress._compile_program = lambda f, time_limit=30, sess=None: (True, f, '')
    stress._lang_entry = lambda f: {'memory_limit_mb': 256}
    stress._record_stress_rounds = lambda *a: None
    stress.load_all_tests = lambda f: []
    stress.save_tests = lambda f, tests: True

    def fake_run(program, data, cwd=None, time_limit=2.0, env=None, sess=None):
        if program.endswith('gen.cpp'):
            return (0, '5 5\n', '', False)
        if program.endswith('s.cpp'):
            return (0, '42\n', '', False)
        if case.get('timed_out'):
            return (-1, '', '', True)
        if case.get('memory'):
            if sess is not None:
                sess['last_memory_mb'] = case['memory']
        if case.get('capped'):
            if sess is not None:
                sess['capture_truncated'] = True
            return (0, '', '', False)
        return (case.get('rtcode', 0), case.get('stdout', '42\n'),
                case.get('stderr', ''), False)

    stress._run_program = fake_run
    try:
        sess = stress._new_session('u.cpp', 's.cpp', 'gen.cpp', 2.0, 3)
        if case.get('cancelled'):
            sess['stop_requested'] = True
        stress._run_stress_loop(sess)
    finally:
        (stress._append_stress, stress._compile_program,
         stress._run_program, stress._lang_entry,
         stress._record_stress_rounds, stress.load_all_tests,
         stress.save_tests) = saved
    return _stress_outcome(''.join(chunks), i18n)


def run_checks(rt, pkg):
    """Drive all CASES through the five paths and compare verdicts."""
    fake = sys.modules['sublime']
    saved_timeout = fake.set_timeout
    saved_platform = fake.platform
    # The suite's fake sublime never runs set_timeout callbacks; these paths
    # rely on the main-thread hop (on_done / stress appends), so drive them
    # synchronously for the duration of this test.
    fake.set_timeout = lambda fn, delay=0: fn()
    fake.platform = lambda: ('windows' if os.name == 'nt' else
                             ('osx' if sys.platform == 'darwin' else 'linux'))
    try:
        tm = importlib.import_module(pkg + '.test_manager')
        par = importlib.import_module(pkg + '.core.cph_parallel')
        inter = importlib.import_module(pkg + '.core.cph_interactive')
        stress = importlib.import_module(pkg + '.cph_stress')
        i18n = importlib.import_module(pkg + '.core.cph_i18n')
        runners = (
            ('serial', lambda c: _serial_verdict(tm, c)),
            ('parallel', lambda c: _parallel_verdict(par, c)),
            ('benchmark', lambda c: _benchmark_verdict(par, c)),
            ('interactive', lambda c: _interactive_verdict(inter, c)),
            ('stress', lambda c: _stress_verdict(stress, i18n, c)),
        )
        for case_id, expected, case in CASES:
            for path_name, fn in runners:
                try:
                    got = fn(case)
                except Exception as e:
                    got = 'ERROR %s: %s' % (type(e).__name__, e)
                rt.check('%s: %s -> %s' % (path_name, case_id, expected),
                         got == expected, 'got %r' % (got,))
    finally:
        fake.set_timeout = saved_timeout
        fake.platform = saved_platform


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import run_tests as rt
    rt._install_fake_sublime()
    pkg = rt._load_package()
    run_checks(rt, pkg)
    print('%d checks, %d failures' % (rt.CHECKS[0], len(rt.FAILURES)))
    return 1 if rt.FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
