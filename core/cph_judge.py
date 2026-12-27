"""Algorithm Competition Assistant - single judging kernel (docs/REFACTOR_SPEC.md sec 2).

Before this module the five judging paths each implemented their own verdict
rules and drifted apart:

* serial   - test_manager.Tester (on_stop)
* parallel - core/cph_parallel._run_one
* interact - core/cph_interactive.run_case
* stress   - cph_stress round loop
* bench    - cph_parallel batch with workers=1

All five now go through this module. None of them calls
get_verdict_by_code / get_verdict_for_answers / apply_output_limit directly
any more; changing a rule here changes every path at once.

Two entry points:

* judge(...)             - a process run judged against expected output(s).
* judge_interactive(...) - the interactor's exit code is the output verdict,
  with the same objective rules (stop / timeout / crash / memory) applied
  first, in the same order as get_verdict_by_code.

OLE in production only comes from output truncation (max_output_bytes):
the kernel applies apply_output_limit() to every path. The optional
`ole_size` parameter is still accepted for direct callers (and tests), but
no production path passes it; see docs/REFACTOR_SPEC.md sec 2.
"""

from .cph_verdict import (get_verdict, get_verdict_for_answers,
                          apply_output_limit, looks_like_crash,
                          is_crash_exit_code)
from .cph_checker import EXIT_CODES


def stopped():
    """The verdict for a run the user stopped / cancelled: not a judgement."""
    return get_verdict('skipped')


def timeout(stderr='', stdout='', crash_confirmed=False):
    """Verdict when the watchdog killed the run at its time limit.

    A crash signature (or a crash frame confirmed by the optional gdb replay)
    means the program died on its own and the kill was collateral: RE is the
    honest verdict. The exit code our own kill produced is never used here.
    """
    if crash_confirmed or looks_like_crash(stderr) or looks_like_crash(stdout):
        return get_verdict('runtime_error')
    return get_verdict('time_limit_exceed')


def judge(rtcode, runtime, time_limit_ms=None, memory_limit_mb=None,
          stderr='', stdout='', expected_outputs=None, memory_used_mb=None,
          output_capped=False, cancelled=False, timed_out=False,
          crash_confirmed=False, float_tolerance=0, regard_pe_as_ac=False,
          ole_size=None, ignore_error=True):
    """The one verdict rule for a process run.

    Used by serial, parallel, stress and benchmark. The order is the one
    get_verdict_by_code has always used: stop -> timeout -> exit code ->
    time over limit -> memory over limit -> crash text -> output compare.

    * `cancelled` - the panel was closed / Ctrl+X / user stop -> SK.
    * `timed_out` - our watchdog killed the program at its limit -> TLE
      (RE when a crash signature is present, see timeout()).
    * `output_capped` - output was truncated at max_output_bytes -> OLE.
    * `expected_outputs` - one answer or a list of accepted answers.
    """
    if cancelled:
        return stopped()
    if timed_out:
        return timeout(stderr, stdout, crash_confirmed=crash_confirmed)
    code = int(rtcode) if rtcode is not None else 0
    answers = expected_outputs
    if answers is None:
        answers = ['']
    verdict = get_verdict_for_answers(
        rtcode=code,
        runtime=runtime,
        time_limit_ms=time_limit_ms,
        memory_limit_mb=memory_limit_mb,
        stderr=stderr,
        stdout=stdout,
        expected_outputs=answers,
        ignore_error=ignore_error,
        ole_size=ole_size,
        regard_pe_as_ac=regard_pe_as_ac,
        memory_used_mb=memory_used_mb,
        float_tolerance=float_tolerance,
    )
    return apply_output_limit(verdict, output_capped)


def judge_interactive(interactor_code, solution_rtcode, cancelled=False,
                      timed_out=False, memory_used_mb=None,
                      memory_limit_mb=None, solution_stderr='',
                      solution_stdout='', output_capped=False):
    """Verdict for the interactive path (interactor exit code decides).

    The objective rules come first, in get_verdict_by_code's order:

    1. cancelled -> SK
    2. timed out -> TLE (RE on a crash signature)
    3. solution exit code != 0 -> RE (137 + measured memory overrun -> MLE)
    4. measured memory over the limit -> MLE
    5. crash text on the solution's stderr -> RE
    6. interactor exit code: testlib convention (0 AC, 1 WA, 2 PE, 3 FAIL,
       7 PC); a negative code or an NTSTATUS crash value -> RE.

    The solution's stdout is the legitimate dialogue of the protocol and is
    never treated as a crash signature (only stderr is).
    """
    if cancelled:
        return stopped()
    if timed_out:
        return timeout(solution_stderr, solution_stdout)
    if solution_rtcode is not None and solution_rtcode != 0:
        # Same clue rule as get_verdict_by_code: 137 means MLE only when the
        # measured memory is actually over the limit.
        if (solution_rtcode == 137 and memory_limit_mb and memory_used_mb
                and float(memory_used_mb) > float(memory_limit_mb)):
            return get_verdict('memory_limit_exceed')
        return get_verdict('runtime_error')
    if (memory_limit_mb and memory_used_mb is not None
            and float(memory_used_mb) > float(memory_limit_mb)):
        return get_verdict('memory_limit_exceed')
    if solution_stderr and looks_like_crash(solution_stderr):
        return get_verdict('runtime_error')
    if interactor_code is None:
        return get_verdict('unknown_error')
    try:
        code = int(interactor_code)
    except (TypeError, ValueError):
        return get_verdict('unknown_error')
    if code < 0:
        return get_verdict('runtime_error')
    name = EXIT_CODES.get(code)
    if name is None:
        name = 'runtime_error' if is_crash_exit_code(code) else 'unknown_error'
    return apply_output_limit(get_verdict(name), output_capped)


def outputs_match(actual, expected, float_tolerance=0, regard_pe_as_ac=True):
    """True when two outputs agree for the stress comparison.

    Stress is a difference hunt, not a verdict: whitespace-only differences
    never count as a counterexample (regard_pe_as_ac defaults to True, the
    same token comparison the judge uses otherwise).
    """
    v = judge(0, 0, stderr='', stdout=actual if actual is not None else '',
              expected_outputs=[expected if expected is not None else ''],
              float_tolerance=float_tolerance,
              regard_pe_as_ac=regard_pe_as_ac)
    return v['name'] == 'AC'
