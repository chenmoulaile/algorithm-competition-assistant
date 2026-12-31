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
import shlex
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
    print('  import cost   : %.1f ms once per Sublime start (Python 3.8/3.14 host)' % total)
    print('  compare cost  : %.4f ms per verdict comparison' % per)
    print('  a g++ compile : 100-4000 ms (measured in this repo\'s README)')
    print('  => Python is %.2f%% of a compile; a C++ rewrite saves nothing the'
          % (per / 4000.0 * 100))
    print('     user can feel and costs the entire plugin every stability win.')


def _pch_argv_from_cmd(cmd):
    if os.name != 'nt':
        return shlex.split(cmd)
    parts = shlex.split(cmd, posix=False)
    return [p[1:-1] if len(p) >= 2 and p[0] == '"' and p[-1] == '"' else p
            for p in parts]


def _compile_timed(cmd, extra_args=None):
    import subprocess
    args = _pch_argv_from_cmd(cmd)
    if extra_args:
        # Insert extra driver flags right after the compiler argv[0].
        args = [args[0]] + list(extra_args) + args[1:]
    t0 = time.perf_counter()
    proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    took = time.perf_counter() - t0
    err = (proc.stderr or b'').decode('utf-8', 'replace')
    return proc.returncode, took, err


def _find_cxx():
    import shutil
    for name in ('g++', 'clang++', 'g++.exe', 'clang++.exe'):
        found = shutil.which(name)
        if found:
            return found
    for guess in (r'D:\MSYS2\mingw64\bin\g++.exe',
                  r'C:\msys64\mingw64\bin\g++.exe'):
        if os.path.isfile(guess):
            return guess
    return None


def _verify_pch_loaded(pch, compiler, flags, hdr, prebuilt, tmp):
    """Prove the PCH binary itself is loaded, not silently skipped to text.

    The probe source has ZERO #include lines yet uses std::vector and std::cout;
    -include-pch (Clang) errors on an unreadable PCH and GCC -include must show
    the .gch in -H output with no invalid-PCH warning.
    """
    import subprocess
    proof = os.path.join(tmp, 'proof.cpp')
    with open(proof, 'w', encoding='utf-8') as f:
        f.write('int main(){ std::vector<int> v(3, 7); std::cout << v[0]; return 0; }\n')
    exe = os.path.join(tmp, 'proof.exe')
    pch_args = (['-include-pch', prebuilt]
                if pch._compiler_kind(compiler, flags) == 'clang'
                else ['-include', hdr])
    args = [compiler, proof, '-std=c++17', '-O2', '-H', '-Winvalid-pch'] \
        + pch_args + ['-o', exe]
    proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    err = (proc.stderr or b'').decode('utf-8', 'replace')
    bad_words = ('invalid pch', 'invalid precompiled', 'was ignored', 'not a clang pch')
    clean = not any(w in err.lower() for w in bad_words)
    gcc_mark = True
    if pch._compiler_kind(compiler, flags) != 'clang':
        gcc_mark = any(line.startswith('!') and '.gch' in line
                       for line in err.splitlines())
    return proc.returncode == 0 and clean and gcc_mark, err[-300:]


def _measure_pch():
    """P0 8.4: compile cost with and without the optional PCH, on real g++/clang++."""
    import tempfile
    import importlib
    print('\n== 7. compile cost: optional precompiled header ==')
    gxx = _find_cxx()
    try:
        pch = importlib.import_module('cphpkg.core.cph_pch')
        csettings = importlib.import_module('cphpkg.core.cph_settings')
        check('core.cph_pch exposes augment and pch_paths',
              callable(getattr(pch, 'augment', None))
              and callable(getattr(pch, 'pch_paths', None)))
    except Exception as e:
        check('core.cph_pch imports', False, repr(e))
        return
    if not gxx:
        print('  skipped: no g++/clang++ found')
        return
    settings = csettings.get_settings()
    if not isinstance(settings, dict):
        settings = {}
        csettings.init_settings(settings)
    saved_enabled = settings.get('pch_enabled', None)
    had_enabled = 'pch_enabled' in settings
    old_dir = os.environ.get('CPH_PCH_DIR')
    tmp = tempfile.mkdtemp(prefix='cph-perf-pch-')
    try:
        settings['pch_enabled'] = True
        os.environ['CPH_PCH_DIR'] = os.path.join(tmp, 'cache')
        info = pch.pch_paths('"%s" x.cpp -std=c++17 -O2 -o x.exe' % gxx)
        compiler, flags, hdr, prebuilt = info
        src = os.path.join(tmp, 'main.cpp')
        with open(src, 'w', encoding='utf-8') as f:
            f.write(pch.benchmark_source(compiler, flags))
        exe = os.path.join(tmp, 'a.exe')
        cmd = '"%s" "%s" -std=c++17 -O2 -o "%s"' % (gxx, src, exe)

        t0 = time.perf_counter()
        aug = pch.augment(cmd, src)
        first_build = time.perf_counter() - t0
        check('PCH augment builds a real PCH artifact via production path',
              aug != cmd and os.path.isfile(prebuilt),
              'aug=%r exists=%s' % (aug, os.path.isfile(prebuilt)))
        loaded_ok, why = _verify_pch_loaded(pch, compiler, flags, hdr,
                                            prebuilt, tmp)
        check('compiler actually loads the built PCH (zero-#include probe)',
              loaded_ok, why)

        normal_times, pch_times = [], []
        normal_ok = pch_ok = True
        for _ in range(5):
            rc_n, dt_n, err_n = _compile_timed(cmd)
            rc_p, dt_p, err_p = _compile_timed(aug)
            if rc_n != 0:
                normal_ok = False
            if rc_p != 0:
                pch_ok = False
            normal_times.append(dt_n)
            pch_times.append(dt_p)
        normal_times.sort()
        pch_times.sort()
        n_best, p_best = normal_times[0], pch_times[0]
        n_med, p_med = normal_times[2], pch_times[2]
        print('  header mode: %s' % ('bits/stdc++.h' if 'bits/stdc++.h' in pch.benchmark_source(compiler, flags) else 'portable standard headers'))
        print('  normal compile (-O2, min/median of 5) : %.3f s / %.3f s' % (n_best, n_med))
        print('  PCH one-off build                     : %.3f s' % first_build)
        print('  compile with PCH (min/median of 5)    : %.3f s / %.3f s' % (p_best, p_med))
        print('  speedup per compile                   : %.2fx' % (n_best / p_best if p_best else 0))
        check('both normal and PCH compiles actually succeed', normal_ok and pch_ok,
              'normal_ok=%s pch_ok=%s' % (normal_ok, pch_ok))
        check('a PCH-enabled compile is faster than the normal compile',
              p_best < n_best, 'normal_best=%.3f pch_best=%.3f' % (n_best, p_best))
    finally:
        if had_enabled:
            settings['pch_enabled'] = saved_enabled
        else:
            settings.pop('pch_enabled', None)
        if old_dir is None:
            os.environ.pop('CPH_PCH_DIR', None)
        else:
            os.environ['CPH_PCH_DIR'] = old_dir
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
    import subprocess
    print('\n== 12. memory peak sampling: OS counters ==')
    mem = importlib.import_module('cphpkg.Modules.memprobe')
    sample = mem.sample_memory_bytes(os.getpid())
    check('memory sampler reads an OS peak for this process',
          sample is not None and sample > 0, repr(sample))

    # Short-lived spike: 64 MB touched and freed before exit. On POSIX the
    # exact per-child ru_maxrss captured by poll_proc's wait4 must see it
    # without relying on any polling sample; on Windows PeakWorkingSetSize
    # read while the process handle is open must also see it.
    cph_proc = importlib.import_module('cphpkg.core.cph_proc')
    if os.name != 'nt':
        code = ('b = bytearray(64 * 1024 * 1024)\n'
                'for i in range(0, len(b), 4096): b[i] = 1\n'
                'b = None\n')
        proc = cph_proc.popen([sys.executable, '-c', code],
                              stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
        rc = cph_proc.wait_proc(proc, timeout=30)
        peak = cph_proc.peak_rss_bytes(proc)
        check('POSIX wait4 rusage captures a 64 MB spike freed before exit',
              rc == 0 and peak >= 32 * 1024 * 1024,
              'rc=%r peak_mb=%.1f' % (rc, peak / 1048576.0))
    else:
        code = ('import sys, time\n'
                'b = bytearray(64 * 1024 * 1024)\n'
                'for i in range(0, len(b), 4096): b[i] = 1\n'
                'sys.stdout.write("READY\\n"); sys.stdout.flush()\n'
                'time.sleep(2.0)\n')
        proc = subprocess.Popen([sys.executable, '-c', code],
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
        ready = []
        def _wait_ready():
            try:
                ready.append(proc.stdout.readline())
            except Exception:
                pass
        reader = threading.Thread(target=_wait_ready)
        reader.daemon = True
        peak = 0
        try:
            reader.start()
            reader.join(timeout=15.0)
            peak = mem.sample_memory_bytes(proc.pid) or 0
        finally:
            cph_proc.kill_tree(proc)
        check('Windows PeakWorkingSetSize sees a 64 MB working-set allocation',
              bool(ready) and peak >= 32 * 1024 * 1024,
              'ready=%r peak_mb=%.1f' % (ready, peak / 1048576.0))


def _measure_compile_cache():
    import importlib
    print('\n== 13. artifact path / compile fingerprint caches ==')
    art = importlib.import_module('cphpkg.Modules.build_artifact')
    comp = importlib.import_module('cphpkg.core.cph_compile')
    check('artifact resolver exposes its scan cache',
          hasattr(art, '_ARTIFACT_SCAN_CACHE'))
    # Behavior check: a repeated non-direct lookup must not re-scan the folder,
    # and a directory change (new file) invalidates the cached answer.
    art_tmp = tempfile.mkdtemp(prefix='cph-perf-art-')
    real_scan = art._scan_artifact
    scans = [0]
    def counting_scan(*a, **k):
        scans[0] += 1
        return real_scan(*a, **k)
    try:
        candidate = os.path.join(art_tmp, 'mangled-name.exe')
        open(candidate, 'w').close()
        wanted = os.path.join(art_tmp, 'other-wanted.exe')
        art._ARTIFACT_SCAN_CACHE.clear()
        art._scan_artifact = counting_scan
        r1 = art.resolve_artifact(wanted, art_tmp, started_at=time.time() - 10)
        r2 = art.resolve_artifact(wanted, art_tmp, started_at=time.time() - 10)
        first_scans = scans[0]
        check('artifact lookup resolves the directory candidate', r1 == candidate, repr(r1))
        check('second artifact lookup hits the cache (one directory scan)',
              r2 == r1 and first_scans == 1 and scans[0] == 1,
              'scans=%r' % scans[0])
    finally:
        art._scan_artifact = real_scan
        shutil.rmtree(art_tmp, ignore_errors=True)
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
