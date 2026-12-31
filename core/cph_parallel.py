"""Algorithm Competition Assistant - 并行跑全部测试点

串行跑的时候，总耗时 ≈ 时限 × 测试点数：5 个点里有 2 个 TLE，就得干等 2×TL。
这里用一个小的 worker 池（默认 4）同时跑，墙钟时间大约降到 1/4。

设计要点：

- **每个测试点一个独立的 ProcessManager**：各自一个进程、各自的管道和 stderr
  临时文件，worker 之间不共享任何可变状态（串行路径里复用的那个实例在这里
  不能用）。
- 时限由我们自己看门：超时就 terminate，判定沿用主流程的口径
  （被我们杀掉 + 崩溃特征 → RE，否则 TLE）。
- 结果全部算完后再用 ``sublime.set_timeout`` 回主线程写 UI，工作线程不碰视图。

放在 core/ 是因为根级插件模块之间不允许互相 import（Package Control 审查规则）。
ProcessManager 由调用方以工厂函数传入，core 不反向依赖 Modules。
"""

import threading
import time

import sublime

from .cph_verdict import (get_verdict, get_verdict_for_answers,
                          find_crash_location, looks_like_crash,
                          apply_output_limit)
from . import cph_judge
from .cph_gdb_trace import names_source as _names_source

#: Extra allowance on top of the time limit before we kill a run. It covers
#: only this loop's poll step - the moment we *notice* the program is over
#: the limit, not how long it is allowed to run. The verdict itself is made
#: from the measured runtime against the plain limit, so a run is never given
#: more time here than a judge would give it. (test_manager.py carries the
#: same constant as _TLE_KILL_GRACE_S; root modules and core/ may not import
#: each other, so the two stay separate on purpose.)
_GRACE_SECONDS = 0.05

#: One read() call in the drain thread fetches at most this many bytes; read()
#'s internal buffer makes the syscall itself chunked regardless.
_OUT_CHUNK = 65536


def _replay_crash(manager, source_file, stdin_text, time_limit_ms):
    """(file, line) from a gdb replay of the binary, or None. Never raises."""
    try:
        timeout = 5.0
        if time_limit_ms:
            timeout = min(5.0, max(2.0, float(time_limit_ms) / 1000.0))
        payload = stdin_text.encode('utf-8', 'replace') if isinstance(stdin_text, str) else b''
        return manager.locate_crash(source_file=source_file,
                                    stdin_bytes=payload, timeout=timeout)
    except Exception:
        return None


def _prepare_parallel_manager(make_manager, input_text, time_limit_ms,
                              memory_limit_mb, ignore_stderr, cancel,
                              on_manager):
    """Create and configure the per-test ProcessManager.

    Returns (manager, io_files, cancelled); cancelled is True when the case
    was cancelled before the program could be started.
    """
    if cancel is not None and cancel.is_set():
        return None, False, True
    manager = make_manager()
    if on_manager is not None:
        on_manager(manager)
    if cancel is not None and cancel.is_set():
        # Cancelled between the check above and the spawn: do not start.
        return manager, False, True
    # Same meaning as the setting: true keeps stderr apart (and out of the
    # comparison); false lets it merge into stdout, exactly like the
    # serial manager. Always separating here made ignore_stderr=false
    # behave differently in the two modes.
    manager.set_separate_stderr(bool(ignore_stderr))
    if time_limit_ms:
        manager.set_time_limit(time_limit_ms)
    if memory_limit_mb:
        manager.set_memory_limit(memory_limit_mb)
    # A file-IO problem reads its sample from a file, so the sample has to
    # be on disk before the program starts. For a stdin run this only
    # remembers the text; the manager is duck-typed here, so ask softly.
    set_io_input = getattr(manager, 'set_io_input', None)
    if set_io_input is not None:
        set_io_input(input_text)
    io_files = bool(getattr(manager, 'is_io_files', lambda: False)())
    manager.run_file()
    return manager, io_files, False


def _wait_parallel_process(manager, deadline, cancel):
    """Wait for the child to exit, the deadline, or a cancel request.

    Returns (killed, cancelled).
    """
    killed = False
    cancelled = False
    waiter = getattr(manager, 'wait_for_exit', None)
    if waiter is not None:
        # wait() returns the instant the child dies, so the exit stamp
        # (taken by is_stopped() right after) no longer lags the real
        # death by one poll step - on a 100 ms limit that step alone
        # could flip an AC into a TLE.
        while True:
            if manager.is_stopped() is not None:
                break
            if cancel is not None and cancel.is_set():
                cancelled = True
                try:
                    manager.terminate()
                except Exception:
                    pass
                break
            wait_s = 0.1
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    killed = True
                    try:
                        manager.terminate()
                    except Exception:
                        pass
                    break
                wait_s = min(remaining, 0.1)
            if waiter(wait_s) is not None:
                # Reap and stamp: is_stopped() sees the reaped child and
                # records exit_time with no extra delay.
                manager.is_stopped()
                break
    else:
        while manager.is_stopped() is None:
            if cancel is not None and cancel.is_set():
                cancelled = True
                try:
                    manager.terminate()
                except Exception:
                    pass
                break
            if deadline is not None and time.monotonic() > deadline:
                killed = True
                try:
                    manager.terminate()
                except Exception:
                    pass
                break
            time.sleep(0.01)
    return killed, cancelled


def _finish_parallel_pipes(manager, drain_th, feed_th, chunks, io_files):
    """Join drain/feeder threads; True only when both really exited.

    If the leader exited but a background grandchild still holds the pipe
    open, cleaning our own recorded session group (never the host group)
    lets drain reach EOF so we never read concurrently with a live reader.
    """
    drain_alive = False
    if drain_th is not None:
        drain_th.join(timeout=2)
        if drain_th.is_alive():
            try:
                from . import cph_proc
                raw = getattr(manager, 'process', None)
                if raw is not None:
                    cph_proc.cleanup_session(raw)
            except Exception:
                pass
            drain_th.join(timeout=1)
        drain_alive = drain_th.is_alive()
        if not drain_alive:
            try:
                while True:
                    part = manager.read(_OUT_CHUNK)
                    if not part:
                        break
                    if not io_files:
                        chunks.append(part)
            except Exception:
                pass
    feed_alive = feed_th.is_alive()
    if feed_alive:
        feed_th.join(timeout=1.0)
        feed_alive = feed_th.is_alive()
        if feed_alive:
            try:
                manager.terminate()
            except Exception:
                pass
            feed_th.join(timeout=1.0)
            feed_alive = feed_th.is_alive()
    return not (drain_alive or feed_alive)


def _collect_parallel_outputs(manager, io_files, chunks, started):
    """Measure runtime, output, stderr and memory once the child is gone.

    Returns (rtcode, stdout, stderr, runtime, memory, capped). The runtime is
    measured before read()/get_stderr()/finish_memory_sampling(), which can
    take a noticeable moment on Windows and used to be billed to the program.
    """
    measured = getattr(manager, 'runtime_ms', None)
    runtime = measured() if measured is not None else None
    if runtime is None:
        runtime = int((time.monotonic() - started) * 1000)
    if io_files:
        collect = getattr(manager, 'collect_output', None)
        if collect is not None:
            # File-IO runs: the file the program wrote, and when that file
            # never appeared a note saying so - which is shown as the
            # output rather than judging a blank answer, because "you did
            # not write add.out" is not the same as "wrong answer".
            stdout, io_note = collect()
            if io_note:
                stdout = '\n' + io_note + '\n'
        else:
            stdout = manager.read()
    else:
        stdout = ''.join(chunks)
    stderr = manager.get_stderr()
    try:
        memory = manager.finish_memory_sampling()
    except Exception:
        memory = None
    rtcode = manager.is_stopped()
    capped = bool(getattr(manager, 'output_capped', False))
    return rtcode, stdout, stderr, runtime, memory, capped


def _confirm_timed_out_crash(manager, input_text, time_limit_ms, stderr, stdout):
    """Optional gdb replay for a killed run that printed no crash text."""
    if looks_like_crash(stderr or stdout):
        return None
    return _replay_crash(manager, getattr(manager, 'file', None),
                         input_text, time_limit_ms)


def _apply_parallel_checker(result, judge, input_text, stdout,
                            expected_primary):
    """Optional custom judging (a configured SPJ checker).

    It may replace the verdict and add a message; failures inside it must
    never lose the result we already have. TLE/RE/SK are not output verdicts
    - a real judge never reaches the checker for them - so the checker does
    not get to judge their partial bytes either.
    """
    try:
        replacement = judge(input_text, stdout, expected_primary,
                            result['verdict'])
        if replacement:
            verdict, message = replacement
            if verdict:
                result['verdict'] = verdict
            if message:
                result['message'] = message
    except Exception as e:
        result['message'] = 'checker: %s: %s' % (type(e).__name__, e)


def _locate_parallel_re_crash(result, manager, input_text, time_limit_ms,
                              stdout, stderr):
    """Find the user frame for an RE from stderr or one gdb replay."""
    source_file = getattr(manager, 'file', None)
    location = find_crash_location(stderr or stdout, source_file)
    # A C++ abort names a libstdc++ header, not the user's line; one
    # gdb replay is what turns it into the frame they have to fix.
    if not _names_source(location, source_file):
        replayed = _replay_crash(manager, source_file, input_text,
                                 time_limit_ms)
        if replayed:
            location = replayed
    result['crash'] = location


def _parallel_answers(expected):
    """Normalize expected output(s) into (answers, primary_answer).

    expected is a list of accepted answers for the normal parallel judge
    (one test point can carry several accepted outputs); the interactive and
    benchmark paths still pass a single string. The checker compares against
    the primary answer, because its argv contract only has one answer file.
    """
    if isinstance(expected, (list, tuple)):
        answers = [str(a) for a in expected if a is not None]
    elif expected is None:
        answers = []
    else:
        answers = [str(expected)]
    return answers, (answers[0] if answers else '')


def _record_timed_out_crash(result, manager, input_text, time_limit_ms,
                            stderr, stdout, killed, cancelled):
    """Ask for a gdb replay when a killed run printed no crash text.

    Optional enhancement only: the verdict itself no longer depends on gdb.
    Returns True when a replay confirmed a crash location.
    """
    if not (killed and not cancelled):
        return False
    replayed = _confirm_timed_out_crash(
        manager, input_text, time_limit_ms, stderr, stdout)
    if not replayed:
        return False
    result['crash'] = replayed
    return True


def _judge_parallel_case(result, rtcode, runtime, time_limit_ms,
                         memory_limit_mb, stderr, stdout, expected_answers,
                         memory, cancelled, killed, crash_confirmed,
                         float_tolerance, regard_pe_as_ac):
    """Run the single judge kernel for the parallel path."""
    return cph_judge.judge(
        rtcode=int(rtcode) if rtcode is not None else 0,
        runtime=runtime,
        time_limit_ms=time_limit_ms,
        memory_limit_mb=memory_limit_mb,
        stderr=stderr,
        stdout=stdout,
        expected_outputs=expected_answers,
        memory_used_mb=memory,
        output_capped=bool(result.get('capped', False)),
        cancelled=cancelled,
        timed_out=killed,
        crash_confirmed=crash_confirmed,
        float_tolerance=float_tolerance,
        regard_pe_as_ac=regard_pe_as_ac,
    )


def _run_one(make_manager, input_text, expected, time_limit_ms, memory_limit_mb,
             float_tolerance, regard_pe_as_ac, judge=None, cancel=None,
             on_manager=None, ignore_stderr=True):
    """Run one test in this thread. Never raises: errors become a result.

    cancel is an optional threading.Event owned by the run panel, and
    on_manager receives every ProcessManager created here so closing the
    panel / Ctrl+X can terminate a batch instead of orphaning four workers.
    """
    result = {
        'rtcode': None, 'stdout': '', 'stderr': '', 'runtime': 0,
        'memory': None, 'verdict': None, 'crash': None, 'error': None,
    }
    expected_answers, expected_primary = _parallel_answers(expected)
    manager = None
    try:
        manager, io_files, cancelled = _prepare_parallel_manager(
            make_manager, input_text, time_limit_ms, memory_limit_mb,
            ignore_stderr, cancel, on_manager)
        if cancelled:
            result['verdict'] = get_verdict('skipped')
            return result
        # The program's own clock, taken from the manager the instant Popen
        # returned. Starting it before the spawn (as this path used to) charged
        # ~36 ms of process creation to every single test case, and made the
        # serial and the parallel path disagree about the same binary.
        # monotonic(): the same clock ProcessManager stamps spawn/exit with
        # (time.time() jumps when NTP steps in, and the deadline arithmetic
        # below would move with it).
        started = getattr(manager, 'spawn_time', None) or time.monotonic()
        # The deadline is armed BEFORE the input is fed: a program that never
        # reads stdin blocks the writer once the pipe buffer fills, so the
        # feeding itself needs the watchdog already in place - the old order
        # (insert first, deadline second) parked the whole batch in running
        # forever on exactly that input.
        # No configured limit means no deadline, like the serial path (its
        # watchdog only arms when get_time_limit_ms() is truthy). The old
        # or 10000 silently invented a 10 s limit: the same binary could be
        # AC at 12 s serial and TLE in parallel.
        deadline = None
        if time_limit_ms:
            deadline = started + float(time_limit_ms) / 1000.0 + _GRACE_SECONDS
        def _feed():
            try:
                if input_text:
                    manager.insert(input_text)
                # EOF after the stored sample: a program that reads until the
                # end of stdin would otherwise hang and be reported TLE. An
                # EMPTY stored sample is still a complete input - the judge
                # gives EOF - so it closes stdin too.
                manager.close_stdin()
            except Exception:
                pass
        # A feeder thread, like cph_stress._feed: a program that never
        # reads its stdin parks the writer in write() until the deadline
        # kill closes the pipe - the wait loop below keeps running and
        # the batch no longer stalls.
        feed_th = threading.Thread(target=_feed)
        feed_th.daemon = True
        feed_th.start()

        # A large output would otherwise sit in the pipe unread while this
        # thread polls: past the OS pipe buffer (~64 KB on Linux) the program
        # blocks in write() and a perfectly correct run was killed at the
        # deadline - serial AC, parallel TLE. A drain thread keeps the pipe
        # empty AND accumulates the text, because the verdict below compares
        # it against the expected answer (draining to /dev/null is not an
        # option here). File-IO runs answer in their file and keep the old
        # post-exit read-back.
        chunks = []
        drain_th = None
        # Also for file-IO runs: their ANSWER is in the file, but stdout is
        # still a connected pipe. A program that prints more than the OS
        # buffer blocks in write() and was killed as TLE (or hung forever
        # without a limit). The serial path drains it too; here it is
        # discarded instead of accumulated.
        def _drain_stdout():
            try:
                while manager.is_stopped() is None:
                    part = manager.read(_OUT_CHUNK)
                    if part:
                        if not io_files:
                            chunks.append(part)
                    else:
                        # Either EOF of a stream still at its start or a
                        # chunk the output cap swallowed; both mean "no
                        # data right now", so wait for the process rather
                        # than declaring the stream finished.
                        time.sleep(0.01)
            except Exception:
                pass
        drain_th = threading.Thread(target=_drain_stdout)
        drain_th.daemon = True
        drain_th.start()

        killed, cancelled = _wait_parallel_process(manager, deadline, cancel)
        pipes_joined = _finish_parallel_pipes(manager, drain_th, feed_th, chunks, io_files)
        if not pipes_joined and not cancelled:
            # Worker/feeder did not finish within its bounded join after
            # cleanup: treat as a timeout (docs/REFACTOR_SPEC.md sec 3/8.4).
            killed = True
            try:
                manager.terminate()
            except Exception:
                pass
        (rtcode, stdout, stderr, runtime, memory,
         capped) = _collect_parallel_outputs(manager, io_files, chunks,
                                             started)
        result.update(rtcode=rtcode, stdout=stdout, stderr=stderr,
                      runtime=runtime, memory=memory)
        # The cap is enforced inside the manager (the panel's clamp is not
        # reachable from this thread). Say so, because "the answer stopped
        # half-way" otherwise reads as a wrong answer the program never gave.
        if capped:
            result['capped'] = True

        crash_confirmed = _record_timed_out_crash(
            result, manager, input_text, time_limit_ms, stderr, stdout,
            killed, cancelled)
        # Single judge kernel (docs/REFACTOR_SPEC.md sec 2): serial, parallel,
        # stress and benchmark share cph_judge.judge().
        result['verdict'] = _judge_parallel_case(
            result, rtcode, runtime, time_limit_ms, memory_limit_mb,
            stderr, stdout, expected_answers, memory, cancelled, killed,
            crash_confirmed, float_tolerance, regard_pe_as_ac)

        if judge is not None and not cancelled \
                and result['verdict']['name'] in ('AC', 'WA', 'PE'):
            _apply_parallel_checker(result, judge, input_text, stdout,
                                    expected_primary)

        if result['verdict']['name'] == 'RE':
            _locate_parallel_re_crash(result, manager, input_text,
                                      time_limit_ms, stdout, stderr)
    except Exception as e:
        result['error'] = '%s: %s' % (type(e).__name__, e)
        result['verdict'] = get_verdict('unknown_error')
    finally:
        if manager is not None:
            try:
                manager.close_stderr()
            except Exception:
                pass
    return result


def run_batch(make_manager, cases, workers=4, time_limit_ms=None,
              memory_limit_mb=None, float_tolerance=0, regard_pe_as_ac=False,
              on_done=None, on_progress=None, judge=None,
              case_runner=None, cancel=None, on_manager=None,
              ignore_stderr=True):
    """Judge every case in `cases` concurrently.

    `cases` is a list of (input_text, expected_output) pairs.
    `judge(input, output, expected, default_verdict)` may return
    `(verdict, message)` to override the computed verdict (used by a
    configured SPJ checker).
    `case_runner(index, input_text, expected)` replaces the default "run the
    program once" step entirely - that is how interactive problems reuse this
    pool (they need a dialogue instead of a single run).
    `on_done(results)` and `on_progress(done, total)` are called on the MAIN
    thread (via sublime.set_timeout), so they may touch views.
    `cancel` (a threading.Event) stops workers between cases; `on_manager`
    receives each ProcessManager so the owner can terminate a live batch.
    Returns the number of worker threads started.
    """
    total = len(cases)
    if total == 0:
        if on_done:
            sublime.set_timeout(lambda: on_done([]), 0)
        return 0

    workers = max(1, min(int(workers or 1), total))
    results = [None] * total
    state = {'next': 0, 'done': 0}
    lock = threading.Lock()

    def report():
        with lock:
            state['done'] += 1
            done = state['done']
        if on_progress:
            sublime.set_timeout(lambda done=done: on_progress(done, total), 0)

    def worker():
        while True:
            if cancel is not None and cancel.is_set():
                return
            with lock:
                if state['next'] >= total:
                    return
                index = state['next']
                state['next'] += 1
            input_text, expected = cases[index]
            try:
                if case_runner is not None:
                    results[index] = case_runner(index, input_text, expected)
                else:
                    results[index] = _run_one(
                        make_manager, input_text, expected, time_limit_ms,
                        memory_limit_mb, float_tolerance, regard_pe_as_ac, judge,
                        cancel=cancel, on_manager=on_manager,
                        ignore_stderr=ignore_stderr)
            except Exception as e:
                # A runner that raises must not take the worker down with it: the
                # hole it left in `results` reached on_done as None, so the panel
                # reported one result less than it had tests and the progress bar
                # never reached the total.
                results[index] = {
                    'rtcode': None, 'stdout': '', 'stderr': '', 'runtime': 0,
                    'memory': None, 'crash': None, 'capped': False,
                    'error': '%s: %s' % (type(e).__name__, e),
                    'verdict': get_verdict('unknown_error'),
                }
            report()

    def supervise():
        threads = []
        for _ in range(workers):
            thread = threading.Thread(target=worker)
            thread.daemon = True
            thread.start()
            threads.append(thread)
        for thread in threads:
            thread.join()
        if on_done:
            sublime.set_timeout(lambda: on_done(results), 0)

    controller = threading.Thread(target=supervise)
    controller.daemon = True
    controller.start()
    return workers
