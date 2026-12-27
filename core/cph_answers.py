"""Answers of a test point: parsing, ordering and edit helpers.

Moved verbatim out of test_manager.py (docs/REFACTOR_SPEC.md sec 5.1)."""

import sublime, sublime_plugin
import os
import re
from sublime import Region, Phantom, PhantomSet
from os import path
from time import monotonic, sleep, time
import threading

from ..Modules.ProcessManager import ProcessManager
from .cph_settings import package_name, get_settings, get_tests_paths, load_all_tests, save_tests, save_tests_async, is_run_supported_ext, get_problem_limits, notify_io_error, get_problem_io, record_runtime, last_io_error
from .cph_target import visible as context_menu_visible
from .cph_jump import (diagnostics as parse_diagnostics,
							esc, links_html, one_link, set_targets,
							jump_to_location,
							handle_event as handle_jump_event)
from .cph_build_mode import label as build_mode_label
from .cph_views import (tag_run_view, tag_detail_view,
							 detail_view_matches,
							 views_owned_by, close_views)
from .cph_std_ladder import reset as std_ladder_reset
from .cph_calibrate import label as calibrate_label
from .cph_parallel import run_batch as run_parallel_batch
from .cph_checker import (config as checker_config,
							   executable as checker_executable,
							   judge as checker_judge)
from .cph_stats import record_run as stats_record_run
from .cph_stats import take_save_error as stats_take_save_error
from .cph_subtasks import (parse as subtask_parse,
								evaluate as subtask_evaluate,
								html as subtask_html)
from .cph_interactive import (config as interactor_config,
								   executable as interactor_executable,
								   run_case as interactive_run_case)
from .cph_resources import read_resource
from .cph_text import truncate_utf8, utf8_len
from ..Highlight.test_interface import (get_test_styles, is_classic,
                                     panel_theme)
from .cph_verdict import (get_verdict, get_verdict_for_answers,
							   get_verdict_by_name, build_line_diff,
							   apply_output_limit,
							   outputs_equal, find_crash_location,
							   looks_like_crash)
from .cph_judge import judge as judge_run
from .cph_gdb_trace import names_source as _names_source_impl
from .cph_i18n import t, t_message


def _as_answer_list(value):
	"""The accepted answers of one test, whatever shape the file used.

	A hand-edited tests file may hold a bare string instead of a list
	("correct_answers": "42"). Iterating it yielded one answer per
	CHARACTER, so the program's real "42" matched nothing and every such
	sample was reported WA.
	"""
	if value is None:
		return ()
	if isinstance(value, str):
		return (value,)
	if isinstance(value, (list, tuple, set, frozenset)):
		return value
	return (value,)


def _clean_newlines(s):
	"""Normalize CRLF / lone CR in stored test data.

	Test files written on Windows (or pasted from a Windows editor) carried
	\r inside their strings, which renders as '<0x0d>' in the panel.
	"""
	if not isinstance(s, str):
		return s
	return s.replace('\r\n', '\n').replace('\r', '\n')


def _ordered_answers(test):
	"""Every accepted answer of a test point, in a stable display order.

	`correct_answers` is a set, and set iteration order for strings changes
	with the interpreter's hash seed. Selecting the primary answer with
	next(iter(...)) therefore made the detail page, the answer editor and the
	fallback judge pick a different answer after a Sublime restart. Sorting
	keeps the choice deterministic; the judge itself accepts any of them (see
	core/cph_verdict.get_verdict_for_answers).
	"""
	try:
		answers = list(getattr(test, 'correct_answers', None) or ())
	except Exception:
		answers = []
	out = []
	for answer in answers:
		if answer is None:
			continue
		if not isinstance(answer, str):
			answer = str(answer)
		out.append(answer)
	return sorted(out)


def _primary_answer(test):
	"""The answer shown/copied by the detail page and the editor."""
	answers = _ordered_answers(test)
	if answers:
		return answers[0]
	try:
		return getattr(test, 'expected_output', '') or ''
	except Exception:
		return ''


def _matching_answer(test, stdout, float_tolerance=0):
	"""The stored answer this output matches, or None."""
	for answer in _ordered_answers(test):
		if outputs_equal(stdout, answer, float_tolerance):
			return answer
	return None


def _answers_after_edit(existing, original, edited):
	"""The correct-answer set after saving the answer editor.

	`existing` is the whole set, `original` is the answer the editor was
	opened with, and `edited` is what the user saved. Saving an unchanged
	buffer must not delete the other accepted answers: the older code always
	replaced the set with the one visible value, so merely opening and
	saving the answer tab silently dropped every alternative. A real edit
	still replaces the set, which is what setting the correct answer means.
	"""
	kept = []
	for answer in (existing or ()):
		if answer is None:
			continue
		kept.append(str(answer))
	value = (edited or '').strip()
	if kept and original is not None and value == (original or '').strip():
		return set(a.lstrip().rstrip() for a in kept if a.strip())
	if value:
		return set([value])
	return set()
