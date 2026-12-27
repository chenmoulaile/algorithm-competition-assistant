"""CphViewTesterCommand, view listeners and _trim_run_views.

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



def _trim_run_views(window, keep=2, protect=None):
	"""Keep at most `keep` -run tabs once the panel column is folded away.

	Closing a -run view dispatches cph_test_manager 'close', which terminates
	that tab's process, so never trim a tab whose process is still alive, nor
	the tab the user is looking at. ST 4215 can segfault when a view in the
	second group is closed synchronously inside a window command, so defer
	each close through set_timeout - CloseListener uses the same trick.
	"""
	if window is None:
		return
	try:
		all_run = [rv for rv in window.views()
			   if rv.settings().get('cph_run_view')]
		trimmable = [rv for rv in all_run
			     if rv is not protect
			     and rv.get_status('process_status')
			     not in ('RUNNING', 'COMPILING')]
	except Exception:
		return
	excess = len(all_run) - keep
	if excess <= 0:
		return
	for rv in trimmable[:excess]:
		try:
			sublime.set_timeout(lambda rv=rv: rv.close(), 0)
		except Exception:
			pass


class ModifiedListener(object):
	def on_selection_modified(self, view):
		if view.settings().get('cph_run_view') and not view.settings().get('edit_mode'):
			view.run_command('cph_test_manager', { 'action': 'sync_read_only' })


class CloseListener(object):
	def on_pre_close(self, view):
		if view.settings().get('cph_run_view'):
			# Closing the panel stops the process it owns.
			view.run_command('cph_test_manager', {'action': 'close'})
			return

		if view.settings().get('cph_edit_view'):
			# An edit tab is paired with its source view; that side is
			# handled when the *source* file closes.
			return

		file_name = view.file_name()
		if not file_name:
			return
		window = view.window()
		if window is None:
			return

		# Closing xxx.cpp closes 'xxx.cpp -run' and every detail tab and
		# 'test N -edit' / '-answer' tab opened from it. Leaving them behind
		# meant the user had to close each one by hand, and a forgotten panel
		# keeps its process, its output and its own tab around. Identity is by
		# settings (shared with unload), never by the translated view name:
		# two main.cpp in different folders used to close each other's panel.
		owned = views_owned_by(window, file_name, view.id())
		# ST4215: closing another view from inside on_pre_close SIGSEGVs the
		# host when the layout has two groups and the panel sits in group 1.
		# Defer the whole batch out of the host's view-teardown frame.
		if owned:
			sublime.set_timeout(lambda: close_views(owned), 0)


class CphViewTesterCommand(object):
	def create_opd(self, clr_tests=False, sync_out=None,
				   time_limit_ms=None, memory_limit_mb=None,
				   run_all=False, run_failed=False, force_compile=False,
				   parallel=False):
		v = self.view
		if v.is_dirty():
			v.run_command('save')
		# Char-by-char output synchronisation is off by default: it made
		# prog_out += char an O(n^2) job and re-rendered the view once per
		# byte. Interactive programs can opt back in via the setting.
		if sync_out is None:
			sync_out = bool(get_settings().get('sync_output', False))

		# Reuse the limits received from Competitive Companion for this
		# problem so a later manual run does not lose them.
		if time_limit_ms is None and memory_limit_mb is None:
			try:
				entry = get_problem_limits(v.file_name())
				time_limit_ms = entry.get('time_limit_ms')
				memory_limit_mb = entry.get('memory_limit_mb')
			except Exception:
				pass

		file_name = v.file_name()
		if not file_name:
			sublime.status_message(t('save_file_first'))
			return
		scope_name = v.scope_name(v.sel()[0].begin()).rstrip()
		file_syntax = scope_name.split()[0]
		file_ext = path.splitext(file_name)[1][1:]
		if file_ext and not is_run_supported_ext(file_ext):
			sublime.status_message(t('unsupported_language', ext=file_ext))
			return

		window = v.window()

		if self.have_tied_dbg:
			# A panel view that was just closed can answer (0, -1) instead of
			# (-1, -1) on 4215, so the index slot - not the whole tuple - tells
			# alive from dead; window() is None covers the other teardowns.
			try:
				prop = window.get_view_index(self.tied_dbg)
			except Exception:
				prop = (-1, -1)
			if prop[1] == -1 or self.tied_dbg.window() is None:
				need_new = True
			else:
				need_new = False
		else:
			need_new = True

		if not need_new:
			dbg_view = self.tied_dbg
			create_new = False
		else:
			dbg_view = window.new_file()
			# Tag it from birth: close_opds()/views_owned_by identify a panel
			# by its source path, and the first panel used to stay untagged
			# until make_opd ran on it.
			tag_run_view(dbg_view, file_name)
			self.tied_dbg = dbg_view
			self.have_tied_dbg = True
			create_new = True
			if get_settings().get('close_sidebar'):
				# Window methods belong on the main thread: this used to be
				# scheduled on the async worker.
				try:
					sublime.set_timeout(lambda window=window: window.set_sidebar_visible(False), 50)
				except Exception:
					pass
			dbg_view.run_command('toggle_setting', {'setting': 'word_wrap'})

		if len(window.get_layout()['cols']) != 3 or window.get_layout()['cols'][1] >= 0.89:
			window.set_layout({
				'cols': [0, self.ruler_opd_panel, 1],
				'rows': [0, 1],
				'cells': [[0, 0, 1, 1], [1, 0, 2, 1]]
			})

		window.set_view_index(dbg_view, 1, 0)
		window.focus_view(v)
		window.focus_view(dbg_view)

		dbg_view.set_syntax_file('Packages/%s/TestSyntax.sublime-syntax' % package_name)
		dbg_view.set_name(os.path.split(v.file_name())[-1] + ' -run')
		dbg_view.run_command('set_setting', {'setting': 'fold_buttons', 'value': False})
		dbg_view.run_command('cph_test_manager', {
			'action': 'make_opd',
			'build_sys': file_syntax,
			'run_file': v.file_name(),
			'clr_tests': clr_tests,
			'sync_out': sync_out,
			'code_view_id': v.id(),
			'time_limit_ms': time_limit_ms,
			'memory_limit_mb': memory_limit_mb,
			'run_all': run_all,
			'run_failed': run_failed,
			'force_compile': force_compile,
			'parallel': parallel,
		})
	def is_enabled(self, action=None, **kwargs):
		"""Run only makes sense on a saved file with a configured language.

		Only 'make_opd' is gated: the panel commands (sync_opdebugs) are
		invoked from the -run scratch view, which has no file name.
		"""
		if action != 'make_opd':
			return True
		file_name = self.view.file_name()
		if not file_name:
			return False
		ext = path.splitext(file_name)[1][1:]
		return bool(ext) and is_run_supported_ext(ext)
	def is_visible(self, action=None, event=None, **kwargs):
		"""Context menu entry: only offered where Run can do something.

		A .sublime-menu item has no `context` key in Sublime Text; the command
		decides instead (Default's own `open_context_url` does the same).
		"""
		return context_menu_visible(self.view, event)
	def close_opds(self):
		"""Close the run view paired with THIS source file only.

		The old version closed every '-run' view in the window, so opening
		problem B destroyed problem A's panel together with its session
		state (multi-problem workflow). It also crashed on views whose
		name() is None.
		"""
		w = self.view.window()
		if w is None:
			return
		file_name = self.view.file_name()
		if not file_name:
			return
		# Full-path identity: another open main.cpp in a different folder has
		# a panel with the same name and must not be closed with this one.
		close_views(views_owned_by(w, file_name, self.view.id()))
	def run(self, edit, action=None, clr_tests=False, text=None, sync_out=None, \
			time_limit_ms=None, memory_limit_mb=None, \
			run_all=False, run_failed=False, force_compile=False, parallel=False):
		v = self.view
		# Per-view state: these used to be class attributes, so two windows
		# with a run panel shared (and clobbered) each other's view handles.
		if not hasattr(self, 'ruler_opd_panel'):
			self.ruler_opd_panel = 0.68
			self.have_tied_dbg = False
			self.tied_dbg = None

		if action == 'insert':
			v.insert(edit, v.sel()[0].begin(), text)
		elif action == 'make_opd':
			if v.settings().get('syntax') == 'Packages/%s/TestSyntax.sublime-syntax' % package_name:
				v.run_command('cph_test_manager', {
					'action': 'make_opd',
					'load_session': True,
					'clr_tests': clr_tests,
					'run_all': run_all,
					'run_failed': run_failed,
					'force_compile': force_compile,
					'parallel': parallel,
				})
			else:
				self.close_opds()
				self.create_opd(clr_tests=clr_tests, sync_out=sync_out,
								time_limit_ms=time_limit_ms,
								memory_limit_mb=memory_limit_mb,
								run_all=run_all, run_failed=run_failed,
								force_compile=force_compile,
								parallel=parallel)
		elif action == 'sync_opdebugs':
			w = v.window()
			layout = w.get_layout()

			if len(layout['cols']) == 3:
				if layout['cols'][1] != 1:
					self.ruler_opd_panel = min(layout['cols'][1], 0.93)
					layout['cols'][1] = 1
					w.set_layout(layout)
					_trim_run_views(w, protect=v)
				else:
					layout['cols'][1] = self.ruler_opd_panel
					w.set_layout(layout)


class LayoutListener(object):
	def __init__(self):
		super(LayoutListener, self).__init__()
	def on_activated(self, view):
		# Switching back to a run tab has to re-fit the panel: auto-fit is
		# otherwise only triggered by update_configs (a panel refresh), which
		# never fires on a plain tab switch or an external column drag.
		try:
			if view.settings().get('cph_run_view'):
				view.run_command('cph_test_manager', {'action': 'refit_panel'})
		except Exception:
			pass
