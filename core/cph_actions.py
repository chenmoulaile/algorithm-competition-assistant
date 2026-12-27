"""CphActionsMixin: test editing actions (new/delete/swap, accept/decline,
answer edit, edit views).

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

from .cph_answers import _answers_after_edit, _ordered_answers, _primary_answer

class CphActionsMixin(object):
	def _find_edit_view(self, test_id, mode):
		"""Existing 'test N -edit/-answer' tab owned by this source view."""
		window = self.view.window()
		if window is None:
			return None
		# 1-based like the card and the edit tab's set_name; test_id itself
		# stays 0-based for the write-back in CphTestEditCommand.
		name = 'test %d %s' % (test_id + 1, '-edit' if mode == 'input' else '-answer')
		for wv in window.views():
			if (wv.name() or '') != name:
				continue
			if not wv.settings().get('cph_edit_view'):
				continue
			if wv.settings().get('cph_edit_source') == self.view.id():
				return wv
		return None
	def open_test_edit(self, i):
		v = self.view
		window = v.window()
		tester = self.tester
		test = tester.tests[i]
		# 'data' carries the answer the answer view opens with; the whole set
		# travels along so saving an unchanged buffer keeps its siblings.
		correct_answer = _primary_answer(test)
		all_answers = _ordered_answers(test)
		# Two separate tabs: input and expected answer. A dedicated answer
		# view replaces the old fragile "------ answer ------" separator
		# line which was easy to delete by accident.
		window.focus_group(1)
		# Reuse an already-open tab for this test instead of stacking a
		# second identical one (saving then edited the first match only).
		input_view = self._find_edit_view(i, 'input')
		if input_view is None:
			input_view = window.new_file()
		window.set_view_index(input_view, 1, 1)
		input_view.run_command('cph_test_edit', {
			'action': 'init',
			'mode': 'input',
			'test_id': i,
			'test': test.test_string,
			'source_view_id': v.id()
		})
		answer_view = self._find_edit_view(i, 'answer')
		if answer_view is None:
			answer_view = window.new_file()
		window.set_view_index(answer_view, 1, 1)
		answer_view.run_command('cph_test_edit', {
			'action': 'init',
			'mode': 'answer',
			'test_id': i,
			'test': '',
			'data': correct_answer,
			'all_answers': all_answers,
			'source_view_id': v.id()
		})
		window.focus_view(input_view)
	def test_index_at_cursor(self):
		"""Index of the test block the cursor currently sits in.

		Model based: the run view no longer writes 'Test N {' title lines
		(that marker was removed with the old syntax), so parsing the buffer
		always failed and every copy fell back to the last test.
		"""
		tester = self.tester
		if tester is None or not tester.tests:
			return None
		v = self.view
		pt = v.sel()[0].begin() if len(v.sel()) else 0
		best = None
		for i in range(len(tester.tests)):
			try:
				start = self.get_tie_pos(i)
			except Exception:
				continue
			if start <= pt:
				best = i
			else:
				break
		return best
	def copy_test_part(self, part='input'):
		"""Copy one part of the test under the cursor to the clipboard."""
		tester = self.tester
		if tester is None or not tester.tests:
			sublime.status_message(t('no_tests'))
			return

		idx = self.test_index_at_cursor()
		if idx is None or idx >= len(tester.tests):
			idx = len(tester.tests) - 1
		test = tester.tests[idx]

		if part == 'input':
			value = test.test_string
		elif part == 'expected':
			answers = sorted(test.correct_answers)
			value = answers[0] if answers else (test.expected_output or '')
		else:
			value = tester.output_at(idx) if idx < len(tester.prog_out) else ''

		value = (value or '').rstrip('\n')
		if not value.strip():
			sublime.status_message(t('nothing_to_copy'))
			return
		sublime.set_clipboard(value)
		sublime.status_message(t('copied_test_part', id=idx + 1))
	def on_accdec_action(self, i, event):
		v = self.view
		tester = self.tester
		if event == 'click-accept':
			tester.accept_out(i)
		elif event == 'click-decline':
			tester.decline_out(i)
		# The answer set changed for card i only - rebuild that card, not
		# every card on the panel (an N-sample run used to redraw N cards
		# per click at the end of the chain).
		self.update_configs(only_ids=(i,))
		self.memorize_tests()
	def set_test_input(self, test=None, id=None):
		v = self.view
		tester = self.tester
		# The edit tabs can outlive their test (it was deleted, or the run
		# panel was rebuilt): saving then used to raise IndexError and the
		# edit was silently dropped.
		if test is None or id is None or tester is None:
			return
		if not (0 <= id < len(tester.tests)):
			sublime.status_message(t('test_gone'))
			return
		unfold = False
		if not tester.tests[id].fold:
			self.toggle_fold(id)
			unfold = True

		# A whitespace-only buffer (the empty placeholder the panel starts
		# with) is not an input: keeping it as '\n' made an "empty sample"
		# that could never be told apart from a real one.
		tester.tests[id].test_string = test if test.strip() else ''

		if unfold:
			self.toggle_fold(id)

		self.memorize_tests()
	def set_correct_answer(self, data=None, id=None, answers=None,
						   original=None):
		"""Set the correct answer for a test. Re-judges existing output.

		`answers`/`original` come from the answer editor: saving an unchanged
		buffer keeps every other accepted answer (see `_answers_after_edit`).
		A manual "set answer" dialog passes neither and therefore replaces the
		set, which is what that command means.
		"""
		if id is None or data is None:
			return
		tester = self.tester
		if tester is None or not (0 <= id < len(tester.tests)):
			sublime.status_message(t('test_gone'))
			return
		test = tester.tests[id]
		# Read the CURRENT set, not the snapshot the editor opened with: an
		# accept clicked while the answer tab was open must survive an
		# unchanged save. `original` distinguishes "saved as opened" from a
		# real edit; an edit still replaces the set.
		test.correct_answers = _answers_after_edit(
			set(test.correct_answers or ()), original, data)
		answer = data.strip()
		test.set_expected_output(answer)

		# Re-judge with the new answer if this test already has output.
		# The measurements persisted on this test point (rtcode / runtime /
		# memory / capped) go through the single judge kernel: the old code
		# hard-coded rtcode=0 and passed no memory, so an MLE/RE/TLE looked
		# like AC after editing the answer.
		if id < len(tester.prog_out):
			out = tester.output_at(id).rstrip()
			if out:
				pm = tester.process_manager
				float_tolerance = get_settings().get('float_tolerance', 0) or 0
				try:
					rtcode = int(getattr(test, 'rtcode', 0) or 0)
				except (TypeError, ValueError):
					rtcode = 0
				try:
					runtime = int(test.runtime) if test.runtime not in ('-', None) else 0
				except (TypeError, ValueError):
					runtime = 0
				try:
					memory = float(test.memory) if test.memory not in ('-', None) else None
				except (TypeError, ValueError):
					memory = None
				verdict = judge_run(
					rtcode=rtcode,
					runtime=runtime,
					time_limit_ms=pm.get_time_limit_ms() if hasattr(pm, 'get_time_limit_ms') else None,
					memory_limit_mb=pm.get_memory_limit_mb() if hasattr(pm, 'get_memory_limit_mb') else None,
					stderr=test.stderr,
					stdout=out,
					expected_outputs=_ordered_answers(test) or [answer],
					memory_used_mb=memory,
					output_capped=bool(getattr(test, 'output_capped', False)),
					regard_pe_as_ac=bool(get_settings().get('regard_pe_as_ac', False)),
					float_tolerance=float_tolerance,
				)
				test.set_verdict(verdict)
				# The answer matches what the program printed -> the sample
				# is accepted, so collapse it exactly like an automatic AC
				# run does. Leaving it expanded showed an 'accept' button
				# for an answer that was already correct.
				if (verdict['name'] == 'AC'
						and test.is_correct_answer(out, float_tolerance)
						and not test.fold):
					self.toggle_fold(id)

		self.memorize_tests()
		# Re-render to update the display
		self.update_configs()
	def new_test(self, edit):
		v = self.view

		self.input_start = v.size()
		self.delta_input = v.size()
		self.output_start = v.size() + 1
		self.out_region_set = False

		v.add_regions('type', \
			[Region(v.size(), v.size())], *self.REGION_BEGIN_PROP)

		v.sel().clear()
		v.sel().add(Region(v.size()))

		self.tester.next_test(v.size() - 1, lambda: self.update_configs(update_last=True))
	def close_edit_views(self):
		"""Close leftover 'test N -edit' / 'test N -answer' edit views left
		behind by a previous session (e.g. the user clicked edit, did not
		save, then re-ran the program). Their save button would be dead
		anyway since the run view they point to has been rebuilt."""
		window = self.view.window()
		if window is None:
			return
		owner = self.view.id()
		stale = []
		for wv in window.views():
			# Identity by setting, never by the name alone: a sibling panel of
			# another problem (or a user's saved file called 'test 1 -edit')
			# must not be closed from here.
			try:
				if not wv.settings().get('cph_edit_view'):
					continue
				if wv.settings().get('cph_edit_source') != owner:
					continue
				if wv.is_dirty():
					# Unsaved typing: closing a scratch view throws it away.
					continue
			except Exception:
				continue
			stale.append(wv)
		for wv in stale:
			try:
				wv.close()
			except Exception:
				pass
	def clear_all(self):
		v = self.view
		v.run_command('cph_test_manager', {'action': 'erase_all'})
		v.sel().clear()
		v.sel().add(Region(v.size(), v.size()))
		for phs in self.test_phantoms:
			phs.update([])
		# "clear tests" also drops the compile chip: it belongs to the run that
		# was just erased, and a stale red "编译错误" over an empty panel reads
		# as if the empty panel itself had failed to compile.
		self.compile_phantom.update([])
		# ... and its text, or the width measurement keeps reserving room for
		# a chip nobody can see any more.
		self._compile_chip_text = ''
		if self.tester:
			v.erase_regions('type')
			for i in range(-1, self.tester.test_iter + 1):
				v.erase_regions(self.REGION_BEGIN_KEY % i)
				v.erase_regions(self.REGION_END_KEY % i)
	def delete_test(self, edit, id, commit=True):
		"""Remove one test. `commit=False` skips the persist + redraw so a
		batch delete can do both exactly once (delete_tests)."""
		v = self.view
		tester = self.tester
		if getattr(tester, 'proc_run', False) or getattr(
				tester, 'batch_active', False):
			# The verdicts/indices are still being produced; deleting a card
			# shifts them under the listener and the batch result assignment.
			sublime.status_message(t('stop_before_delete'))
			return
		if not tester.tests[id].fold:
			self.toggle_fold(id)

		k = tester.test_iter
		if tester.proc_run:
			k += 1
		iter = 0
		for i in range(k):
			if not tester.tests[i].fold:
				_beg_reg = v.get_regions(self.REGION_BEGIN_KEY % i)
				_end_reg = v.get_regions('test_end_%d' % i)

				v.erase_regions(self.REGION_BEGIN_KEY % i)
				v.erase_regions('test_end_%d' % i)

				v.add_regions(self.REGION_BEGIN_KEY % iter, \
				_beg_reg, *self.REGION_BEGIN_PROP)

				v.add_regions('test_end_%d' % iter, \
					_end_reg, *self.REGION_END_PROP)

			if i != id:
				iter += 1

		del tester.tests[id]
		if id < len(tester.prog_out):
			del tester.prog_out[id]
			del tester._prog_out_parts[id]
			del tester._prog_out_total[id]
			del tester._prog_out_part_bytes[id]
		# test_iter counts the tests already run: deleting one that was never
		# reached must not move the chain backwards (that made already-run
		# tests run a second time).
		if id < tester.test_iter:
			tester.test_iter -= 1
		self.close_test_detail(id)
		# Every detail tab is named '<file> - test N detail': after removing
		# one test all following ones shift down, so their open tabs would
		# keep a stale name and content.
		self.close_stale_detail_views(id)
		if commit:
			self.memorize_tests()
			self.update_configs()
	def delete_tests(self, edit):
		v = self.view
		tester = self.tester

		if tester.proc_run or getattr(tester, 'batch_active', False):
			sublime.status_message(t('stop_before_delete'))
			return

		k = len(tester.tests)

		to_del = []
		for i in range(k):
			begin = self.get_tie_pos(i)
			if i == k - 1:
				end = v.size()
			else:
				end = self.get_tie_pos(i + 1)
			r = Region(begin, end)
			for sel in v.sel():
				if sel.intersects(r):
					to_del.append(i)
					break

		sublime.status_message(t('deleted_tests', ids=', '.join(map(lambda x: str(x + 1), to_del))))
		# One erase + one renumber + ONE redraw for the whole selection; the
		# old loop re-ran the full card rebuild after every single deletion.
		for test in reversed(to_del):
			self.delete_test(edit, test, commit=False)
		self.memorize_tests()
		self.update_configs()
	def sync_read_only(self):
		view = self.view
		tester = self.tester

		err = True
		if tester and tester.proc_run and not getattr(
				tester, 'batch_active', False):
			err = False
			forb_before = self.delta_input
			forb_after = view.line(self.delta_input).b
			forbs = [Region(0, forb_before)]
			forbs.append(Region(forb_after, view.size() - 1))

			for forb in forbs:
				for sel in view.sel():
					if forb.intersects(sel):
						err = True

			delete_forb = False
			for sel in view.sel():
				if sel.a == self.delta_input or sel.begin() == 0:
					delete_forb = True
					break

			if view.settings().get('delete_forb') != delete_forb:
				view.settings().set('delete_forb', delete_forb)

		# ModifiedListener calls this on *every* caret move in the run panel.
		# set_read_only() is a real view update, so only touch it when the
		# value actually changes - otherwise every arrow key re-tags the
		# whole view.
		try:
			if view.is_read_only() != err:
				view.set_read_only(err)
		except Exception:
			view.set_read_only(err)
	def apply_edit_changes(self):
		v = self.view

		tests = []
		i = 0
		while self.get_begin_region(i):
			st = self.get_begin_region(i)[0].begin()
			if not self.get_begin_region(i + 1):
				end = v.size()
			else:
				end = self.get_begin_region(i + 1)[0].begin()
			tests.append(v.substr(Region(st, end)).strip() + '\n')
			i += 1

		self.tester.set_tests(tests)
		self.memorize_tests()
	def swap_tests(self, edit, dir=-1):
		tester = self.tester
		view = self.view
		if getattr(tester, 'proc_run', False) or getattr(
				tester, 'batch_active', False):
			sublime.status_message(t('process_already_running'))
			return
		selected = []
		unfold = []

		for i in range(len(tester.tests)):
			begin = self.get_tie_pos(i)
			end = self.get_tie_pos(i + 1)

			tester.tests[i].__sel = []

			for reg in view.sel():
				if reg.intersects(Region(begin, end)):
					selected.append(i)
					inter = reg.intersection(Region(begin, end))
					tester.tests[i].__sel.append(Region(inter.a - begin, inter.b - begin))
					break

		for i in range(len(tester.tests)):
			if not tester.tests[i].fold:
				tester.tests[i].__unfold = True
				self.toggle_fold(i)
			else:
				tester.tests[i].__unfold = False

		# prog_out can be shorter than tests (session-restored tests that this
		# session never ran): pad it so the parallel swap below cannot raise
		# IndexError.
		while len(tester.prog_out) < len(tester.tests):
			tester.prog_out.append('')
			tester._prog_out_parts.append([])
			tester._prog_out_total.append(0)
			tester._prog_out_part_bytes.append(0)
		if dir == 1:
			selected.reverse()
		for sel in selected:
			if 0 <= sel + dir < len(tester.tests):
				tester.tests[sel], tester.tests[sel + dir] = tester.tests[sel + dir], tester.tests[sel]
				tester.prog_out[sel], tester.prog_out[sel + dir] = tester.prog_out[sel + dir], tester.prog_out[sel]
				parts = tester._prog_out_parts
				parts[sel], parts[sel + dir] = parts[sel + dir], parts[sel]
				totals = tester._prog_out_total
				totals[sel], totals[sel + dir] = totals[sel + dir], totals[sel]
				_bts = tester._prog_out_part_bytes
				_bts[sel], _bts[sel + dir] = _bts[sel + dir], _bts[sel]

		for i in range(len(tester.tests)):
			if tester.tests[i].__unfold:
				self.toggle_fold(i)
		view.sel().clear()
		for i in range(len(tester.tests)):
			for x in tester.tests[i].__sel:
				begin = self.get_tie_pos(i)
				view.sel().add(Region(begin + x.a, begin + x.b))
		# The cards carry the verdict of the row they were drawn for, so
		# they must be re-rendered after the swap.
		self.update_configs()
	def get_begin_region(self, id):
		v = self.view
		return v.get_regions(self.REGION_BEGIN_KEY % id)
