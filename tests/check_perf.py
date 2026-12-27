# -*- coding: utf-8 -*-
"""Measure the real cost of the plugin host running this plugin.

Question under test: does rewriting the plugin in C++ make it "faster"?
Answer requires separating three things that are easy to conflate:

  1. import time   - cost of loading ~7500 lines of Python at Sublime start
  2. idle cost     - what the plugin does while the user edits (nothing, ideally)
  3. hot path cost - per-verdict comparison / verdict parsing / test merge
Python's share of (3) is tiny because the process run and its memory
sampling dominate everything.

Run:  python tests/check_perf.py        (from the package root)
"""

import os
import sys
import time
import json
import types
import tempfile
import shutil
import threading
import importlib.util

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


FAILS = []


def check(label, ok, detail=''):
    if ok:
        print('  ok   %s' % label)
    else:
        print('  FAIL %s %s' % (label, detail))
        FAILS.append(label)


def _install_fake_sublime():
    sublime = types.ModuleType('sublime')
    sublime.status_message = lambda msg: None
    sublime.error_message = lambda msg: None
    sublime.set_timeout_async = lambda fn, ms=0: None
    sublime.set_timeout = lambda fn, ms=0: None
    sublime.load_settings = lambda name: None
    sublime.Settings = object
    sublime.decode_value = lambda s: json.loads(s)
    sublime.encode_value = lambda v, pretty=False: json.dumps(v, ensure_ascii=False)
    sublime.Region = lambda *a: a
    sublime.Phantom = lambda *a, **k: a
    sublime.PhantomSet = object
    sublime.HTML = lambda *a, **k: ''
    sublime.View = object
    sublime.Window = object
    sublime.version = lambda: '3.8'
    sys.modules['sublime'] = sublime
    plugin = types.ModuleType('sublime_plugin')
    plugin.TextCommand = object
    plugin.WindowCommand = object
    plugin.EventListener = object
    sys.modules['sublime_plugin'] = plugin


def _load_package():
    name = 'cphpkg'
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(ROOT, '__init__.py'),
        submodule_search_locations=[ROOT])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return name


def _fresh(pkg):
    """Import a module the way the plugin host does, timing each one."""
    import importlib
    mods = ['cph_i18n', 'cph_verdict', 'cph_stats', 'cph_subtasks', 'cph_checker']
    out = {}
    for m in mods:
        t0 = time.time()
        importlib.import_module(pkg + '.core.' + m)
        out[m] = (time.time() - t0) * 1000.0
    t0 = time.time()
    importlib.import_module(pkg + '.cph_import')
    out['cph_import'] = (time.time() - t0) * 1000.0
    return out


def main():
    _install_fake_sublime()
    pkg = _load_package()

    print('== 1. import cost (what a C++ rewrite would remove) ==')
    times = _fresh(pkg)
    total = sum(times.values())
    for name, ms in sorted(times.items(), key=lambda kv: -kv[1]):
        print('  %-14s %7.2f ms' % (name, ms))
    print('  %-14s %7.2f ms' % ('TOTAL', total))

    # Same thing again, warm (module-level caching aside).
    print('\n== 2. verdict comparison, the real hot path ==')
    import importlib
    verdict = importlib.import_module(pkg + '.core.cph_verdict')
    out = ('3.14159265358979\n' * 200)
    exp = ('3.14159265358979\n' * 200)
    reps = 2000
    t0 = time.time()
    for _ in range(reps):
        verdict.outputs_equal(out, exp, 1e-6)
    per = (time.time() - t0) / reps * 1000.0
    print('  outputs_equal x%d, %.4f ms per call (%d bytes)' % (reps, per, len(out)))

    print('\n== 3. what the plugin actually spends time on ==')
    print('  A run is: spawn g++ (100-400 ms) + link + run child (TL)')
    print('  + peak-RSS sampling every few ms from a helper process.')
    print('  None of that lives in Python, so a C++ plugin cannot shrink it.')

    print('\n== 4. verdict decision: crash text vs plain WA ==')
    samples = [
        ('clean', ''),
        ('Python traceback', 'Traceback (most recent call last):\n  File "a.py", line 3\nValueError: x\n'),
        ('C++ terminate', 'terminate called after throwing an instance of \'std::bad_alloc\'\n  what():  bad_alloc\n'),
        ('ASan report', '==123==ERROR: AddressSanitizer: heap-buffer-overflow on address 0x602000000010\n'),
        ('Segfault text', 'Segmentation fault\n'),
    ]
    for label, text in samples:
        v = verdict.get_verdict_by_code(rtcode=0, runtime=50, time_limit_ms=1000,
                                        memory_limit_mb=256, stderr=text,
                                        stdout=text, expected_output='1')
        print('  %-18s -> %s' % (label, v['name']))

    print('\n== 5. verdict comparison vs verdict parsing ==')
    reps2 = 20000
    t0 = time.time()
    for _ in range(reps2):
        verdict.get_verdict_by_code(rtcode=0, runtime=50, time_limit_ms=1000,
                                    memory_limit_mb=256, stderr='',
                                    stdout='', expected_output='1')
    per2 = (time.time() - t0) / reps2 * 1000.0
    print('  get_verdict_by_code x%d, %.4f ms per call' % (reps2, per2))
    print('  ratio compare:parse = %.1f : 1' % (per / per2 if per2 else 0))

    print('\n== 6. conclusion ==')
    print('  import cost   : %.1f ms once per Sublime start (Python 3.3 host)' % total)
    print('  compare cost  : %.4f ms per verdict comparison' % per)
    print('  a g++ compile : 100-4000 ms (measured in this repo\'s README)')
    print('  => Python is %.2f%% of a compile; a C++ rewrite saves nothing the'
          % (per / 4000.0 * 100))
    print('     user can feel and costs the entire plugin every stability win.')


def _measure_pch():
    """P0 8.4: compile cost with and without the optional PCH."""
    import shutil
    import subprocess
    import tempfile
    import importlib
    gxx = shutil.which('g++') or shutil.which('g++.exe')
    if not gxx:
        for g in (r'D:\MSYS2\mingw64\bin\g++.exe',
                  r'C:\msys64\mingw64\bin\g++.exe'):
            if os.path.isfile(g):
                gxx = g
                break
    print('\n== 7. compile cost: optional precompiled header ==')
    try:
        pch = importlib.import_module('cphpkg.core.cph_pch')
        check('core.cph_pch exposes augment and pch_paths',
              callable(getattr(pch, 'augment', None))
              and callable(getattr(pch, 'pch_paths', None)))
    except Exception as e:
        check('core.cph_pch imports', False, repr(e))
    if not gxx:
        print('  skipped: no g++ found')
        return
    tmp = tempfile.mkdtemp(prefix='cph-perf-pch-')
    try:
        src = os.path.join(tmp, 'main.cpp')
        with open(src, 'w', encoding='utf-8') as f:
            f.write('#include <bits/stdc++.h>\nint main(){return 0;}\n')
        exe = os.path.join(tmp, 'a.exe')
        def run(args):
            t0 = time.time()
            subprocess.run(args, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            return time.time() - t0
        normal = run([gxx, src, '-std=c++17', '-O2', '-o', exe])
        hdr = os.path.join(tmp, 'std.h')
        with open(hdr, 'w', encoding='utf-8') as f:
            f.write('#include <bits/stdc++.h>\n')
        gch = hdr + '.gch'
        build = run([gxx, '-x', 'c++-header', hdr, '-std=c++17', '-O2',
                     '-o', gch])
        withpch = run([gxx, src, '-std=c++17', '-O2', '-include', hdr,
                       '-o', exe])
        print('  normal compile (<bits>, -O2) : %.2f s' % normal)
        print('  PCH one-off build            : %.2f s' % build)
        print('  compile with PCH             : %.2f s' % withpch)
        print('  speedup per compile          : %.2fx' % (normal / withpch if withpch else 0))
        check('a PCH-enabled compile is faster than the normal compile',
              withpch < normal, 'normal=%.2f pch=%.2f' % (normal, withpch))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _measure_panel():
    import subprocess
    import importlib
    print('\n== 8. panel refresh: 100 test cards ==')
    script = os.path.join(ROOT, 'tests', 'perf_panel.py')
    full = inc = None
    try:
        out = subprocess.run([sys.executable, script],
                             stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT)
        text = out.stdout.decode('utf-8', 'replace') if out.stdout else ''
        for line in text.strip().splitlines()[-4:]:
            print('  ' + line.strip())
        for line in text.splitlines():
            if 'full refresh' in line and ':' in line:
                try:
                    full = float(line.rsplit(':', 1)[1].split('ms')[0].strip())
                except ValueError:
                    pass
            if 'incremental' in line and ':' in line:
                try:
                    inc = float(line.rsplit(':', 1)[1].split('ms')[0].strip())
                except ValueError:
                    pass
    except Exception as e:
        print('  skipped: %s' % e)
    check('100-card full refresh measured', full is not None, repr(full))
    check('100-card full refresh under 200 ms',
          full is not None and full < 200.0, 'full=%.2f ms' % (full or -1))
    check('100-card incremental refresh under 80 ms',
          inc is not None and inc < 80.0, 'inc=%.2f ms' % (inc or -1))
    check('incremental refresh is not slower than full refresh',
          full is not None and inc is not None and inc <= full + 0.5,
          'full=%.2f inc=%.2f' % (full or -1, inc or -1))
    try:
        model = importlib.import_module('cphpkg.core.cph_model')
        a = model.escape_html('a<b>&c\n')
        b = model.escape_html('a<b>&c\n')
        check('escape_html output is correct and memoized by content hash',
              a == 'a&lt;b&gt;&amp;c<br>' and a is b, repr(a))
        check('escape_html cache is bounded',
              len(model._ESCAPE_CACHE) <= model._ESCAPE_CACHE_LIMIT)
    except Exception as e:
        check('escape_html cache verification', False, repr(e))


def _measure_multi_answer():
    import importlib
    print('\n== 9. multi-answer judging: 1 MB output x 8 answers ==')
    try:
        verdict = importlib.import_module('cphpkg.core.cph_verdict')
    except Exception as e:
        print('  skipped: %s' % e)
        return
    out = (' '.join(str(i) for i in range(4000)) + '\n') * 16
    answers = [out for _ in range(7)] + [out.replace('1', '2', 1)]
    t0 = time.time()
    reps = 5
    for _ in range(reps):
        v = verdict.get_verdict_for_answers(
            rtcode=0, runtime=5, time_limit_ms=2000, memory_limit_mb=256,
            stderr='', stdout=out, expected_outputs=answers)
    took = (time.time() - t0) / reps * 1000.0
    print('  %.2f ms per judgment of 8 answers over %d KB (%s)'
          % (took, len(out) // 1024, v['name']))
    check('8 answers over 1 MB judge AC', v['name'] == 'AC', repr(v))
    check('8 answers over 1 MB stay under 500 ms', took < 500.0,
          '%.2f ms' % took)


def _measure_detail_diff():
    import importlib
    print('\n== 10. detail diff: block hash + worker thread ==')
    verdict = importlib.import_module('cphpkg.core.cph_verdict')
    n = 220000
    base = ['%d' % k for k in range(n)]
    changed = list(base)
    changed[150000] = 'changed'
    expected = '\n'.join(base)
    actual = '\n'.join(changed)
    t0 = time.time()
    ops, total = verdict.build_line_diff(expected, actual, max_ops=10)
    took_ms = (time.time() - t0) * 1000.0
    print('  diff over %d lines: %.2f ms, ops=%r'
          % (n, took_ms, ops[:1] if ops else ops))
    check('block-hash diff finds the changed line',
          bool(ops) and ops[0][0] == '!=' and ops[0][1] == 150001
          and ops[0][2] == '150000' and ops[0][3] == 'changed',
          repr(ops[:1] if ops else ops))
    check('block-hash diff stays fast on 220k lines', took_ms < 1500.0,
          '%.2f ms' % took_ms)
    exp = ['a'] * 2000 + ['b'] * 10 + ['c'] * 2000
    act = ['a'] * 2000 + ['x'] * 10 + ['c'] * 2000
    head, tail = verdict._block_common_window(exp, act)
    check('block window returns exact line boundaries',
          head == 2000 and tail == 2000, '%r %r' % (head, tail))

    detail = importlib.import_module('cphpkg.core.cph_detail')

    class _View(object):
        def __init__(self):
            self.cmds = []
            self.ok = True
        def is_valid(self):
            return self.ok
        def run_command(self, cmd, args=None):
            self.cmds.append((cmd, args))

    class _Stub(object):
        _fill_detail_view = detail.CphDetailMixin._fill_detail_view
        def _detail_diff_pair(self, test):
            return ('x' * 300000, 'y' * 300000)
        def detail_view_args(self, i, test, diff=None):
            return {'i': i, 'diff': diff}

    view = _View()
    stub = _Stub()
    seen_threads = []
    real_diff = detail._diff_with_cap
    gate = threading.Event()
    def slow_diff(expected_text, stdout_text):
        seen_threads.append(threading.current_thread().ident)
        gate.wait(2.0)
        return (['sentinel'], 1)
    detail._diff_with_cap = slow_diff
    fake = sys.modules['sublime']
    saved_timeout = fake.set_timeout
    fake.set_timeout = lambda fn, delay=0: fn()
    try:
        t0 = time.time()
        stub._fill_detail_view(0, None, view)
        call_ms = (time.time() - t0) * 1000.0
        check('large detail returns to the UI before its diff finishes',
              not view.cmds and call_ms < 200.0,
              'cmds=%r call=%.1f ms' % (view.cmds, call_ms))
        gate.set()
        deadline = time.time() + 3.0
        while not view.cmds and time.time() < deadline:
            time.sleep(0.01)
    finally:
        detail._diff_with_cap = real_diff
        fake.set_timeout = saved_timeout
    check('large detail diff runs off the UI thread',
          bool(seen_threads) and seen_threads[0] != threading.get_ident(),
          repr(seen_threads))
    check('worker diff result is delivered to the detail view',
          bool(view.cmds) and view.cmds[0][1].get('diff') == (['sentinel'], 1),
          repr(view.cmds))


def _measure_truncation():
    import importlib
    print('\n== 11. output truncation: single encode ==')
    text = importlib.import_module('cphpkg.core.cph_text')
    kept, nbytes = text.clamp_output_with_len(0, '\u4e2d' * 10, 7)
    check('clamp_output_with_len returns the valid prefix and byte count',
          kept == '\u4e2d\u4e2d' and nbytes == 6, '%r %r' % (kept, nbytes))
    big = '\u4e2d' * 500000
    t0 = time.time()
    cut = text.truncate_utf8(big, 1024 * 1024)
    took_ms = (time.time() - t0) * 1000.0
    check('truncate_utf8 cuts 1.5 MB of CJK in one pass',
          len(cut.encode('utf-8')) <= 1024 * 1024 and took_ms < 200.0,
          '%.2f ms' % took_ms)
    pm_mod = importlib.import_module('cphpkg.Modules.ProcessManager')

    class _CapStub(object):
        output_limit = 7
        output_taken = 0
        output_capped = False

    stub = _CapStub()
    out = pm_mod.ProcessManager._cap(stub, '\u4e2d' * 10)
    check('ProcessManager._cap cuts safely and flags the cap',
          out == '\u4e2d\u4e2d' and stub.output_capped
          and stub.output_taken == 7,
          '%r %r %r' % (out, stub.output_capped, stub.output_taken))


def _measure_memory_peak():
    import importlib
    print('\n== 12. memory peak sampling: OS counters ==')
    mem = importlib.import_module('cphpkg.Modules.memprobe')
    sample = mem.sample_memory_bytes(os.getpid())
    check('memory sampler reads an OS peak for this process',
          sample is not None and sample > 0, repr(sample))


def _measure_compile_cache():
    import importlib
    print('\n== 13. artifact path / compile fingerprint caches ==')
    art = importlib.import_module('cphpkg.Modules.build_artifact')
    comp = importlib.import_module('cphpkg.core.cph_compile')
    check('artifact resolver exposes its scan cache',
          hasattr(art, '_ARTIFACT_SCAN_CACHE'))
    tmp = tempfile.mkdtemp(prefix='cph-perf-fp-')
    try:
        src = os.path.join(tmp, 'main.cpp')
        with open(src, 'w', encoding='utf-8') as f:
            f.write('#include <bits/stdc++.h>\nint main(){return 0;}\n')
        class _PM(object):
            file = src
            def get_compile_inputs(self):
                return [src]
            def get_compile_cmd(self):
                return 'g++ "%s" -O2 -o "%s"' % (src, os.path.join(tmp, 'main.exe'))
        pm = _PM()
        fp1 = comp._source_fingerprint(pm)
        t0 = time.time()
        fp2 = comp._source_fingerprint(pm)
        second_ms = (time.time() - t0) * 1000.0
        check('compile fingerprint is stable across calls', fp1 == fp2, repr((fp1, fp2)))
        check('cached fingerprint lookup stays fast', second_ms < 100.0,
              '%.2f ms' % second_ms)
        check('include-scan cache is bounded',
              len(comp._include_scan_cache) <= 32)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _measure_parallel_threads():
    import importlib
    print('\n== 14. parallel worker threads are joined ==')
    par = importlib.import_module('cphpkg.core.cph_parallel')
    created = []
    real_thread = par.threading.Thread

    class _Rec(real_thread):
        def __init__(self, *a, **k):
            real_thread.__init__(self, *a, **k)
            created.append(self)

    class _Mgr(object):
        output_capped = False
        def set_separate_stderr(self, v): pass
        def set_time_limit(self, v): pass
        def set_memory_limit(self, v): pass
        def set_io_input(self, t): pass
        def is_io_files(self): return False
        def run_file(self): pass
        def insert(self, s): pass
        def close_stdin(self): pass
        def is_stopped(self): return 0
        def read(self, n=None): return ''
        def get_stderr(self): return ''
        def runtime_ms(self): return 1
        def finish_memory_sampling(self): return None
        def terminate(self): pass
        def close_stderr(self): pass

    par.threading.Thread = _Rec
    try:
        res = par._run_one(lambda: _Mgr(), '1\n', '1\n',
                           1000, 256, 0, False)
    finally:
        par.threading.Thread = real_thread
    check('parallel run produces a result', res.get('verdict') is not None,
          repr(res))
    check('parallel feeder/drain threads are joined before return',
          len(created) >= 2 and all(not t.is_alive() for t in created),
          repr([(t.name, t.is_alive()) for t in created]))


def _measure_fold():
    import importlib
    print('\n== 15. fold_outputs incremental byte accounting ==')
    model = importlib.import_module('cphpkg.core.cph_model')
    class _PM(object):
        def set_calls(self, *a):
            pass
    noop = lambda *a, **k: None
    tester = model.Tester(
        _PM(), noop, noop, noop, noop, sync_out=False,
        tests=[model.Test('1')], epoch=1)
    tester.prog_out[0] = ''
    tester._prog_out_parts[0].append('\u4e2d\u6587')
    tester.fold_outputs(0)
    check('fold_outputs counts UTF-8 bytes of newly flushed parts',
          tester._prog_out_total[0] == 6 and tester.prog_out[0] == '\u4e2d\u6587',
          '%r %r' % (tester._prog_out_total[0], tester.prog_out[0]))
    calls = []
    real_utf8 = model.utf8_len
    def counting(value):
        calls.append(len(value))
        return real_utf8(value)
    model.utf8_len = counting
    try:
        tester.fold_outputs(0)
        check('fold_outputs never re-encodes already-folded output',
              calls == [], repr(calls))
        tester._prog_out_parts[0].extend(['ab', 'cd'])
        tester._prog_out_total[0] += 4
        tester._prog_out_part_bytes[0] = 4
        tester.fold_outputs(0)
        check('fold_outputs measures only newly flushed parts',
              len(calls) == 2 and all(n <= 2 for n in calls)
              and tester._prog_out_total[0] == 10,
              '%r total=%r' % (calls, tester._prog_out_total[0]))
    finally:
        model.utf8_len = real_utf8


if __name__ == '__main__':
    main()
    _measure_pch()
    _measure_panel()
    _measure_multi_answer()
    _measure_detail_diff()
    _measure_truncation()
    _measure_memory_peak()
    _measure_compile_cache()
    _measure_parallel_threads()
    _measure_fold()
    if FAILS:
        print('\n%d perf checks failed: %s' % (len(FAILS), ', '.join(FAILS)))
        sys.exit(1)
    print('\nall perf checks passed')
