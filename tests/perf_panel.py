"""Measure a 100-card panel refresh (update_configs) for check_perf.py.

Run standalone:  python tests/perf_panel.py
Prints the full refresh and the incremental (one changed card) timings.
"""

import importlib
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import run_tests as rt


def main():
    rt._install_fake_sublime()
    fake = sys.modules['sublime']
    fake.set_timeout = lambda fn, delay=0: None
    fake.platform = lambda: ('windows' if os.name == 'nt' else 'linux')
    # Serve the real templates/CSS from disk (the suite's fake returns a
    # placeholder div, which would make the measurement meaningless).
    def load_resource(name):
        parts = name.split('/', 2)
        rel = parts[2] if len(parts) > 2 else name
        with open(os.path.join(ROOT, rel), 'r', encoding='utf-8') as f:
            return f.read()
    fake.load_resource = load_resource
    pkg = rt._load_package()
    tm = importlib.import_module(pkg + '.test_manager')

    class FakeProcess(object):
        is_run = False
        def set_calls(self, *a): pass
        def run(self, *a, **k): pass
        def write(self, s): pass
        def close_stdin(self): pass
        def is_stopped(self): return 0
        def get_time_limit_ms(self): return 1000
        def get_memory_limit_mb(self): return 256

    tests = []
    for i in range(100):
        card = tm.CphTestManagerCommand.Test('1 2 3\n')
        card.rtcode = '0'
        card.runtime = 10 + i
        card.memory = 12.5
        card.stdout = 'x' * 40
        tests.append(card)
    noop = lambda *a, **k: None
    tester = tm.CphTestManagerCommand.Tester(
        FakeProcess(), noop, noop, noop, noop, sync_out=False, tests=tests, epoch=1)
    tester.prog_out = [t.stdout for t in tests]
    mgr = tm.CphTestManagerCommand.__new__(tm.CphTestManagerCommand)
    mgr.view = fake.View()
    mgr.tester = tester
    mgr.on_test_action = lambda *a, **k: None
    mgr.on_accdec_action = lambda *a, **k: None
    mgr.schedule_auto_fit_panel_width = lambda *a, **k: None
    mgr.update_summary_bar = lambda *a, **k: None
    mgr.test_phantoms = []

    tester.test_iter = len(tests)
    # warm up (resource cache, first call)
    mgr.update_configs()
    t0 = time.time()
    for _ in range(5):
        mgr.update_configs()
    full_ms = (time.time() - t0) / 5 * 1000.0

    # Incremental benchmark runs on an already-rendered 100-card panel (do
    # NOT clear test_phantoms between iterations - clearing them measured an
    # artificial fresh state instead of a real single-card update).
    tester.proc_run = False
    tester.test_iter = len(tests)
    mgr.update_configs()
    tester.tests[50].runtime = 77
    t0 = time.time()
    for k in range(20):
        mgr.update_configs(only_ids=[50])
    inc_ms = (time.time() - t0) / 20 * 1000.0
    print('  100-card full refresh   : %.2f ms' % full_ms)
    print('  100-card incremental(1) : %.2f ms' % inc_ms)
    return 0


if __name__ == '__main__':
    sys.exit(main())
