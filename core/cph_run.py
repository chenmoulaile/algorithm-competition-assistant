"""CphRunMixin: run lifecycle - compile helper, parallel batch, benchmark, on_stop,
chain and session recovery, make_opd.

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
							 views_owned_by, close_views, RUN_SOURCE)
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

from .cph_answers import _ordered_answers, _primary_answer
from .cph_compile import _source_fingerprint, remember_compile, should_skip_compile
from .cph_panel import _WA_RELEASE_HINTED, _names_source, _replay_crash, chain_continues, post_to_ui, run_view_status_label, tle_advisory
from .cph_model import Test, Tester
from .cph_text import clamp_output

def _mo_rerun_after_busy(self, v, run_file, build_sys, clr_tests,
						sync_out, code_view_id, load_session,
						time_limit_ms, memory_limit_mb, run_all,
						run_failed, force_compile, parallel):

	# Re-run: kill the still-running process, then wait for it to
	# really die *off the UI thread* (see wait_then_rerun below).
	tester = self.tester
	pm = None
	if tester is not None:
		try:
			tester.terminate_async()
		except Exception:
			pass
		pm = tester.process_manager
		# Make absolutely sure the next run_file() cannot trip over
		# the stale running marker of the killed process
		try:
			if hasattr(pm, 'is_run'):
				pm.is_run = False
		except Exception:
			pass
		tester.proc_run = False
		tester.batch_active = False

	kwargs = {
		'run_file': run_file,
		'build_sys': build_sys,
		'clr_tests': clr_tests,
		'sync_out': sync_out,
		'code_view_id': code_view_id,
		'load_session': load_session,
		'time_limit_ms': time_limit_ms,
		'memory_limit_mb': memory_limit_mb,
		'run_all': run_all,
		'run_failed': run_failed,
		'force_compile': force_compile,
		'parallel': parallel,
		'action': 'make_opd'
	}

	def wait_then_rerun(self=self, v=v, pm=pm, kwargs=kwargs):
		# Poll off the UI thread. The old code slept up to 2s inside
		# a main-thread callback, freezing the editor on every
		# re-run while a process was still alive.
		waited = 0.0
		while waited < 2.0:
			try:
				if pm is None or pm.is_stopped() is not None:
					break
			except Exception:
				break
			sleep(0.05)
			waited += 0.05

		def go():
			self.change_process_status('STOPPED')
			v.run_command('cph_test_manager', kwargs)

		sublime.set_timeout(go, 0)

	sublime.set_timeout_async(wait_then_rerun, 10)
	return


def _mo_prepare_run_panel(self, v, run_file, build_sys, clr_tests,
						  sync_out, code_view_id, load_session,
						  time_limit_ms, memory_limit_mb):

	# Clear any stale COMPILING status from a previous crashed compile
	if v.get_status('process_status') == 'COMPILING':
		self.compiling_since = None

	if v.settings().get('edit_mode'):
		self.apply_edit_changes()

	# Re-run on a restored/reloaded run view: the in-memory session dies
	# with the old command instance while the OLD RESULTS are still on
	# screen. Recover it from the view name BEFORE clear_all() wipes
	# them, so this press rebuilds and re-runs instead of leaving the
	# panel empty behind a "cant restore session" note (issue 3).
	if load_session and self.session is None:
		recovered = self._recover_session_from_run_view(v)
		if recovered is not None:
			self.session = recovered
			self.dbg_file = recovered['run_file']
			self.code_view_id = recovered['code_view_id']

	v.set_scratch(True)
	v.run_command('set_setting', {'setting': 'fold_buttons', 'value': False})
	v.run_command('set_setting', {'setting': 'line_numbers', 'value': False})
	self.clear_all()
	self.close_edit_views()
	if load_session:
		if self.session is None:
			# Nothing to restore. Continuing here used to crash:
			# run_file stayed None -> path.splitext(None) TypeError,
			# code_view_id/dbg_file were never assigned.
			v.run_command('cph_test_manager', {'action': 'insert_opd_out', 'text': t('cant_restore_session')})
			self.change_process_status('STOPPED')
			v.set_status('opd_info', '')
			return
		else:
			run_file = self.session['run_file']
			build_sys = self.session['build_sys']
			# A clean run requested from the -run panel must not be
			# silently undone by the restored session: clr_tests wins
			# whenever the request asks for it.
			clr_tests = clr_tests or self.session.get('clr_tests', False)
			sync_out = self.session['sync_out']
			code_view_id = self.session['code_view_id']
			time_limit_ms = self.session.get('time_limit_ms')
			memory_limit_mb = self.session.get('memory_limit_mb')
	else:
		print('[Algorithm Competition Assistant] session saved')
		self.session = {
			'run_file': run_file,
			'build_sys': build_sys,
			'clr_tests': clr_tests,
			'sync_out': sync_out,
			'code_view_id': code_view_id,
			'time_limit_ms': time_limit_ms,
			'memory_limit_mb': memory_limit_mb,
		}
		self.dbg_file = run_file
		self.build_sys = build_sys
		self.code_view_id = code_view_id

	# Tag AFTER the session branch settled `run_file`: a run started from
	# inside the panel passes None, and tagging before the restore cleared
	# the good full-path tag (demoting the panel to the colliding name).
	# 'cph_run_view' marks this scratch view as the run panel. The old
	# status key still exists but now carries something useful
	# (language and limits) instead of the FOC-era 'opdebugger-file'.
	tag_run_view(v, run_file)
	try:
		v.set_status('opd_info', run_view_status_label(
			run_file, time_limit_ms, memory_limit_mb))
	except Exception as e:
		print('[Algorithm Competition Assistant] status label failed: %s' % e)
	return (run_file, build_sys, clr_tests, sync_out, code_view_id,
			time_limit_ms, memory_limit_mb)


def _mo_apply_loaded_tests(self, loaded_data, my_epoch, run_file,
						   load_session, loaded_holder, start_runner):

	if self.view.window() is None:
		return
	if getattr(self, 'tester_epoch', 0) != my_epoch:
		return  # the panel was rebuilt while the load was in flight
	cards = [Test(x) for x in (loaded_data or [])
			 if isinstance(x, dict)]
	# A tests file that cannot be parsed yields []: the panel then shows
	# an empty problem, and the only symptom is "my samples disappeared"
	# - which reads exactly like the plugin forgetting to load them.
	notify_io_error(run_file, kind='read')
	if not load_session:
		# Pressing Run starts a clean evaluation. The verdicts that came
		# out of the tests file describe the *previous* run: leaving them
		# in place made the summary report 'N/N passed' for a run that had
		# just failed, and kept green badges on the tests this run never
		# reached. 'Run failed tests' still has to know what was AC, so
		# remember that before wiping.
		# NOTE: the loop variable must not be called 't' - that shadows the
		# i18n helper t() imported at module level.
		previously_accepted = set(
			index for index, card in enumerate(cards)
			if isinstance(getattr(card, 'verdict', None), dict)
			and card.verdict.get('name') == 'AC')
		for card in cards:
			card.reset_run_state()
		loaded_holder['previously_accepted'] = previously_accepted
	loaded_holder['tests'] = cards
	start_runner()


def _mo_dispatch_tests_load(run_file, clr_tests, load_worker,
							tests_loaded):

	clear_failures = []
	if not clr_tests:
		# Try to load tests from all possible locations (traditional + cph-ng style folder)
		sublime.set_timeout_async(load_worker, 0)
	else:
		# Clear EVERY tests file this source file uses. Only clearing
		# the traditional path left tests/foo.cpp__tests behind, which
		# load_all_tests() merges back in - so "clean" tests survived.
		for tests_path in get_tests_paths(run_file):
			if not tests_path or not os.path.exists(tests_path):
				continue
			try:
				with open(tests_path, 'w', encoding='utf-8') as f:
					f.write('[]')
			except Exception as e:
				# A file that cannot be emptied is not cosmetic: the next
				# load_all_tests() merges it straight back, so the user
				# presses "clear tests" and the tests return.
				print('[Algorithm Competition Assistant] failed to clear %s: %s' % (tests_path, e))
				clear_failures.append('%s: %s' % (tests_path, e))
		if clear_failures:
			sublime.status_message(t('tests_clear_failed', error='; '.join(clear_failures)[:300]))
		tests_loaded([])


def _mo_make_process_manager(run_file, build_sys, time_limit_ms,
							 memory_limit_mb):

	process_manager = ProcessManager(
		run_file,
		build_sys,
		run_settings=get_settings().get('run_settings')
	)

	# Optional: capture stderr (cerr etc.) separately so it is ignored
	# when comparing the program output against the correct answer
	if get_settings().get('ignore_stderr', True):
		process_manager.set_separate_stderr(True)

	if time_limit_ms is not None:
		process_manager.set_time_limit(time_limit_ms)
	if memory_limit_mb is not None:
		process_manager.set_memory_limit(memory_limit_mb)
	return process_manager


def _mo_launch_tester(self, v, process_manager, tests, loaded_holder,
					  sync_out, run_failed, run_all, parallel):

	v.settings().set('edit_mode', False)
	self.tester_epoch = getattr(self, 'tester_epoch', 0) + 1
	self.tester = Tester(process_manager, \
		self.on_insert, self.on_out, self.on_stop, self.change_process_status, \
		tests=tests, sync_out=sync_out, epoch=self.tester_epoch,
		run_failed=run_failed)
	self.tester.run_all = run_all
	# Which tests were AC *before* this run started (see above).
	self.tester.previously_accepted = loaded_holder.get(
		'previously_accepted') or set()
	interactive = self.interactor_for() is not None
	if parallel or interactive:
		# Judge every test at once with a small worker pool
		# (see core/cph_parallel); an interactive problem has to
		# go through it too, because the dialogue replaces the
		# single run (see core/cph_interactive).
		self.run_parallel_batch(interactive=interactive)
	elif run_failed or run_all:
		# These modes pick their own starting test and may skip
		# already-accepted ones, so drive the chain explicitly.
		self.advance_chain()
	else:
		v.run_command('cph_test_manager', {'action': 'new_test'})


def _mo_show_compile_success(self, cmp_data):

	# The success path never touched the compile bar, so the
	# "Compiling..." chip set before this ran stayed on screen for
	# the whole session - including a cache hit, where it was the
	# only thing that ever mentioned the compile at all. Replace it
	# with the outcome: warnings (an overflowing constant, an unused
	# result, ...) are the compiler telling you about code the run
	# is about to exercise, and they used to be dropped on the floor
	# because only the failure branch wrote them to the panel.
	note = cmp_data[1] if cmp_data else ''
	if not (note or '').strip():
		self.set_compile_bar('')
	elif 'warning' in (note or '').lower():
		# Clickable file:line entries come with the text; a yellow
		# chip keeps a warning from reading like a failure.
		self.set_compile_bar(note, type='warning',
							 chip_text=t('compile_warning'))
	else:
		self.set_compile_bar(note)


def _mo_show_compile_failure(self, v, cmp_data):
	v.run_command('cph_test_manager', {'action': 'insert_opd_out', 'text': '\n' + cmp_data[1]})
	self.set_compile_bar(cmp_data[1], type='error',
						 chip_text=t('compilation_error'))


def _mo_compile_for_run(self, process_manager, force_compile):

	fingerprint = None
	if force_compile:
		# 'force recompile' also forgets the -std this file had climbed
		# to: the key means start over, and it is the way back down when
		# the code no longer uses anything newer than the floor.
		std_ladder_reset(process_manager.file)
	if get_settings().get('compile_cache_enabled', True):
		try:
			fingerprint = _source_fingerprint(process_manager)
		except Exception:
			fingerprint = None
	cached = False
	try:
		if should_skip_compile(process_manager, force_compile, fingerprint):
			cached = True
			cmp_data = (0, t('compile_cached'))
			print('[Algorithm Competition Assistant] compile skipped (source unchanged)')
		else:
			cmp_data = process_manager.compile()
			print('[Algorithm Competition Assistant] compile rc: %s' % (cmp_data[0] if cmp_data else None))
			if getattr(process_manager, 'std_escalated', False):
				# the command changed while we were compiling, so the binary
				# on disk is not the one the pre-compile fingerprint describes;
				# caching that would skip the next Run of a file that has never
				# been built at its own standard
				try:
					fingerprint = _source_fingerprint(process_manager)
				except Exception:
					fingerprint = None
	except Exception as e:
		print('[Algorithm Competition Assistant] compile exception: %s' % e)
		cmp_data = (1, '[Algorithm Competition Assistant] compile failed: %s' % e)
	if cmp_data is None or (cmp_data and cmp_data[0] == 0):
		# Build the optional checker / interactor here, on this worker,
		# not inside the per-test UI callback.
		self._prebuild_auxiliary()
	return cmp_data, cached, fingerprint



def _mo_run_view_gone(v):
	# A view that is no longer attached to a window (the tab was closed
	# while a callback was queued) cannot host the run panel: bailing out
	# here avoids an AttributeError half way through the setup, which
	# left an empty -run tab behind.
	if v.window() is None:
		# The panel was closed between the click and this callback. It used
		# to be a console line only, so the button simply did nothing and
		# the user clicked it again, and again.
		sublime.status_message('[Algorithm Competition Assistant] ' + t('run_view_gone'))
		print('[Algorithm Competition Assistant] the run view has no window any more, ignoring')
		return True
	return False


class CphRunMixin(object):
	def manager_factory(self, time_limit_ms=None, memory_limit_mb=None):
		"""A fresh ProcessManager factory for one test.

		Parallel runs and the benchmark need a manager per test: sharing the
		serial one would mix up pipes, stderr and the running flag.
		"""
		settings = get_settings()
		run_settings = settings.get('run_settings')
		separate_stderr = bool(settings.get('ignore_stderr', True))
		# The cap has to be handed to the manager itself: the parallel path reads
		# the pipe in core, which cannot reach the panel's clamp_output().
		try:
			output_limit = int(settings.get('max_output_bytes', 0) or 0)
		except (TypeError, ValueError):
			output_limit = 0
		file = self.dbg_file
		build_sys = getattr(self, 'build_sys', None)

		def make_manager():
			manager = ProcessManager(file, build_sys, run_settings=run_settings)
			# Parallel runs and the benchmark build their own managers, and a
			# file-IO problem has to be a file-IO problem on every path: the
			# serial panel, Ctrl+Alt+Shift+P and Ctrl+Alt+Shift+K must not
			# disagree about where the answer comes from for the same binary.
			manager.set_io_spec(get_problem_io(file))
			if separate_stderr:
				manager.set_separate_stderr(True)
			if output_limit > 0:
				manager.set_output_limit(output_limit)
			if time_limit_ms is not None:
				manager.set_time_limit(time_limit_ms)
			if memory_limit_mb is not None:
				manager.set_memory_limit(memory_limit_mb)
			return manager

		return make_manager
	def checker_for(self):
		"""Checker config for the file being tested, or None."""
		target = None
		if self.tester is not None:
			target = getattr(self.tester.process_manager, 'file', None)
		return checker_config(get_settings().get('run_settings'),
							  target or self.dbg_file)
	def _prebuild_auxiliary(self):
		"""Compile the configured checker/interactor on the compile worker.

		`checker_executable()` / `interactor_executable()` used to run on the
		main thread - the first run with an SPJ compiled g++ inside a
		post_to_ui callback and froze the editor, and a checker that hung
		froze it forever (the subprocess call had no timeout). Doing it here,
		next to the main compile, keeps the UI free; the module caches make
		the later per-test lookups cheap. Failures are only printed: the run
		itself must still start, and apply_checker reports the real error.
		"""
		settings = get_settings()
		run_settings = settings.get('run_settings')
		target = self.dbg_file
		try:
			cfg = checker_config(run_settings, target, settings)
			if cfg:
				exe, error = checker_executable(cfg)
				if error:
					print('[Algorithm Competition Assistant] checker prebuild: %s'
						  % error)
		except Exception as e:
			print('[Algorithm Competition Assistant] checker prebuild failed: %s'
				  % e)
		try:
			cfg = interactor_config(run_settings, target)
			if cfg:
				exe, error = interactor_executable(cfg)
				if error:
					print('[Algorithm Competition Assistant] interactor prebuild: %s'
						  % error)
		except Exception as e:
			print('[Algorithm Competition Assistant] interactor prebuild failed: %s'
				  % e)
	def apply_checker(self, test_id, stdout, expected):
		"""(verdict, message) from a configured checker, or (None, '').

		The verdict is a verdict dict ready for set_verdict(); the message is
		whatever the checker printed (testlib's quitf text).
		"""
		cfg = self.checker_for()
		if not cfg:
			return None, ''
		exe, error = checker_executable(cfg)
		if error:
			return None, error
		test = self.tester.tests[test_id]
		result = checker_judge(cfg, exe, test.test_string, stdout, expected)
		message = result.get('message') or ''
		if message:
			# The prefix is ours (and honours message_language); the rest is
			# whatever the checker itself printed and stays verbatim.
			message = '%s %s' % (t_message('checker_judged',
			                               verdict=result['verdict']), message)
		return get_verdict(result['verdict']), message
	def benchmark(self):
		"""Run one test N times and report min/avg/max.

		Constant-factor work (卡常) needs a stable number: a single run is
		dominated by process start-up and scheduler noise. Runs sequentially
		so the measurements do not compete with each other.
		"""
		tester = self.tester
		if tester is None or not tester.tests:
			sublime.status_message('[Algorithm Competition Assistant] ' + t('benchmark_no_test'))
			return
		if getattr(tester, 'proc_run', False) or getattr(
				tester, 'batch_active', False):
			sublime.status_message(t('process_already_running'))
			return
		index = self.test_index_at_cursor()
		if index is None or index >= len(tester.tests):
			index = 0
		settings = get_settings()
		try:
			runs = int(settings.get('benchmark_runs', 5) or 5)
		except (TypeError, ValueError):
			runs = 5
		runs = max(2, min(runs, 50))

		test = tester.tests[index]
		# Benchmark must judge every stored answer (AC on any of them), like the
		# normal run does - one primary answer made a problem with several
		# accepted outputs report WA on all runs.
		expected = _ordered_answers(test) or [_primary_answer(test)]

		time_limit_ms = None
		memory_limit_mb = None
		try:
			time_limit_ms = tester.process_manager.get_time_limit_ms()
			memory_limit_mb = tester.process_manager.get_memory_limit_mb()
		except Exception:
			pass

		sublime.status_message('[Algorithm Competition Assistant] ' + t('benchmark_running', n=runs))
		self.set_compile_bar(t('benchmark_running', n=runs))

		# Compile first, or the benchmark times whatever binary happens to be on
		# disk. This command exists to answer "did my optimisation actually help",
		# and an un-recompiled artifact answers it with a number that belongs to
		# the previous version of the code - after Ctrl+Alt+G (Debug/Release) or
		# Ctrl+Alt+Shift+R that is exactly the case the user is looking at.
		# Same cache rules and the same fingerprint as a normal Run, on a worker
		# thread, because a compile can take up to 30 s.
		def compile_then_run(self=self, manager=tester.process_manager, runs=runs,
		                     index=index, expected=expected, test=test,
		                     time_limit_ms=time_limit_ms, memory_limit_mb=memory_limit_mb):
			cmp_data = None
			try:
				fingerprint = None
				if get_settings().get('compile_cache_enabled', True):
					try:
						fingerprint = _source_fingerprint(manager)
					except Exception:
						fingerprint = None
				if should_skip_compile(manager, False, fingerprint):
					print('[Algorithm Competition Assistant] benchmark: compile skipped (source unchanged)')
				else:
					cmp_data = manager.compile()
					if cmp_data and cmp_data[0] == 0:
						remember_compile(manager, fingerprint)
			except Exception as e:
				cmp_data = (1, '[Algorithm Competition Assistant] compile failed: %s' % e)
			if cmp_data is not None and cmp_data[0] != 0:
				# A failed compile means the binary being timed is the previous
				# build (or nothing). Say so, and do not report times.
				outcome = (cmp_data[1] or '')[:400]
				sublime.set_timeout(lambda: self._benchmark_compile_failed(outcome), 0)
				return
			sublime.set_timeout(lambda: self._benchmark_batch(runs, index, expected, test,
			                                                  time_limit_ms, memory_limit_mb), 0)

		sublime.set_timeout_async(compile_then_run, 0)
	def _benchmark_compile_failed(self, outcome):
		sublime.status_message('[Algorithm Competition Assistant] ' + t('benchmark_ce'))
		self.set_compile_bar(outcome, type='error', chip_text=t('compilation_error'))
		print('[Algorithm Competition Assistant] benchmark aborted: compile failed')
	def _benchmark_batch(self, runs, index, expected, test, time_limit_ms, memory_limit_mb):
		tester = self.tester
		if tester is None:
			return
		# Tracked like any batch: without begin_batch, Ctrl+X, Run and closing
		# the panel had nothing to cancel and could not see the benchmark at
		# all (its processes outlived them).
		cancel = threading.Event()
		epoch = getattr(self, 'tester_epoch', 0)
		tester.begin_batch(cancel)

		def done(results):
			tester.finish_batch()
			if cancel.is_set() or tester is not self.tester or \
					epoch != getattr(self, 'tester_epoch', None):
				return
			self.report_benchmark(index, runs, results)
		try:
			run_parallel_batch(
				self.manager_factory(time_limit_ms, memory_limit_mb),
				[(test.test_string, expected)] * runs,
				workers=1, time_limit_ms=time_limit_ms,
				memory_limit_mb=memory_limit_mb,
				float_tolerance=get_settings().get('float_tolerance', 0) or 0,
				regard_pe_as_ac=bool(get_settings().get('regard_pe_as_ac', False)),
				on_done=done, cancel=cancel, on_manager=tester.add_batch_manager)
		except Exception as e:
			# A pool that never started would leave the panel in the batch
			# state forever.
			tester.finish_batch()
			self._benchmark_compile_failed('%s: %s' % (type(e).__name__, e))
	def report_benchmark(self, index, runs, results):
		times = [r.get('runtime') or 0 for r in (results or []) if r]
		# not named 't': that would shadow the i18n helper for this whole
		# function (see the AST guard in tests/run_tests.py).
		times = [value for value in times if value > 0]
		if not times:
			self.set_compile_bar('')
			sublime.status_message('[Algorithm Competition Assistant] ' + t('benchmark_no_test'))
			return
		try:
			if self.view.window() is None:
				# The panel was closed while the runs were going: no card to
				# write the numbers into.
				return
		except Exception:
			pass
		best = min(times)
		worst = max(times)
		average = int(sum(times) / float(len(times)))
		text = t('benchmark_done', n=len(times), best=best, avg=average, worst=worst)
		self.set_compile_bar(text)
		sublime.status_message('[Algorithm Competition Assistant] ' + text)
		try:
			# The bar/status line follow the interface language; the copy kept
			# on the test (shown in the detail's [Message] card) follows
			# message_language.
			self.tester.tests[index].message = t_message(
				'benchmark_done', n=len(times), best=best, avg=average, worst=worst)
		except Exception:
			pass
	def interactor_for(self):
		"""Interactor config for the file being tested, or None."""
		target = None
		if self.tester is not None:
			target = getattr(self.tester.process_manager, 'file', None)
		return interactor_config(get_settings().get('run_settings'),
								 target or self.dbg_file)
	def run_parallel_batch(self, interactive=False):
		"""Judge every test at once with a small worker pool.

		Serial execution costs roughly TL x tests when several tests time out;
		with 4 workers that becomes about TL x tests / 4. Each test gets its
		OWN ProcessManager (own process, pipes and stderr file), so the
		workers share nothing.

		`interactive` swaps the per-case runner for the interactor dialogue
		(see core/cph_interactive) and forces a single worker: an interactor
		is usually not reentrant and the dialogue is slow.
		"""
		tester = self.tester
		if tester is None or not tester.tests:
			return
		if getattr(tester, 'batch_active', False):
			sublime.status_message(t('process_already_running'))
			return
		settings = get_settings()
		try:
			workers = int(settings.get('parallel_workers', 4) or 4)
		except (TypeError, ValueError):
			workers = 4

		time_limit_ms = None
		memory_limit_mb = None
		try:
			time_limit_ms = tester.process_manager.get_time_limit_ms()
			memory_limit_mb = tester.process_manager.get_memory_limit_mb()
		except Exception:
			pass

		make_manager = self.manager_factory(time_limit_ms, memory_limit_mb)

		cases = []
		for test in tester.tests:
			answers = _ordered_answers(test)
			primary = answers[0] if answers else (test.expected_output or '')
			# The interactive runner writes the expected answer to a file, so
			# it needs one text; the normal parallel judge compares against
			# every accepted answer (core/cph_parallel handles a list).
			expected = primary if interactive else (answers or [primary])
			cases.append((test.test_string, expected))

		my_epoch = getattr(self, 'tester_epoch', 0)
		cancel = threading.Event()
		tester.begin_batch(cancel)
		self.change_process_status('RUNNING')

		# Build the checker (if any) BEFORE the workers start: compiling it
		# from several threads at once would race on the same output file.
		cfg = self.checker_for()
		checker_hook = None
		if cfg:
			exe, error = checker_executable(cfg)
			if error:
				sublime.status_message('[Algorithm Competition Assistant] ' + error)
			else:
				def checker_hook(input_text, stdout, expected, default_verdict):
					result = checker_judge(cfg, exe, input_text, stdout, expected)
					message = result.get('message') or ''
					if message:
						message = '%s %s' % (t_message('checker_judged',
													   verdict=result['verdict']), message)
					return get_verdict(result['verdict']), message

		case_runner = None
		if interactive:
			cfg = self.interactor_for()
			exe, error = (None, '')
			if cfg:
				exe, error = interactor_executable(cfg)
			if error:
				sublime.status_message('[Algorithm Competition Assistant] ' + error)
				self.set_compile_bar(error)
				tester.finish_batch()
				self.change_process_status('STOPPED')
				return
			if exe and cfg:
				# One worker: an interactor is normally not reentrant, and a
				# dialogue is slow enough that concurrency buys nothing.
				workers = 1

				def case_runner(index, input_text, expected):
					# The solution keeps its own time limit; the interactor's
					# (larger) limit only widens the dialogue's wall clock.
					return interactive_run_case(
						make_manager, exe, input_text, expected,
						time_limit_ms, cwd=cfg.get('dir'),
						wall_time_limit_ms=cfg['time_limit_ms'],
						memory_limit_mb=memory_limit_mb,
						output_limit=settings.get('max_output_bytes', 0) or 0,
						cancel=cancel,
						register_kill=tester.add_batch_kill)

		label = 'interactive_running' if interactive else 'parallel_running'
		self.set_compile_bar(t(label, done=0, total=len(cases)))

		def _progress(done, total, tester=tester, epoch=my_epoch):
			# A batch that was replaced by a newer Run (or whose panel was
			# closed, or that the user just stopped) must not repaint a bar
			# that is gone or claim progress after "stopped".
			if cancel.is_set():
				return
			if tester is not self.tester or epoch != getattr(
					self, 'tester_epoch', None):
				return
			try:
				if self.view.window() is None:
					return
			except Exception:
				return
			self.set_compile_bar(t(label, done=done, total=total))

		run_parallel_batch(
			make_manager, cases, workers=workers,
			time_limit_ms=time_limit_ms, memory_limit_mb=memory_limit_mb,
			float_tolerance=settings.get('float_tolerance', 0) or 0,
			regard_pe_as_ac=bool(settings.get('regard_pe_as_ac', False)),
			on_done=lambda results, tester=tester, epoch=my_epoch,
				cancel=cancel: self._finish_parallel_batch(
					tester, epoch, cancel, results),
			on_progress=_progress,
			judge=checker_hook, case_runner=case_runner,
			cancel=cancel, on_manager=tester.add_batch_manager,
			# The parallel judge must read stderr the same way the serial one
			# does; it used to force separate stderr regardless of the setting.
			ignore_stderr=bool(settings.get('ignore_stderr', True)))
	def _finish_parallel_batch(self, tester, epoch, cancel, results):
		"""Close a batch out on the main thread; drop results of a dead run."""
		tester.finish_batch()
		if tester is not self.tester or epoch != getattr(
				self, 'tester_epoch', None):
			return
		try:
			self.change_process_status('STOPPED')
		except Exception:
			pass
		self.apply_parallel_results(results, final=not cancel.is_set())
		if cancel.is_set():
			try:
				if self.view.window() is not None:
					self.set_compile_bar(t('parallel_cancelled'))
			except Exception:
				pass
	def store_parallel_result(self, i, result):
		"""Copy one parallel result onto its Test (same shape as on_stop)."""
		tester = self.tester
		test = tester.tests[i]
		verdict = result.get('verdict')
		if verdict:
			test.set_verdict(verdict)
		test.set_stdout(result.get('stdout') or '')
		test.set_stderr(result.get('stderr') or '')
		test.set_cur_runtime(result.get('runtime') or 0)
		# Same history the serial path writes, or the parallel runner - which is
		# how most people run a full set - would leave "did my edit help?"
		# unanswerable.
		if (verdict or {}).get('name') != 'SK':
			record_runtime(self.dbg_file, i + 1, result.get('runtime') or 0)
		rtcode = result.get('rtcode')
		test.set_cur_rtcode(rtcode if rtcode is not None else 0)
		test.rtcode = str(rtcode if rtcode is not None else 0)
		memory = result.get('memory')
		if memory:
			test.set_memory(memory)
		crash = result.get('crash')
		if crash:
			test.crash_line = '%s:%d' % crash
			test.crash_path = crash[0]
			test.crash_lineno = crash[1]
			test.message = t_message('runtime_error_at', location=test.crash_line)
		if result.get('error'):
			test.message = result['error']
		elif result.get('message'):
			# e.g. the checker's verdict message
			test.message = result['message']
		test.output_capped = bool(result.get('capped', False))
		if result.get('capped'):
			# The manager's own byte cap cut this answer short. Without a word
			# about it, a truncated answer reads exactly like a wrong one.
			notice = t_message('output_truncated_warn')
			test.message = (test.message + '\n' + notice) if test.message else notice
		while len(tester.prog_out) <= i:
			tester.prog_out.append('')
			tester._prog_out_parts.append([])
			tester._prog_out_total.append(0)
			tester._prog_out_part_bytes.append(0)
		tester._prog_out_parts[i] = []
		tester._prog_out_total[i] = utf8_len(result.get('stdout') or '')
		tester._prog_out_part_bytes[i] = 0
		tester.prog_out[i] = result.get('stdout') or ''
	def apply_parallel_results(self, results, final=True):
		"""Write a finished parallel batch into the panel (main thread).

		`final=False` is a user stop: the status/verdicts that landed are
		shown, but "parallel done" and the practice statistics are not
		pretended for a run that never finished.
		"""
		v = self.view
		tester = self.tester
		if tester is None or not results or not any(results):
			# A batch stopped before its first case produced nothing to draw;
			# rewriting the panel would only erase what is already on screen.
			return
		try:
			if v.window() is None:
				return
		except Exception:
			return
		tests = tester.tests
		blocks = []
		regions = []
		offset = 0
		for i, test in enumerate(tests):
			if i < len(results) and results[i]:
				self.store_parallel_result(i, results[i])
			block = test.test_string + '\n' + tester.output_at(i).rstrip() + '\n\n'
			regions.append((offset, offset + len(test.test_string)))
			blocks.append(block)
			offset += len(block)

		# One replace for the whole panel: the block layout matches what
		# get_tie_pos()/update_configs() expect for an unfolded test.
		v.run_command('cph_test_manager', {
			'action': 'replace',
			'region': [0, v.size()],
			'text': ''.join(blocks),
		})
		for i, (begin, end) in enumerate(regions):
			tests[i].fold = False
			v.add_regions(self.REGION_BEGIN_KEY % i, [Region(begin)],
						  *self.REGION_BEGIN_PROP)
			v.add_regions('test_end_%d' % i, [Region(end, end)],
						  *self.REGION_END_PROP)
		tester.test_iter = len(tests)
		v.sel().clear()
		v.sel().add(Region(v.size()))
		self.set_compile_bar(t('parallel_done', total=len(tests)))
		self.update_configs()
		# The serial chain persists its cards at the end of on_stop; a parallel
		# batch has the same duty here, or a restart drops every verdict.
		self.memorize_tests(force=True)
		if final:
			self.record_stats()
			sublime.status_message('[Algorithm Competition Assistant] '
								   + t('parallel_done', total=len(tests)))
		else:
			sublime.status_message('[Algorithm Competition Assistant] '
								   + t('parallel_cancelled'))
	def is_skippable(self, i):
		"""True when a test must not be executed in the current chain.

		Only used by 'Run failed tests': already accepted tests keep their
		verdict and are folded out of the way instead of being re-executed.
		"""
		if not getattr(self.tester, 'run_failed', False):
			return False
		tests = self.tester.tests
		if i >= len(tests):
			return False
		# A fresh run clears every verdict, so the tests that were AC before
		# it started are remembered in 'previously_accepted'.
		if i in getattr(self.tester, 'previously_accepted', ()):
			return True
		verdict = getattr(tests[i], 'verdict', None)
		return isinstance(verdict, dict) and verdict.get('name') == 'AC'
	def next_runnable_index(self):
		"""Index of the next test this chain should run, or None when done."""
		tester = self.tester
		if tester is None:
			return None
		i = tester.test_iter
		while i < len(tester.tests):
			if self.is_skippable(i):
				i += 1
				continue
			return i
		return None
	def advance_chain(self):
		"""Start/continue the automatic run chain. True when a test started."""
		v = self.view
		tester = self.tester
		next_i = self.next_runnable_index()
		if next_i is None:
			return False
		# Fold the skipped tests: they never get inserted into the run view,
		# and folding keeps the phantom position bookkeeping consistent.
		for j in range(tester.test_iter, next_i):
			tester.tests[j].fold = True
		tester.test_iter = next_i
		v.run_command('cph_test_manager', {'action': 'new_test'})
		return True
	def get_tie_pos(self, i):
		v = self.view
		tester = self.tester
		pt = 0
		for j in range(i):
			if j >= len(tester.tests):
				break
			# output_at(): prog_out can be shorter than tests (a test this
			# session never ran). Indexing it directly raised IndexError
			# inside the Ctrl+D handler, so the delete silently did nothing.
			out_len = len(tester.output_at(j))
			running = tester.proc_run and j == tester.running_test

			if running:
				pt += len(tester.tests[j].test_string) + out_len + 1
			elif not tester.tests[j].fold:
				pt += len(tester.tests[j].test_string) + out_len + 1

			if not tester.tests[j].fold:
				pt += 2

		return pt
	def on_test_action(self, i, event):
		v = self.view
		tester = self.tester
		if tester.proc_run and event in {'test-click', 'test-edit', 'test-run', 'test-detail', 'test-close-detail'}:
			sublime.status_message(t('cannot_action_while_running', action=event))
			return
		if event == 'test-click':
			self.toggle_fold(i)
		elif event == 'test-jump':
			# RE chip on the run card: jump straight to the source line the
			# gdb replay / diagnostic located, without storing targets first.
			jump = self.jump_for(tester.tests[i])
			if jump and not jump_to_location(v, jump[0], jump[1]):
				sublime.status_message('[Algorithm Competition Assistant] ' + t('jump_no_target'))
		elif event == 'test-detail':
			# opens/refreshes the detail view of this test
			self.show_test_detail(i)
		elif event == 'test-close-detail':
			self.close_test_detail(i)
		elif event == 'test-edit':
			self.open_test_edit(i)
		elif event == 'test-stop':
			tester.terminate_async()
		elif event == 'test-run':
			if not tester.tests[i].fold:
				self.toggle_fold(i)
			tie_pos = self.get_tie_pos(i)
			v.run_command('cph_test_manager', {
				'action': 'replace',
				'region': (tie_pos, tie_pos),
				'text': '\n\n'
			})
			v.add_regions('type', \
				[Region(tie_pos + 1)], *self.REGION_BEGIN_PROP)

			self.input_start = tie_pos + 1
			self.delta_input = tie_pos + 1

			v.sel().clear()
			v.sel().add(Region(tie_pos + 1))

			self.prepare_code_view()

			tester.run_test(i)
			self.update_configs()
	def memorize_tests(self, force=False):
		"""Persist the test cards, coalesced.

		Each finished sample used to serialise every card and rewrite every
		copy of the file, so N samples cost N writes of N cards - with a
		multi-megabyte output that is hundreds of megabytes of disk traffic in
		one run, on the thread that draws the cards. Mid-chain the write is
		deferred and folded into one; the end of a chain forces it.
		"""
		if not (self.tester and self.dbg_file):
			return
		self._tests_dirty = True
		if force:
			self._flush_tests()
			return
		if getattr(self, '_tests_flush_scheduled', False):
			return
		self._tests_flush_scheduled = True
		sublime.set_timeout(self._flush_tests, 250)
	def _flush_tests(self):
		self._tests_flush_scheduled = False
		if not getattr(self, '_tests_dirty', False):
			return
		if getattr(self, '_tests_busy', False):
			# A write is in flight on the worker thread. Mark dirty again so
			# _tests_saved() runs one more round when it lands, instead of
			# either dropping the fresh data or queueing a second thread.
			return
		self._tests_dirty = False
		tests_data = [x.memorize() for x in (self.tester.get_tests())]
		# Pretty printing (tab-indented, hand-editable) inflates a
		# multi-megabyte output a lot; past ~256 KB of test data the file is
		# not hand-edited in practice, so it is written compact.
		total = 0
		for entry in tests_data:
			if isinstance(entry, dict):
				for key in ('test', 'stdout', 'expected_output'):
					try:
						total += len(entry.get(key) or '')
					except Exception:
						pass
		pretty = total <= 256 * 1024
		dbg = self.dbg_file
		self._tests_busy = True
		# Serialization and the (up to four) file writes happen on the
		# save_tests_async worker; _tests_saved lands on the main thread.
		save_tests_async(dbg, tests_data, pretty=pretty,
						 on_done=self._tests_saved)
	def _tests_saved(self, ok):
		self._tests_busy = False
		if not ok:
			# Every other save path reports this (cph_companion,
			# cph_extras, cph_import, cph_stress). Silently dropping it
			# here meant "my test points are gone" with no explanation -
			# and this is the path that stores the answers marked by hand.
			# notify_io_error names the file and the OS reason, and repeats
			# itself only to the console: a read-only folder fails on every
			# single run, and a dialog on every run is a disabled plugin.
			notify_io_error(self.dbg_file)
		if getattr(self, '_tests_dirty', False):
			# Data changed while the write was in flight: one more round.
			self._flush_tests()
	def on_insert(self, s, epoch=None):
		# Same stale-listener guard as on_out/on_stop: a killed process can
		# still be fed its sample while the next run is being set up, and
		# that text would land at the *new* delta_input, above the first card.
		if epoch is not None and epoch != getattr(self, 'tester_epoch', None):
			print('[Algorithm Competition Assistant] dropped stale on_insert from killed process')
			return
		self.view.run_command('cph_test_manager', {'action': 'insert_opd_input', 'text': s})
	def on_out(self, s, epoch=None):
		v = self.view
		# Same stale-listener guard as on_stop: a killed process can still
		# drain bytes, and those would be inserted into the *new* run view at
		# the new delta_input, corrupting it.
		if epoch is not None and epoch != getattr(self, 'tester_epoch', None):
			print('[Algorithm Competition Assistant] dropped stale on_out from killed process')
			return
		self.view.run_command('cph_test_manager', {'action': 'insert_opd_out', 'text': s})
		if not self.out_region_set:
			self.out_region_set = True
	def _apply_replayed_crash(self, test, test_id, location, from_verdict=None):
		"""Main thread: write a gdb result into the card it belongs to."""
		try:
			if self.tester is None or test_id >= len(self.tester.tests):
				return
			if getattr(self.tester, 'proc_run', False) or getattr(
					self.tester, 'batch_active', False):
				# A newer run owns the panel regions now; do not repaint
				# under it.
				return
			if self.tester.tests[test_id] is not test:
				# The list shifted (a test was deleted or swapped) while gdb
				# ran: the index now names a different card.
				return
			crash_line = '%s:%d' % location
			test.crash_line = crash_line
			test.crash_path = location[0]
			test.crash_lineno = location[1]
			test.message = t_message('runtime_error_at', location=crash_line)
			if from_verdict and (test.verdict or {}).get('name') == from_verdict:
				test.set_verdict(get_verdict('runtime_error'))
			sublime.status_message('[Algorithm Competition Assistant] '
								   + t('runtime_error_at', location=crash_line))
			self.update_configs(only_ids=[test_id])
			self.memorize_tests()
		except Exception as e:
			print('[Algorithm Competition Assistant] replay update failed: %s' % e)
	def _replay_crash_async(self, pm, source_file, stdin_text, time_limit_ms,
						   epoch, test, test_id, from_verdict=None):
		"""Run the gdb replay off the UI thread.

		It waits up to 5 s for gdb, and it used to run inside on_stop - so
		every TLE (and every RE that needed a frame) froze the editor. The
		verdict is shown at once and upgraded to RE if the replay finds a
		crash frame.
		"""
		def worker():
			location = _replay_crash(pm, source_file, stdin_text, time_limit_ms)
			if not location:
				return

			def deliver():
				if epoch is not None and epoch != getattr(
						self, 'tester_epoch', None):
					return
				self._apply_replayed_crash(test, test_id, location,
										   from_verdict)

			post_to_ui(deliver)

		thread = threading.Thread(target=worker)
		thread.daemon = True
		thread.start()
	def on_stop(self, rtcode, runtime, crash_line=None, epoch=None,
				checker=None):
		v = self.view
		# Drop callbacks from a stale listener thread whose process was
		# killed by a re-run: they would corrupt the new tester's state
		if epoch is not None and epoch != getattr(self, 'tester_epoch', None):
			print('[Algorithm Competition Assistant] dropped stale on_stop from killed process')
			return
		tester = self.tester

		test_id = self.tester.running_test
		_inp = self.tester.tests[test_id].test_string
		# The pump has folded its parts by now (tester __on_stop), but fold
		# again here: the panel also lands on this path for parallel results.
		self.tester.fold_outputs()
		_outp = self.tester.prog_out[test_id]
		_outp = _outp.rstrip('\n')
		# The unfolded run-panel block is _inp + '\n' + output + '\n\n'. Those
		# two trailing newlines are BUFFER LAYOUT (get_tie_pos() adds 2 for
		# them), not program output. Keep them in a local used only for the
		# replace below: mixing them into _outp made test.stdout (and every
		# copy/persist/display built from it) two lines and two bytes larger
		# than what the detail body showed - "16 lines" above 14 lines.
		_buf_outp = _outp + '\n' + '\n' if tester.running_new else _outp

		self.tester.tests[test_id].set_cur_runtime(runtime)
		self.tester.tests[test_id].set_cur_rtcode(rtcode)

		pm = tester.process_manager
		time_limit_ms = None
		memory_limit_mb = None
		if hasattr(pm, 'get_time_limit_ms'):
			time_limit_ms = pm.get_time_limit_ms()
		if hasattr(pm, 'get_memory_limit_mb'):
			memory_limit_mb = pm.get_memory_limit_mb()

		# Actually measured peak memory of the process. Without this the
		# memory_limit_mb setting was dead code and MLE could never happen.
		memory_used_mb = None
		try:
			# Any manager exposing the getter counts (real ProcessManager and the
			# duck-typed stand-ins the tests drive).
			getter = getattr(pm, 'get_peak_memory_mb', None)
			if getter is not None:
				memory_used_mb = getter()
		except Exception:
			memory_used_mb = None

		float_tolerance = get_settings().get('float_tolerance', 0) or 0

		stderr = ''
		if getattr(pm, 'separate_stderr', False) and hasattr(pm, 'get_stderr'):
			stderr = pm.get_stderr()

		# Every stored accepted answer, not one arbitrary set member: the
		# accept button adds a newly correct output to the set, and a verdict
		# that only knew about one of them reported the other as WA.
		answers = _ordered_answers(self.tester.tests[test_id])
		expected_output = answers[0] if answers else (
			self.tester.tests[test_id].expected_output or '')

		# A crash location recovered by the gdb replay above. Set before the
		# verdict is chosen so the RE branch below can prefer it over the
		# libstdc++ header line that appears in the program's own output.
		crash_location = None

		# Unified judge kernel (core/cph_judge.py, docs/REFACTOR_SPEC.md sec 2):
		# the serial path no longer keeps its own copy of the verdict rules.
		output_capped = (getattr(pm, 'output_capped', False)
						 or getattr(tester, 'output_truncated', False))
		tle_killed = bool(getattr(tester, 'tle_killed', False))
		if tle_killed and not (looks_like_crash(stderr) or looks_like_crash(_outp)):
			# Optional enhancement only: the verdict no longer depends on gdb.
			# On Windows an aborting program was reaped ~4.5s late (WER); the
			# no-dialog error mode in core/cph_proc removes that, and the replay
			# only adds the user's frame when it can.
			self._replay_crash_async(
				pm, getattr(pm, 'file', None) or self.dbg_file, _inp,
				time_limit_ms, epoch, tester.tests[test_id], test_id,
				from_verdict='TLE')
		verdict = judge_run(
			rtcode=int(rtcode) if rtcode is not None else 0,
			runtime=runtime,
			time_limit_ms=time_limit_ms,
			memory_limit_mb=memory_limit_mb,
			stderr=stderr,
			stdout=_outp,
			expected_outputs=answers or [expected_output],
			memory_used_mb=memory_used_mb,
			output_capped=output_capped,
			cancelled=bool(getattr(pm, 'terminated', False)) and not tle_killed,
			timed_out=tle_killed,
			regard_pe_as_ac=bool(get_settings().get('regard_pe_as_ac', False)),
			float_tolerance=float_tolerance,
		)
		if output_capped:
			notice = t_message('output_truncated_warn')
			old_message = getattr(self.tester.tests[test_id], 'message', '') or ''
			if notice not in old_message:
				self.tester.tests[test_id].message = (
					old_message + '\n' + notice if old_message else notice)

		if memory_used_mb:
			self.tester.tests[test_id].set_memory(memory_used_mb)
		self.tester.tests[test_id].set_verdict(verdict)
		self.tester.tests[test_id].output_capped = bool(output_capped)
		self.tester.tests[test_id].set_stdout(_outp)
		# Remember the measurement per test point. set_cur_runtime() overwrites
		# the single previous number, so "did my optimisation help" was
		# unanswerable one run after the edit - the detail can only show a
		# before/after if the before was written down. Manual stops are not
		# measurements, so a SK is not recorded.
		if verdict['name'] != 'SK':
			record_runtime(self.dbg_file, test_id + 1, runtime)

		# An AC that used 95 % of the limit is a trap: on a judge whose machine
		# is slower the same code is a TLE. Warn in the status bar; the verdict
		# itself is left exactly as computed.
		if verdict['name'] in ('AC', 'PE'):
			_risk = tle_advisory(runtime, time_limit_ms)
			if _risk:
				sublime.status_message('[Algorithm Competition Assistant] ' + t(
					'near_tle_warn', pct=int(round(_risk * 100)),
					runtime=int(runtime or 0), limit=int(time_limit_ms or 0)))

		self._on_stop_re_hint(test_id, verdict, pm, stderr, _outp,
							 crash_location, time_limit_ms, _inp, epoch)
		self._on_stop_tle_hints(test_id, verdict, pm, stderr, _outp)
		verdict = self._apply_checker_verdict(test_id, verdict, checker,
										  _outp, expected_output)
		self._on_stop_wa_release_hint(test_id)
		self.tester.tests[test_id].set_stderr(stderr)
		self.tester.tests[test_id].set_expected_output(expected_output)

		self._render_stopped_card(v, tester, test_id, _inp, _buf_outp,
								  float_tolerance)
		tester = self.tester
		self.memorize_tests()

		self._finish_stop_chain(tester, verdict, test_id)
	def _on_stop_re_hint(self, test_id, verdict, pm, stderr, _outp,
					  crash_location, time_limit_ms, _inp, epoch):
		"""RE: locate the crash line and fill the message (split out of on_stop)."""
		# Locate a runtime error instead of leaving a bare RE badge: a Python
		# traceback / Java stack trace / sanitizer diagnostic in the program's
		# output names the file and the line. (`crash_line` used to be a
		# parameter that was accepted but never computed.)
		if verdict['name'] == 'RE':
			source_file = getattr(pm, 'file', None) or self.dbg_file
			location = crash_location
			if not location:
				location = find_crash_location(stderr or _outp, source_file)
			# What the program's own output names is usually a libstdc++
			# header (stl_vector.h:1263 for a vector out-of-bounds read): real,
			# but useless, because the line the user has to fix is their own.
			# One gdb replay (~0.35s measured) turns it into their frame, and
			# is the only source of a line at all when the crash printed
			# nothing. Skipped when the output already named their file.
			if not _names_source(location, source_file):
				# gdb can take seconds: leave the card as it is for now and
				# fill the frame in when the replay returns.
				self._replay_crash_async(pm, source_file, _inp, time_limit_ms,
										 epoch, self.tester.tests[test_id],
										 test_id)
			if location:
				crash_line = '%s:%d' % location
				self.tester.tests[test_id].crash_line = crash_line
				# kept apart as well: the detail view turns them into a link
				self.tester.tests[test_id].crash_path = location[0]
				self.tester.tests[test_id].crash_lineno = location[1]
				self.tester.tests[test_id].message = t_message('runtime_error_at',
															   location=crash_line)
				sublime.status_message('[Algorithm Competition Assistant] '
									   + t('runtime_error_at', location=crash_line))



	def _on_stop_tle_hints(self, test_id, verdict, pm, stderr, _outp):
		"""TLE: explain what is most likely behind the bare TLE badge."""
		# A TLE is the verdict the user can least explain, so say what is
		# most likely behind it instead of leaving a bare red badge.
		if verdict['name'] == 'TLE':
			hints = []
			if not (stderr or '').strip() and not (_outp or '').strip():
				# The watchdog killed the process, so there is no exit code
				# to judge by, and with no output there is no crash signature
				# either - the usual cause is a program still waiting for
				# input (an incomplete sample) or a silent infinite loop.
				hints.append(t_message('tle_no_output'))
			try:
				compile_cmd = pm.get_compile_cmd() or ''
			except Exception:
				compile_cmd = ''
			if '-DLOCAL' in compile_cmd or '-DDEBUG' in compile_cmd:
				# A debug build is not a judge build: the usual -DLOCAL
				# template pulls in algo/debug.h, whose debug() writes to the
				# unbuffered stderr on every call. Inside a loop that is
				# O(n^2) output, and the program runs orders of magnitude
				# slower than it would on the judge.
				hints.append(t_message('tle_debug_build'))
			if hints:
				self.tester.tests[test_id].message = '\n'.join(hints)



	def _apply_checker_verdict(self, test_id, verdict, checker, _outp,
							  expected_output):
		"""Apply the configured checker (SPJ) verdict; returns the verdict."""
		# A configured checker (SPJ) decides AC/WA/PE itself instead of the
		# token comparison - and it is the only way to judge a problem whose
		# answer is "any valid construction". Runs last so the RE/TLE hints
		# above are kept and the checker message is appended to them.
		if checker is None:
			# Fallback for callers that do not pre-compute it (the unit
			# tests, and any duck-typed tester): the normal serial path
			# judges on the pump thread and passes the tuple in.
			checker_verdict, checker_message = self.apply_checker(
				test_id, _outp, expected_output)
		else:
			checker_verdict, checker_message = checker
		if checker_verdict is not None:
			# A checker verdict judges the program's output. TLE/RE/SK are
			# not output verdicts: a real judge never reaches the checker for
			# them (the solution was killed or crashed), so the checker's
			# call on partial bytes must not rewrite them.
			if verdict['name'] in ('AC', 'WA', 'PE'):
				self.tester.tests[test_id].set_verdict(checker_verdict)
				if checker_message:
					existing = self.tester.tests[test_id].message
					self.tester.tests[test_id].message = \
						(existing + '\n' if existing else '') + checker_message
		elif checker_message:
			# The checker itself failed to compile or run: that diagnostic
			# matters whatever the verdict turned out to be.
			existing = self.tester.tests[test_id].message
			self.tester.tests[test_id].message = \
				(existing + '\n' if existing else '') + checker_message

		return verdict


	def _on_stop_wa_release_hint(self, test_id):
		"""Mention once per file that a WA may be a release-mode UB read."""
		# Release mode cannot see undefined behaviour, and that is the one
		# failure the user cannot explain from the output: at -O2 an
		# out-of-bounds read returns heap garbage, so the program prints a
		# random number and exits 0 - the verdict is a plain WA with nothing
		# pointing at the real cause. Checked after the checker so an SPJ that
		# accepted the answer does not get the note, and mentioned once per
		# file: a wrong answer is normal and must not come with a lecture.
		if self.tester.tests[test_id].verdict['name'] == 'WA' \
				and not build_mode_label(self.dbg_file):
			key = (self.dbg_file or '').replace('\\', '/').lower()
			if key and key not in _WA_RELEASE_HINTED:
				_WA_RELEASE_HINTED.add(key)
				existing = self.tester.tests[test_id].message
				self.tester.tests[test_id].message = \
					(existing + '\n' if existing else '') + t_message('wa_release_hint')



	def _finish_stop_chain(self, tester, verdict, test_id):
		"""After a verdict: chain continuation, saves, stats, detail refresh."""
		v = self.view
		# Chain into the next test. The old code only continued when
		# rtcode == 0, so one WA silently skipped every remaining sample
		# (and Companion problems with several samples only ran the first).
		# Modes:
		#   normal     - stop at the first failure (stop_on_first_failure)
		#   run all    - always continue
		#   run failed - continue, skipping tests already marked AC
		stop_on_first = get_settings().get('stop_on_first_failure', True)
		# The checker may have replaced the local verdict, so read what the
		# card actually carries now (an SPJ that accepts the output must let
		# the chain continue; one that rejects it must be able to stop it).
		final_verdict = getattr(self.tester.tests[test_id], 'verdict',
								None) or verdict
		cont = chain_continues(
			final_verdict, stop_on_first=stop_on_first,
			run_all=getattr(tester, 'run_all', False),
			run_failed=getattr(tester, 'run_failed', False))
		if tester.running_new and cont and self.next_runnable_index() is not None:
			self.update_configs(update_last=True)
			sublime.set_timeout(self.advance_chain, 10)
		else:
			sublime.set_timeout(self.update_configs, 100)
			self.update_summary_bar()
			# Whatever the chain deferred is on disk before anything else can
			# touch these cards.
			self.memorize_tests(force=True)
			# The chain is over: this is the one moment the whole run's
			# verdicts are known, so record them for the practice stats.
			self.record_stats()

		# Refresh the open detail of this test (view mode and phantom mode)
		window = v.window()
		if window is not None and test_id < len(tester.tests):
			if self.get_detail_style() == 'phantom':
				if test_id in getattr(self, 'detail_open', set()):
					if tester.tests[test_id].fold:
						self.close_test_detail(test_id)
					else:
						pt = self.get_tie_pos(test_id)
						pt += len(tester.tests[test_id].test_string) + len(tester.output_at(test_id)) + 1
						detail = tester.tests[test_id].get_detail(test_id, pt, self.on_test_action, self.view)
						if test_id < len(self.detail_phantoms):
							self.detail_phantoms[test_id].update([detail])
			else:
				name = self.get_detail_view_name(test_id)
				for wv in window.views():
					if wv.name() == name and self._detail_view_belongs(wv):
						try:
							self._mark_detail_view(wv, test_id)
							self._fill_detail_view(test_id,
							                      tester.tests[test_id], wv)
						except Exception:
							break
						break


	def _render_stopped_card(self, v, tester, test_id, _inp, _buf_outp,
						  float_tolerance):
		"""Write one finished test point back into the run view."""
		v.erase_regions('type')
		line = v.line(self.input_start)

		input_end = v.line(Region(self.delta_input)).end()

		if tester.running_new and self.tester.tests[test_id].is_correct_answer(self.tester.output_at(test_id), float_tolerance):
			v.run_command('cph_test_manager', {
				'action': 'replace',
				'region': (self.input_start, input_end),
				'text': ''
			})
		else:
			v.run_command('cph_test_manager', {
				'action': 'replace',
				'region': (self.input_start, input_end),
				'text': _inp + '\n' + _buf_outp
			})

			self.tester.tests[test_id].fold = False

			v.add_regions(self.REGION_BEGIN_KEY % test_id, \
				[Region(line.begin(), line.end())], *self.REGION_BEGIN_PROP)

		v.show(self.input_start + 20)

		v.add_regions('test_end_%d' % test_id, \
			[Region(self.input_start + len(_inp) + 1, self.input_start + len(_inp) + 1)], \
				*self.REGION_END_PROP)

		v.run_command('cph_test_manager', {'action': 'set_cursor_to_end'})



	def prepare_code_view(self):
		code_view = self.get_view_by_id(self.code_view_id)
		if code_view:
			if code_view.is_dirty():
				code_view.run_command('save')
	def _recover_session_from_run_view(self, v):
		"""Rebuild the in-memory session lost after a plugin reload/restart.

		The run view is named '<source file name> -run'. When Sublime reloads
		the plugin (or hot_exit restores the -run tab) the OLD results are
		still on screen but this command instance is brand new, so
		self.session is None - and make_opd used to clear_all() the old
		results away first and only then discover there was nothing to
		restore ("cant restore session"), which is exactly the reported
		"old result page disappears and the new UI never appears". Recover
		the session from the view name instead, so the press rebuilds and
		re-runs like every other press.

		Returns the session dict, or None when the source view cannot be
		found (then the original fallback message still applies).
		"""
		name = v.name() or ''
		if not name.endswith(' -run') or not name[:-len(' -run')]:
			return None
		base = name[:-len(' -run')]
		window = v.window()
		if window is None:
			return None
		code = None
		# The panel carries its source's full path: with two main.cpp open,
		# the basename below attached this panel to the wrong one.
		tagged = None
		try:
			tagged = v.settings().get(RUN_SOURCE)
		except Exception:
			tagged = None
		if tagged:
			want = os.path.normcase(os.path.normpath(tagged))
			try:
				for cand in window.views():
					fname = cand.file_name() or ''
					if fname and os.path.normcase(os.path.normpath(fname)) == want:
						code = cand
						break
			except Exception:
				code = None
			if code is None:
				try:
					code = window.find_open_file(tagged)
				except Exception:
					code = None
		if code is None and not tagged:
			try:
				code = window.find_open_file(base)
			except Exception:
				code = None
			if code is None:
				# Fallback for hosts without Window.find_open_file: scan views.
				try:
					for cand in window.views():
						fname = cand.file_name() or ''
						if os.path.split(fname)[1] == base:
							code = cand
							break
				except Exception:
					return None
		if code is None or not code.file_name():
			return None
		code_file = code.file_name()
		try:
			limits = get_problem_limits(code_file) or {}
		except Exception:
			limits = {}
		try:
			scope = code.scope_name(0).split()[0]
		except Exception:
			scope = ''
		return {
			'run_file': code_file,
			'build_sys': scope,
			'clr_tests': False,
			'sync_out': bool(get_settings().get('sync_output', False)),
			'code_view_id': code.id(),
			'time_limit_ms': limits.get('time_limit_ms'),
			'memory_limit_mb': limits.get('memory_limit_mb'),
		}
	def make_opd(self, edit, run_file=None, build_sys=None, clr_tests=False, \
		sync_out=False, code_view_id=None, load_session=False,
		time_limit_ms=None, memory_limit_mb=None,
		run_all=False, run_failed=False, force_compile=False, parallel=False):

		v = self.view

		if _mo_run_view_gone(v):
			return

		# Every Run force-kills whatever the previous run left unfinished -
		# a live process, a parallel batch, or a compile still in flight.
		# A second press is never dropped just because the first is busy.
		_tester = self.tester
		_status = v.get_status('process_status')
		_batch = _tester is not None and getattr(_tester, 'batch_active', False)
		if _status in ('RUNNING', 'COMPILING') or \
				(_tester is not None and _tester.proc_run) or _batch or \
				getattr(self, 'compiling_since', None) is not None:
			# Invalidate the old tester's callbacks BEFORE killing so a
			# stale __on_stop (or a late after_compile from a cancelled
			# compile) is dropped on the way to the rerun.
			self.tester_epoch = getattr(self, 'tester_epoch', 0) + 1
			self.compiling_since = None
			_mo_rerun_after_busy(
				self, v, run_file, build_sys, clr_tests, sync_out,
				code_view_id, load_session, time_limit_ms,
				memory_limit_mb, run_all, run_failed, force_compile,
				parallel)
			return

		state = _mo_prepare_run_panel(
			self, v, run_file, build_sys, clr_tests, sync_out,
			code_view_id, load_session, time_limit_ms, memory_limit_mb)
		if state is None:
			return
		(run_file, build_sys, clr_tests, sync_out, code_view_id,
		 time_limit_ms, memory_limit_mb) = state

		# Close this source's stale detail tabs before the rebuild.
		try:
			win = v.window()
			if win is not None and run_file:
				stale_details = [wv for wv in views_owned_by(win, run_file)
				                 if wv.settings().get('cph_detail_source')]
				close_views(stale_details)
		except Exception:
			pass

		self.prepare_code_view()

		if not v.settings().get('word_wrap'):
			v.run_command('toggle_setting', {'setting': 'word_wrap'})

		# Load samples on a worker; start_runner fires once compile and load are in.
		self.tester_epoch = getattr(self, 'tester_epoch', 0) + 1
		loaded_holder = {'tests': None, 'previously_accepted': set()}
		my_epoch = getattr(self, 'tester_epoch', 0)

		def load_worker(rf=run_file):
			loaded = load_all_tests(rf)
			sublime.set_timeout(lambda: tests_loaded(loaded), 0)

		def tests_loaded(loaded_data):
			_mo_apply_loaded_tests(self, loaded_data, my_epoch, run_file,
								   load_session, loaded_holder, start_runner)

		_mo_dispatch_tests_load(run_file, clr_tests, load_worker,
								tests_loaded)

		file_ext = path.splitext(run_file)[1][1:]

		self.change_process_status('COMPILING')

		process_manager = _mo_make_process_manager(
			run_file, build_sys, time_limit_ms, memory_limit_mb)

		def start_runner():
			"""Build the Tester and start the first run once compile+load landed."""
			if loaded_holder.get('started') or loaded_holder.get('failed'):
				return
			tests = loaded_holder.get('tests')
			if tests is None or not loaded_holder.get('compiled'):
				return
			loaded_holder['started'] = True
			# Reset the insertion point in the callback that dispatches the first run.
			self.delta_input = 0
			_mo_launch_tester(self, v, process_manager, tests,
							  loaded_holder, sync_out, run_failed,
							  run_all, parallel)

		def after_compile(cmp_data, cached, fingerprint):
			"""Apply the compile result. Runs on the main thread, on purpose."""
			if getattr(self, 'tester_epoch', 0) != my_epoch:
				# A newer Run was pressed while this compile was in flight.
				return
			self.compiling_since = None
			v = self.view
			self.change_process_status('COMPILED')
			if cmp_data is None or cmp_data[0] == 0:
				remember_compile(process_manager, fingerprint)
				if cached:
					self.set_compile_bar(t('compile_cached'))
				else:
					_mo_show_compile_success(self, cmp_data)
				# The compile half of the gate is down: start_runner fires the
				# first run only now that this AND the sample load are both in.
				loaded_holder['compiled'] = True
				start_runner()
			else:
				loaded_holder['failed'] = True
				# The compile error text is the first thing this panel shows.
				self.delta_input = 0
				_mo_show_compile_failure(self, v, cmp_data)

		def compile():
			# The fingerprint is taken once, before the compiler runs: the old
			# code walked the headers and globbed the extra sources a second
			# time on every Run just to remember what it had checked.
			cmp_data, cached, fingerprint = _mo_compile_for_run(
				self, process_manager, force_compile)
			# g++ was the right thing to run on Sublime's one shared async
			# worker; the panel is not. Drawing the compile chip, building the
			# Tester and starting the chain all touch views, and doing that
			# here queued every other plugin's set_timeout_async work behind a
			# compile - which is what made a run freeze the editor.
			sublime.set_timeout(lambda: after_compile(cmp_data, cached, fingerprint), 0)

		self.set_compile_bar(t('compiling'), type='compiling')
		# Mark compile start only now - the terminate/rerun path above
		# must never be blocked by this guard on its re-entry
		self.compiling_since = time()

		sublime.set_timeout_async(compile, 10)
