"""Compile cache and source fingerprint helpers (per-file compile skip).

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
from .cph_locks import LockedDict



# --------------------------------------------------------------- compile cache
# Ctrl+Alt+B used to recompile synchronously (up to 30s) on every run even
# when nothing had changed, which made iterating on one sample painful.
_compile_cache = LockedDict()


# P1 perf: reading + scanning every source/header for local includes was
# repeated even when the file did not change. Keyed by the input tuple ->
# (input mtime/size snapshot, expanded includes). stat() is cheap every run;
# the file read + regex parse is what this saves.
_include_scan_cache = LockedDict()


def _iter_local_includes(path, seen=None, depth=3):
	"""Local headers reachable through `#include "..."` (best effort).

	Without this, editing a header did not invalidate the compile cache and
	the plugin happily ran a stale binary.
	"""
	if seen is None:
		seen = set()
	try:
		abs_path = os.path.abspath(path)
	except Exception:
		return seen
	if abs_path in seen or depth < 0:
		return seen
	seen.add(abs_path)
	directory = os.path.dirname(abs_path)
	try:
		with open(abs_path, 'r', encoding='utf-8', errors='ignore') as f:
			content = f.read()
	except Exception:
		return seen
	for m in re.finditer(r'^\s*#\s*include\s+"([^"]+)"', content, re.M):
		candidate = os.path.join(directory, m.group(1))
		if os.path.exists(candidate):
			_iter_local_includes(candidate, seen, depth - 1)
	return seen


def _source_fingerprint(process_manager):
	"""(file, mtime, size) for every input of the compile + the command."""
	parts = []
	try:
		inputs = process_manager.get_compile_inputs()
	except Exception:
		inputs = [process_manager.file]

	expanded = []
	cache_key = tuple(inputs)
	snapshot = []
	for f in inputs:
		try:
			st = os.stat(f)
			snapshot.append((st.st_mtime_ns, st.st_size))
		except Exception:
			snapshot.append((0, 0))
	snapshot = tuple(snapshot)
	cached_scan = _include_scan_cache.get(cache_key)
	if cached_scan is not None and cached_scan[0] == snapshot:
		expanded = list(cached_scan[1])
	else:
		for f in inputs:
			# not named 'path': that shadows `from os import path` for the whole
			# function and would break any path.join() added here later.
			for include in sorted(_iter_local_includes(f)):
				if include not in expanded:
					expanded.append(include)
		if len(_include_scan_cache) > 32:
			_include_scan_cache.clear()
		_include_scan_cache[cache_key] = (snapshot, list(expanded))

	for f in expanded:
		try:
			st = os.stat(f)
			parts.append((f, int(st.st_mtime), st.st_size))
		except Exception:
			parts.append((f, 0, 0))
	try:
		cmd = process_manager.get_compile_cmd()
	except Exception:
		cmd = None
	return (tuple(parts), cmd)


def should_skip_compile(process_manager, force=False, fingerprint=None):
	if force or not get_settings().get('compile_cache_enabled', True):
		return False
	entry = _compile_cache.get(process_manager.file)
	if not entry:
		return False
	if fingerprint is None:
		fingerprint = _source_fingerprint(process_manager)
	if entry.get('fingerprint') != fingerprint:
		return False
	# The fingerprint says "the sources did not change", not "the binary is
	# still there". Deleting the .exe (git clean, antivirus, a manual clean)
	# used to keep every later Run on the cache-hit path, and the Popen then
	# failed with no verdict at all until Force Recompile. Verify the
	# artifact the compile command named is still on disk.
	try:
		cmd = process_manager.get_compile_cmd()
	except Exception:
		cmd = None
	if cmd is None:
		# Interpreted language: there is no artifact to lose.
		return True
	if cmd == -1:
		return False
	try:
		wanted, actual = process_manager.artifact_paths(cmd)
	except Exception:
		wanted, actual = None, None
	if wanted is None:
		# No -o in the command. javac is the common case: its artifact is
		# `<stem>.class` next to the source, and a deleted class file must
		# recompile just like a deleted .exe. Other no--o commands have
		# nothing to check.
		try:
			source = getattr(process_manager, 'file', '') or ''
			class_file = os.path.splitext(source)[0] + '.class'
			first = (cmd or '').strip().split()[0].strip('"\'')
			if 'javac' in os.path.basename(first).lower():
				return os.path.exists(class_file)
		except Exception:
			pass
		return True
	try:
		return bool(actual) and os.path.exists(actual)
	except Exception:
		return False


def remember_compile(process_manager, fingerprint=None):
	if not get_settings().get('compile_cache_enabled', True):
		return
	if fingerprint is None:
		fingerprint = _source_fingerprint(process_manager)
	_compile_cache[process_manager.file] = {
		'fingerprint': fingerprint,
	}
