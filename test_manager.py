"""
Algorithm Competition Assistant - 主测试管理器

Command entry points and action dispatch only (docs/REFACTOR_SPEC.md
sec 5.1). The implementation lives in core/cph_panel.py, core/cph_run.py,
core/cph_actions.py, core/cph_detail.py, core/cph_model.py and
core/cph_view_tester.py; the names are re-exported here so existing
imports of test_manager keep working.
"""

import sublime, sublime_plugin
import os
import re
from sublime import Region, Phantom, PhantomSet
from os import path
from time import monotonic, sleep, time
import threading

from .Modules.ProcessManager import ProcessManager
from .core.cph_settings import package_name, get_settings, get_tests_paths, load_all_tests, save_tests, save_tests_async, is_run_supported_ext, get_problem_limits, notify_io_error, get_problem_io, record_runtime, last_io_error
from .core.cph_target import visible as context_menu_visible
from .core.cph_jump import (diagnostics as parse_diagnostics,
							esc, links_html, one_link, set_targets,
							jump_to_location,
							handle_event as handle_jump_event)
from .core.cph_build_mode import label as build_mode_label
from .core.cph_views import (tag_run_view, tag_detail_view,
							 detail_view_matches,
							 views_owned_by, close_views)
from .core.cph_std_ladder import reset as std_ladder_reset
from .core.cph_calibrate import label as calibrate_label
from .core.cph_parallel import run_batch as run_parallel_batch
from .core.cph_checker import (config as checker_config,
							   executable as checker_executable,
							   judge as checker_judge)
from .core.cph_stats import record_run as stats_record_run
from .core.cph_stats import take_save_error as stats_take_save_error
from .core.cph_subtasks import (parse as subtask_parse,
								evaluate as subtask_evaluate,
								html as subtask_html)
from .core.cph_interactive import (config as interactor_config,
								   executable as interactor_executable,
								   run_case as interactive_run_case)
from .core.cph_resources import read_resource
from .core.cph_text import truncate_utf8, utf8_len
from .Highlight.test_interface import (get_test_styles, is_classic,
                                     panel_theme)
from .core.cph_verdict import (get_verdict, get_verdict_for_answers,
							   get_verdict_by_name, build_line_diff,
							   apply_output_limit,
							   outputs_equal, find_crash_location,
							   looks_like_crash)
from .core.cph_judge import judge as judge_run
from .core.cph_gdb_trace import names_source as _names_source_impl
from .core.cph_i18n import t, t_message
from .core.cph_text import clamp_output
from .core.cph_answers import (
    _answers_after_edit, _as_answer_list, _clean_newlines, _matching_answer,
    _ordered_answers, _primary_answer,
)
from .core.cph_compile import (
    _compile_cache, _include_scan_cache, _iter_local_includes, _source_fingerprint,
    remember_compile, should_skip_compile,
)
from .core.cph_render import (
    _MEMORY_COL, _QUIET_VERDICTS, _RUNTIME_COL, _VERDICT_HUE, _VERDICT_SYMBOLS,
    _card_row_segments, _count_text_units, _display_width, _ellipsize, _first_diff_hint,
    _kind_bg, _label_prefixed, _large_sample_preview, _limit_reference, _limits_for,
    _metric_color, _pad_metric, _row_bg, _row_font_metrics, _themed_verdict_text,
    _verdict_badge_text, _verdict_colors, _verdict_symbol, _widest_row_px,
    estimate_card_width_px, estimate_panel_width_px,
)
from .core.cph_panel import (
    CphPanelMixin, _DETAIL_DIFF_LIMIT, _INTERACTIVE_WAIT_LIMIT_S, _OUT_CHUNK,
    _TLE_KILL_GRACE_S, _WA_RELEASE_HINTED, _diff_with_cap, _names_source, _replay_crash,
    chain_continues, post_to_ui, run_view_status_label, tle_advisory,
)
from .core.cph_model import (
    Test, Tester,
)
from .core.cph_actions import (
    CphActionsMixin,
)
from .core.cph_run import (
    CphRunMixin,
)
from .core.cph_detail import (
    CphDetailMixin, CphDetailViewMixin,
)
from .core.cph_view_tester import (
    CloseListener, LayoutListener, ModifiedListener, CphViewTesterCommand, _trim_run_views,
)

#: The run() branches that actually write the panel buffer (directly or via
#: a helper they call). Everything else - including the sync_read_only
#: dispatch every caret move sends - must NOT unlock the view: unlocking on
#: every dispatch meant two real view writes per cursor movement (the unlock
#: in run(), and the read-only restore at its end).
_WRITE_ACTIONS = frozenset((
	'insert_line', 'insert_cb', 'insert_opd_input', 'insert_opd_out',
	'replace', 'erase', 'erase_all', 'make_opd', 'new_test',
))

class CphTestManagerCommand(CphRunMixin, CphPanelMixin, CphActionsMixin, CphDetailMixin, sublime_plugin.TextCommand):
	REGION_BEGIN_KEY = 'test_begin_%d'
	REGION_END_KEY = 'test_end_%d'
	# Built from package_name (the name Sublime addresses this package by, with
	# any .sublime-package suffix removed) rather than a hardcoded name: the two
	# arrow icons must resolve whether the package is installed as a zip by
	# Package Control or opened from a differently named checkout. base_name
	# would carry the .sublime-package suffix in the zip case and resolve to
	# nothing.
	REGION_BEGIN_PROP = ['string', 'Packages/%s/icons/arrow_right.png' % package_name, \
				sublime.DRAW_NO_FILL | sublime.DRAW_STIPPLED_UNDERLINE | \
					sublime.DRAW_NO_OUTLINE | sublime.DRAW_EMPTY_AS_OVERWRITE]
	REGION_END_PROP = ['variable.c++', 'Packages/%s/icons/arrow_left.png' % package_name, sublime.HIDDEN]
	# Dispatched actions that index the test model. A failed compile leaves
	# the -run panel open with tester = None, yet the bindings scoped to
	# source.TestSyntax still fire there (Ctrl+D, swap, the test menu), which
	# used to raise AttributeError: 'NoneType' object has no attribute ...
	ACTIONS_NEEDING_TESTER = frozenset((
		'insert_line', 'new_test', 'delete_test', 'delete_tests',
		'swap_tests', 'show_test_menu', 'show_test_action_menu',
		'apply_edit_changes', 'accept_test', 'decline_test', 'toggle_fold',
	))

	Test = Test
	Tester = Tester

	def __init__(self, view):
		self.view = view
		# Deferred attributes: the run view can be restored by Sublime's
		# hot_exit before any real run happened, and Ctrl+Alt+B there used
		# to crash with AttributeError on these.
		self.dbg_file = None
		self.code_view_id = None
		self.input_start = 0
		self.delta_input = 0
		self.tester = None
		self.session = None
		self.test_phantoms = [PhantomSet(view, 'test-phantoms-' + str(i)) for i in range(10)]
		# The compile chip used to be written into test_phantoms[0] - the very
		# slot the first test card occupies, since both anchor at Region(0).
		# Whichever was drawn last erased the other: "Compiling..." hid card 1,
		# and the next card refresh hid a compile failure nobody had seen yet.
		self.compile_phantom = PhantomSet(view, 'cph-compile-phantom')
		self.summary_phantom = PhantomSet(view, 'cph-summary-phantom')
		# Panel auto-fit scheduling state (see schedule_auto_fit_panel_width).
		# The run view can be restored by hot_exit, so read them with getattr
		# everywhere instead of relying on __init__ having run.
		self._fit_scheduled = False
		self._fit_dirty = False
		self._fit_last_cols1 = None

	def run(self, edit, action=None, run_file=None, build_sys=None, text=None, clr_tests=False, \
			sync_out=False, code_view_id=None, var_name=None, pos=None, \
			load_session=False, region=None, frame_id=None, data=None, id=None, dir=1,
			time_limit_ms=None, memory_limit_mb=None,
			run_all=False, run_failed=False, force_compile=False, part=None,
			parallel=False, answers=None, original=None, manual=True):

		v = self.view

		# Lazy initialization: ensure settings are loaded
		try:
			from .core.cph_settings import get_settings, try_load_settings
			if not get_settings():
				try_load_settings()
		except Exception:
			pass

		# Unlock only for a branch that really writes the buffer (see
		# _WRITE_ACTIONS); the trailing sync_read_only() restores read-only
		# after a write and no-ops otherwise.
		if action in _WRITE_ACTIONS and v.is_read_only():
			v.set_read_only(False)

		if self.tester is None and action in self.ACTIONS_NEEDING_TESTER:
			sublime.status_message(t('panel_not_ready'))
			return

		if action == 'insert_line':
			self.insert_text(edit)

		elif action == 'insert_cb':
			self.insert_cb(edit)

		elif action == 'insert_opd_input':
			v.insert(edit, self.delta_input, text)
			self.delta_input += len(text)

		elif action == 'insert_opd_out':
			v.insert(edit, self.delta_input, text)
			self.delta_input += len(text)

		elif action == 'replace':
			v.replace(edit, Region(region[0], region[1]), text)

		elif action == 'erase':
			v.erase(edit, Region(region[0], region[1]))

		elif action == 'apply_edit_changes':
			self.apply_edit_changes()

		elif action == 'refit_panel':
			# Re-fit after an external layout change (tab switch, fold).
			# A freshly restored panel may not have a tester yet.
			if self.tester is not None:
				self.schedule_auto_fit_panel_width()

		elif action == 'make_opd':
			self.make_opd(edit, run_file=run_file, build_sys=build_sys, clr_tests=clr_tests, \
				sync_out=sync_out, code_view_id=code_view_id,
				load_session=load_session, time_limit_ms=time_limit_ms,
				memory_limit_mb=memory_limit_mb,
				run_all=run_all, run_failed=run_failed, force_compile=force_compile,
				parallel=parallel)

		elif action == 'close':
			# CphTestManagerCommand has no .process_manager attribute; the
			# process lives on the tester. The old code raised AttributeError
			# here so closing the run view silently left the process alive.
			try:
				if self.tester is not None:
					self.tester.terminate_async()
			except Exception:
				print('[Algorithm Competition Assistant] process terminating error')

		elif action == 'new_test':
			self.new_test(edit, manual=manual)

		elif action == 'delete_tests':
			self.delete_tests(edit)

		elif action == 'erase_all':
			v.replace(edit, Region(0, v.size()), '\n')

		elif action == 'benchmark':
			self.benchmark()

		elif action == 'refresh_status':
			# Recompute the run panel's status label (language + limits +
			# build mode). Used by the Debug/Release toggle so the new mode
			# shows up immediately instead of only on the next run.
			try:
				tl = ml = None
				if self.tester is not None:
					tl = self.tester.process_manager.get_time_limit_ms()
					ml = self.tester.process_manager.get_memory_limit_mb()
			except Exception:
				tl = ml = None
			v.set_status('opd_info', run_view_status_label(self.dbg_file, tl, ml))

		elif action == 'kill_proc':
			# Ctrl+X is also the default cut shortcut: only take it over
			# while something is actually running, and never crash when
			# the run view has no tester yet (fresh / restored view).
			tester = self.tester
			alive = tester is not None and (
				tester.proc_run or self.view.get_status('process_status') == 'RUNNING')
			if not alive:
				sublime.status_message(t('no_running_process'))
				return
			try:
				tester.terminate_async()
			except Exception as e:
				print('[Algorithm Competition Assistant] terminate failed: %s' % e)
				sublime.status_message(t('no_running_process'))

		elif action == 'show_test_menu':
			self.show_test_menu()

		elif action == 'copy_test_part':
			self.copy_test_part(part=part)

		elif action == 'set_test_input':
			self.set_test_input(id=id, test=data)

		elif action == 'set_correct_answer':
			self.set_correct_answer(id=id, data=data,
									answers=answers, original=original)

		elif action == 'delete_test':
			self.delete_test(edit, id)

		elif action == 'swap_tests':
			self.swap_tests(edit, dir=dir)

		elif action == 'toggle_hide_phantoms':
			self.toggle_hide_phantoms()

		elif action == 'update_configs':
			# Repaint the cards after an external setting change (such as
			# hide_phantoms or panel_style). update_configs() no-ops when the
			# view has no tester, so this is safe on a restored/empty panel.
			self.update_configs()

		elif action == 'set_cursor_to_end':
			v.sel().clear()
			v.sel().add(Region(v.size(), v.size()))

		self.sync_read_only()


class CphTestDetailViewCommand(CphDetailViewMixin, sublime_plugin.TextCommand):
	"""Detail tab command; see core/cph_detail.CphDetailViewMixin."""

	run = CphDetailViewMixin.run


# Sublime decorates an EventListener's handlers through
# `cls.__dict__[method_name]`, so a handler that only exists on a mixin raises
# KeyError at load time and the WHOLE module fails to load - which is exactly
# what happened: no command from this module existed and Run did nothing.
# Each handler is therefore re-bound into the subclass's own __dict__ here.
class ModifiedListener(ModifiedListener, sublime_plugin.EventListener):
	on_selection_modified = ModifiedListener.on_selection_modified


class CloseListener(CloseListener, sublime_plugin.EventListener):
	on_pre_close = CloseListener.on_pre_close


class CphViewTesterCommand(CphViewTesterCommand, sublime_plugin.TextCommand):
	run = CphViewTesterCommand.run
	is_enabled = CphViewTesterCommand.is_enabled
	is_visible = CphViewTesterCommand.is_visible


class LayoutListener(LayoutListener, sublime_plugin.EventListener):
	on_activated = LayoutListener.on_activated
