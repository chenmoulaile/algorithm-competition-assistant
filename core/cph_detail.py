"""Detail panel: CphDetailMixin (manager side) and CphDetailViewMixin (the detail
tab command).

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

from .cph_answers import _matching_answer, _primary_answer
from .cph_render import _kind_bg, _label_prefixed, _row_bg, _themed_verdict_text, _verdict_colors
from .cph_panel import _DETAIL_DIFF_LIMIT, _diff_with_cap

#: Outputs above this combined size compute their diff on a worker.
_DETAIL_ASYNC_BYTES = 512 * 1024

class CphDetailMixin(object):
	def jump_for(self, test):
		"""[path, line, label] when this test has a located runtime error.

		The detail view turns it into a clickable link (see core/cph_jump).
		"""
		path = getattr(test, 'crash_path', '') or ''
		line = getattr(test, 'crash_lineno', 0) or 0
		if not path or not line:
			return None
		return [path, line, '%s:%d' % (path, line)]
	def get_detail_view_name(self, i):
		return path.split(self.dbg_file)[1] + ' - test %d detail' % (i + 1)
	def _detail_source(self):
		return self.dbg_file or ''
	def _detail_view_belongs(self, view):
		"""True only for a detail tab opened for THIS source file.

		The tab name is '<basename> - test N detail', which is not unique:
		two run panels in one window (A.cpp and B.cpp, or two main.cpp files
		in different folders) produced identically named tabs, and the first
		match was reused/closed for the wrong file.
		"""
		return detail_view_matches(view, self._detail_source())
	def _mark_detail_view(self, view, i):
		tag_detail_view(view, self._detail_source(), i)
		try:
			view.settings().set('cph_detail_index', i)
		except Exception:
			pass
	@staticmethod
	def _clean_output(s):
		"""Normalize a program output for display: kill lone \r characters
		(rendered as the mysterious '<0x0d>' in Sublime) and unify CRLF."""
		if not s:
			return ''
		return s.replace('\r\n', '\n').replace('\r', '')
	@staticmethod
	def _display_stdout(test):
		"""The exact bytes the actual card shows, counts and copies.

		An older build stored the run panel's trailing '\\n\\n' block padding
		in test.stdout, and __tests files persisted it. A session restored
		from such a file would still show 'N+2 lines' above N lines after an
		upgrade, so normalize here too: meta, body and copy payload must all
		describe the same string, whatever the on-disk value looks like.
		"""
		s = CphDetailMixin._clean_output(
			getattr(test, 'stdout', '') or '')
		return s.rstrip('\n')
	def _detail_diff_pair(self, test):
		"""(expected, stdout) exactly as the detail diff compares them."""
		stdout = self._display_stdout(test)
		float_tolerance = get_settings().get('float_tolerance', 0) or 0
		matched = _matching_answer(test, stdout, float_tolerance)
		expected = matched if matched is not None else _primary_answer(test)
		expected = self._clean_output(expected)
		return expected, stdout
	def _fill_detail_view(self, i, test, detail_view):
		"""Populate the detail view; large diffs run on a worker thread."""
		expected, stdout = self._detail_diff_pair(test)
		if len(expected) + len(stdout) <= _DETAIL_ASYNC_BYTES:
			detail_view.run_command('cph_test_detail_view',
									self.detail_view_args(i, test))
			return

		def compute():
			diff = None
			try:
				diff = _diff_with_cap(expected, stdout)
			except Exception:
				diff = None

			def apply():
				try:
					if detail_view.is_valid():
						detail_view.run_command(
							'cph_test_detail_view',
							self.detail_view_args(i, test, diff=diff))
				except Exception:
					pass
			try:
				sublime.set_timeout(apply, 0)
			except Exception:
				apply()
		thread = threading.Thread(target=compute)
		thread.daemon = True
		thread.start()
	def build_detail_content(self, i, test, marks=None):
		"""The detail text for one test.

		`marks`, when given, is filled with (line_index, kind) pairs so the view
		can colour the diff lines with regions: the buffer itself stays plain
		text, so the detail remains selectable and copyable and a paste out of it
		is exactly what is shown. kind is 'want' (the expected line), 'got' (the
		program's line) or 'head' (a section title; recorded for bookkeeping but
		deliberately not coloured - a blue slab behind every title read as
		noise, and the two colours that carry meaning here are the green/red
		diff pair).
		"""
		return self.build_detail(i, test, marks)[0]
	def build_detail(self, i, test, marks=None, diff=None):
		"""(text, blocks) for the detail of one test.

        `text` and `marks` are exactly what build_detail_content documents
        (this method IS that builder). `blocks` is the card layout the detail
        view turns into phantom card heads: one record per foldable section,
        in document order, naming the lines the block owns in `text` (its body
        + the blank spacer after it), a short card title, the "N lines / M
        bytes" meta chip and the raw payload its copy action copies. The
        subtask line and the file-IO line stay static (always visible, no
        card): each is one line that never needs hiding.
		"""
		# The page opens with THREE empty lines, one per phantom that hangs
		# above the text: the jump chip (line 1), the badge card (line 2), and
		# the first section's card (line 3). A LAYOUT_BLOCK phantom is drawn
		# below the line its region points at, so two phantoms that share a
		# line share a row - the header and the first card used to anchor on
		# the same newline and drew on top of each other. One line each is the
		# only bookkeeping that keeps them apart, and it costs one blank row
		# of page padding.
		lines = ['', '', '']
		blocks = []

		def begin_block(bid, title, meta='', copy=None, kind=''):
			rec = {'id': bid, 'title': title, 'meta': meta, 'copy': copy,
			       'kind': kind, 'start': len(lines), 'count': 0}
			blocks.append(rec)
			return rec

		def add_body(text):
			# One entry per PHYSICAL line. A section body is a whole output,
			# newlines and all: appending it as one entry made `start` and
			# `count` count entries while the view, the fold and every mark
			# row count physical lines - so folding erased the wrong span and
			# the diff colours landed one line off on any real test.
			lines.extend((text or '').split('\n'))

		def end_block(rec):
			# The blank line every section appends is a SPACER, not body, and
			# it survives folding. A block's card hangs from the line before
			# its first body line (see _card_phantom), so a block that erased
			# its spacer too left the NEXT block's first line exactly where
			# its own had been: both cards anchored on the same point, and
			# the host draws two LAYOUT_BLOCK phantoms at one point on top of
			# each other - the "cards land on the previous section once you
			# fold" report. Keeping the spacer gives every card its own line
			# to hang from; a folded block leaves one empty line between two
			# cards, which is also the gap the expanded layout has.
			count = len(lines) - rec['start']
			if count > 0 and lines[-1] == '':
				count -= 1
			rec['count'] = count

		# sample input, with its size: a pasted 20000-line sample and a two-
		# number sample are different problems to read, and the panel used to
		# show both as an unlabeled block.
		test_input = self._clean_output(test.test_string).rstrip('\n')
		in_bytes = len((test.test_string or '').encode('utf-8'))
		dbg_file = getattr(self, 'dbg_file', None)
		in_meta = '%d %s / %d %s' % (
			test_input.count('\n') + 1 if test_input else 0, t('detail_lines'),
			in_bytes, t('detail_bytes'))
		rec = begin_block('input', t('input'), in_meta, test.test_string or '')
		add_body(test_input if test_input.strip() else t('detail_empty'))
		lines.append('')
		end_block(rec)

		expected, stdout = self._detail_diff_pair(test)

		exp_meta = '%d %s / %d %s' % (
			expected.count('\n') + 1 if expected else 0, t('detail_lines'),
			len((expected or '').encode('utf-8')), t('detail_bytes'))
		# The tint follows the verdict when there is one: a checker (SPJ) or
		# float-tolerance AC is accepted even when its bytes differ from the
		# stored sample. Duck-typed test objects without a verdict keep the
		# old textual comparison (the detail unit tests rely on it).
		verdict_name = None
		if isinstance(getattr(test, 'verdict', None), dict):
			verdict_name = test.verdict.get('name')
		if verdict_name is not None:
			same = (verdict_name == 'AC')
		else:
			same = outputs_equal(expected, stdout)
		rec = begin_block('expected', t('expected_output'), exp_meta,
			self.detail_expected(test), kind='test-accept')
		add_body(expected.rstrip('\n') if expected.strip() else t('detail_empty'))
		lines.append('')
		end_block(rec)

		out_meta = '%d %s / %d %s' % (
			stdout.count('\n') + 1 if stdout else 0, t('detail_lines'),
			len(stdout.encode('utf-8')), t('detail_bytes'))
		rec = begin_block('actual', t('actual_output'), out_meta,
			stdout,
			kind=('test-accept' if same else 'test-decline'))
		add_body(stdout if stdout.strip() else t('detail_empty'))
		lines.append('')
		end_block(rec)

		self._detail_subtask_line(i, lines, marks)

		self._detail_diff_block(expected, stdout, same, begin_block,
							   end_block, lines, marks, diff=diff)

		if test.stderr and test.stderr.strip():
			rec = begin_block('stderr', t('error_output'), '',
				getattr(test, 'stderr', '') or '', kind='test-decline')
			add_body(self._clean_output(test.stderr).rstrip('\n'))
			lines.append('')
			end_block(rec)

		if test.message:
			rec = begin_block('message', t('message'), '',
				getattr(test, 'message', '') or '')
			add_body(test.message)
			lines.append('')
			end_block(rec)

		# A file-IO problem is judged from a file, and the most common reason a
		# detail like this one shows nothing is a freopen name that disagrees
		# with the statement. Name the channel every time.
		io_spec = get_problem_io(dbg_file)
		if (io_spec or {}).get('mode') == 'files':
			lines.append('[%s] %s -> %s' % (t('opt_io_files'),
				io_spec.get('input'), io_spec.get('output')))
			if marks is not None:
				marks.append((len(lines) - 1, 'head'))

		return '\n'.join(lines), blocks
	def _detail_subtask_line(self, i, lines, marks):
		"""Append the subtask score line (and its blank) when groups exist."""
		# Which subtask group this test point belongs to and what that group
		# scored: with groups configured, a single WA is only half the story.
		groups = subtask_parse(get_settings().get('subtasks'))
		if groups:
			tester = getattr(self, 'tester', None)
			verdicts = []
			for one in (tester.tests if tester else []):
				vd = getattr(one, 'verdict', None)
				verdicts.append(vd.get('name') if isinstance(vd, dict) else None)
			scored = subtask_evaluate(verdicts, groups)
			n = i + 1
			for group in (scored or {}).get('groups') or []:
				if group['from'] <= n <= group['to']:
					lines.append('%s %s: %d/%d (%s %d%%)' % (
						t('detail_subtask'), group['name'], group['score'],
						group['max'], t('detail_group_passed') if group['passed']
						else t('detail_group_failed'),
						int(round(100.0 * group['score'] / group['max']))
						if group['max'] else 0))
					if marks is not None:
						marks.append((len(lines) - 1, 'head'))
					lines.append('')
					break



	def _detail_diff_block(self, expected, stdout, same, begin_block,
						   end_block, lines, marks, diff=None):
		"""Append the diff section; split out of build_detail (sec 5.1)."""
		rec = begin_block('diff', t('diff'), t('diff_ignore_trailing'),
			kind=('test-accept' if same else 'test-decline'))
		if not expected.strip():
			lines.append(t('diff_no_expected'))
		else:
			# One past the display limit: enough to prove there is more and
			# to keep the "truncated" notice, without building every op of a
			# multi-megabyte mismatch.
			if diff is not None:
				ops, total = diff
			else:
				ops, total = _diff_with_cap(expected, stdout)
			if ops is None:
				lines.append(t('diff_all_match', n=total))
			elif same:
				# Accepted by the checker / float tolerance, yet the text does
				# not equal the sample: printing the red/green diff under a
				# green badge reads as "the page disagrees with itself".
				lines.append(t('diff_accepted_other'))
			else:
				lines.append(t('diff_lines_differ', n=len(ops), total=total))
				lines.append('')
				shown = ops[:_DETAIL_DIFF_LIMIT]
				for _kind, line_no, e, a in shown:
					lines.append('  Line %d:' % line_no)
					if marks is not None:
						marks.append((len(lines) - 1, 'head'))
					# Both sides of the pair are ALWAYS emitted (a '-' op shows
					# the actual side as (empty), a '+' op the expected side):
					# want and got therefore always exist, sit on adjacent
					# lines and are always highlighted as a green/red pair -
					# a lone green line with nothing red beside it reads as
					# "the colours are broken", not "this side has no line".
					lines.append('- %s: %s' % (t('expected_short'),
						e if e else t('detail_empty')))
					if marks is not None:
						marks.append((len(lines) - 1, 'want'))
					lines.append('+ %s: %s' % (t('actual_short'),
						a if a else t('detail_empty')))
					if marks is not None:
						marks.append((len(lines) - 1, 'got'))
				if len(ops) > len(shown):
					lines.append('')
					lines.append(t('diff_shown_truncated', shown=len(shown),
						n=len(ops)))
		lines.append('')
		end_block(rec)



	def get_detail_style(self):
		"""'view' (default): open a real, selectable detail view with
		highlighting. 'phantom': the original inline minihtml panel."""
		return get_settings().get('detail_style', 'view')
	def show_test_menu(self):
		"""Keyboard-only access to the test cards (competitive programmers
		rarely touch the mouse): pick a test, then pick an action."""
		tester = self.tester
		if tester is None or not tester.tests:
			sublime.status_message(t('no_tests'))
			return
		window = self.view.window()
		if window is None:
			return
		items = []
		for i in range(len(tester.tests)):
			test = tester.tests[i]
			name = test.verdict['name'] if test.verdict else '--'
			items.append(['%s %d   [%s]' % (t('test_label'), i + 1, name)])
		self._menu_tests = list(range(len(tester.tests)))

		def on_pick(idx):
			if idx < 0 or idx >= len(tester.tests):
				return
			self.show_test_action_menu(idx)

		window.show_quick_panel(items, on_pick)
	def show_test_action_menu(self, i):
		"""Action list for one test, mirroring its card buttons."""
		window = self.view.window()
		if window is None:
			return
		tester = self.tester
		if tester is None or i >= len(tester.tests):
			return
		options = [[t('run')], [t('detail')], [t('edit')],
				   [t('accept')], [t('decline')], [t('delete')]]

		def act(idx):
			if idx < 0:
				return
			event = {0: 'test-run', 1: 'test-detail', 2: 'test-edit'}.get(idx)
			if event:
				self.on_test_action(i, event)
			elif idx == 3:
				self.on_accdec_action(i, 'click-accept')
			elif idx == 4:
				self.on_accdec_action(i, 'click-decline')
			elif idx == 5:
				self.view.run_command('cph_test_manager',
									  {'action': 'delete_test', 'id': i})

		window.show_quick_panel(options, act)
	def show_test_detail(self, i):
		v = self.view
		tester = self.tester
		if tester is None or i >= len(tester.tests):
			return
		test = tester.tests[i]
		if test.verdict is None and test.runtime == '-' and not test.stdout:
			sublime.status_message(t('detail_no_result'))
			return

		if self.get_detail_style() == 'phantom':
			self.show_test_detail_phantom(i)
			return

		window = v.window()
		if window is None:
			return

		if test.fold and str(getattr(test, 'rtcode', '0')) != '0':
			# unfold so the detail matches what is visible in the run view
			self.toggle_fold(i)

		name = self.get_detail_view_name(i)
		detail_view = None
		for wv in window.views():
			if wv.name() == name and self._detail_view_belongs(wv):
				detail_view = wv
				break
		if detail_view is None:
			detail_view = window.new_file()
			window.set_view_index(detail_view, 1, 1)
			detail_view.set_name(name)
			detail_view.set_scratch(True)
			# Wrapping ON, for the card, not for the text: minihtml lays a
			# block phantom out at the viewport width only while wrapping is
			# enabled. With it off, every card shrank to the width of its own
			# chips - a small cluster floating in the middle of the page
			# instead of the full-width bar the run panel draws, which is the
			# one thing that made the detail page look unlike the run panel.
			# Long output lines now wrap; the run panel already does the same.
			detail_view.run_command('set_setting', {'setting': 'word_wrap', 'value': True})
			detail_view.run_command('set_setting', {'setting': 'fold_buttons', 'value': False})
		# The column is NOT widened for the page. v3.0.3 handed it
		# max_panel_width_ratio (half the window) before showing the page, and
		# that is exactly what the panel looked like afterwards: a slab of
		# background twice the width of every card row, and a column that
		# stayed there. The panel is sized by its cards (auto_fit_panel_width,
		# one row of chips) and the detail page lives in that same column; a
		# narrow column is the honest width, and the page wraps its text.
		# Deliberately NO custom syntax here: the detail stays plain text
		# (default syntax). Per user feedback the syntax-based coloring was
		# removed; the content format/layout is unchanged.
		#
		# `detail_rich` (default on) adds decoration that never touches the
		# buffer - regions for the diff lines, a phantom badge bar with two
		# copy buttons, and one foldable CARD per section ([Input] /
		# [Expected Output] / [Actual Output] / [Diff] / [Message] ...) styled
		# like the run panel's cards - so the copy/select behaviour the plain
		# view was chosen for is exactly preserved, and setting it to false
		# restores today's view with no colour, no bar and no cards.
		self._mark_detail_view(detail_view, i)
		self._fill_detail_view(i, test, detail_view)
		window.focus_view(detail_view)
	def detail_view_args(self, i, test, diff=None):
		"""Fill arguments for 'cph_test_detail_view', per detail_rich.

		Shared by the manual open and the after-verdict refresh, so a refresh
		keeps the full visual layer (it used to drop the marks, so the
		automatically refreshed detail came back uncoloured).
		"""
		rich = bool(get_settings().get('detail_rich', True))
		marks = [] if rich else None
		text, blocks = self.build_detail(i, test, marks, diff=diff)
		args = {'text': text, 'jump': self.jump_for(test),
		        'copy_actual': self._display_stdout(test),
		        'copy_expected': self.detail_expected(test)}
		if rich:
			args['marks'] = marks
			args['header'] = self.detail_header_html(i, test)
			args['blocks'] = blocks
		return args
	def detail_expected(self, test):
		"""The raw expected answer text, for the detail's copy button.

		When the run matched one of several accepted answers, copy that one;
		otherwise copy the stable primary (not an arbitrary set member).
		"""
		tolerance = get_settings().get('float_tolerance', 0) or 0
		matched = _matching_answer(test, getattr(test, 'stdout', '') or '',
								   tolerance)
		if matched is not None:
			return matched
		return _primary_answer(test)
	def detail_header_html(self, i, test):
		"""The run card's own row, on top of the detail page.

		Built from Highlight/test_detail_header.html, which is the run card's
		template (Highlight/test_config.html) with the actions it does not
		need: one .panel row of chips, the identity chip carrying the verdict
		badge, runtime and memory inside a .config chip. The old bar put bare
		<span>s between the chips, and minihtml draws bare text in the default
		proportional UI font - so "test 1" and the numbers came out a size
		larger than every chip around them and the row read as two designs
		glued together.

		The two copy buttons that used to sit here are gone. Every block card
		below carries a copy chip with the same payload, and the two long
		labels were what pushed this bar onto a second line in a panel-wide
		column - the one thing a card row must never do. What is left is the
		shape of a run card and fits on one row at the width the cards ask for.

		It is a phantom, not text: selecting or copying the detail still gives
		exactly the plain body, which is the property this view exists for.
		"""
		if is_classic():
			template = read_resource('Highlight/classic/test_detail_header.html')
		elif panel_theme() == 'rail':
			template = read_resource('Highlight/rail/test_detail_header.html')
		else:
			template = read_resource('Highlight/test_detail_header.html')
		name = test.verdict['name'] if test.verdict else 'UKE'
		# The card's own tint class. Read through getattr: the suite's
		# duck-typed detail object has no Test methods, and a header that
		# raises inside a phantom callback takes the whole page down.
		class_of = getattr(test, 'get_test_class', None)
		test_type = class_of() if callable(class_of) else ''
		# a Unicode NBSP survives esc() and still stops minihtml from wrapping
		# between the number and its unit (get_nice_memory's own comment);
		# _label_prefixed hands back an &nbsp; entity, which esc() would have
		# printed literally, so the entity becomes a real NBSP first.
		runtime_str = esc(_label_prefixed(
			test.get_nice_runtime(), 'time').replace('&nbsp;', '\u00a0'))
		memory_display = 'none'
		memory_str = ''
		if test.memory not in ('-', None):
			memory_display = 'inline'
			memory_str = esc(_label_prefixed(
				test.get_nice_memory(), 'memory').replace('&nbsp;', '\u00a0'))
		_hbg, _hfg = _verdict_colors(name)
		return template.format(
			test_type=test_type,
			verdict_class='verdict-' + name,
			verdict_short=esc(_themed_verdict_text(name)),
			verdict_bg=_hbg,
			verdict_fg=_hfg,
			row_bg=_row_bg(name),
			test_label=esc(t('test_label')),
			test_id=i + 1,
			runtime=runtime_str,
			memory_display=memory_display,
			memory=memory_str,
		)
	def show_test_detail_phantom(self, i):
		"""Original inline minihtml detail panel (detail_style = 'phantom')."""
		v = self.view
		tester = self.tester
		test = tester.tests[i]
		if test.fold:
			# unfold first so the detail panel shows below
			# the expanded input/output of this test
			self.toggle_fold(i)

		pt = self.get_tie_pos(i)
		pt += len(test.test_string) + len(tester.output_at(i)) + 1

		detail = test.get_detail(i, pt, self.on_test_action, self.view)

		if not hasattr(self, 'detail_phantoms'):
			self.detail_phantoms = [PhantomSet(v, 'test-detail-' + str(j)) for j in range(10)]
			self.detail_open = set()
		while len(self.detail_phantoms) <= i:
			self.detail_phantoms.append(PhantomSet(v, 'test-detail-' + str(len(self.detail_phantoms))))

		self.detail_phantoms[i].update([detail])
		self.detail_open.add(i)
	def close_stale_detail_views(self, from_index):
		"""Close THIS file's detail tabs whose test index shifted down."""
		window = self.view.window()
		if window is None:
			return
		for wv in window.views():
			if not self._detail_view_belongs(wv):
				continue
			m = re.search(r'- test (\d+) detail$', wv.name() or '')
			if m and int(m.group(1)) - 1 >= from_index:
				try:
					wv.close()
				except Exception:
					pass
	def close_test_detail(self, i):
		# close the inline phantom detail if one is open
		if hasattr(self, 'detail_open'):
			self.detail_open.discard(i)
		if hasattr(self, 'detail_phantoms') and i < len(self.detail_phantoms):
			self.detail_phantoms[i].update([])
		# close the detail view if one is open
		v = self.view
		window = v.window()
		if window is None:
			return
		name = self.get_detail_view_name(i)
		for wv in window.views():
			if wv.name() == name and self._detail_view_belongs(wv):
				wv.close()
				return


class CphDetailViewMixin(object):
	"""Fills the detail view with the (static) detail text of a test.
	A real view is used instead of a phantom so the text is selectable,
	comparable and copyable.

	Each section ([Input] / [Expected Output] / [Actual Output] / [Diff] /
	[Message] / [Error Output] / the facts block) also gets a phantom CARD
	head, built from the same classes and stylesheet as the run panel's test
	cards: title, fold/unfold and - where the block has content - a copy
	action. The card is decoration; the body below it stays real text in the
	view. Folding ERASES the block's lines from the buffer and unfolding
	writes them back (the run panel's toggle_fold approach), so the buffer
	is always plain detail text - what selecting/copying gives is what is on
	screen, and no byte is ever edited to fake a highlight width."""
	def __init__(self, view):
		self.view = view
		self.phantoms = PhantomSet(view, 'cph-detail-jump')
		self._copy_payload = ('', '')
		# card layout (installed by a fill that carries `blocks`)
		self._blocks = []      # [{'id','title','meta','copy','text','len','start','count'}]
		self._order = []       # ('static', char_len) / ('block', index), document order
		self._marks_full = []  # diff marks in the EXPANDED layout
		self._folded = set()   # ids currently folded (kept across refreshes)
		self._header_html = None
		self._jump_spec = None
	def run(self, edit, text='', jump=None, marks=None, header=None,
	        copy_actual='', copy_expected='', blocks=None, action=None,
	        block=None):
		if action == 'fold':
			self._run_fold(edit, block)
			return
		v = self.view
		v.set_scratch(True)
		v.set_read_only(False)
		v.replace(edit, Region(0, v.size()), text)
		self._copy_payload = (copy_actual or '', copy_expected or '')
		self._header_html = header
		self._jump_spec = jump
		self._marks_full = list(marks or [])
		if blocks:
			self._install_blocks(text, blocks)
			# Re-apply the folds the user already made (a refresh after a
			# re-run must not expand everything under their hands).
			for one in self._blocks:
				if one['id'] in self._folded:
					v.erase(edit, Region(self._block_point(one['idx']),
					                     self._block_point(one['idx']) + one['len']))
		else:
			self._blocks = []
			self._order = []
			self._folded = set()
		v.set_read_only(True)
		v.sel().clear()
		v.sel().add(Region(0))
		self._refresh_decoration()
	def _run_fold(self, edit, block_id):
		"""Fold/unfold one block: erase its lines / write them back."""
		one = self._block_by_id(block_id)
		if one is None:
			return
		v = self.view
		start = self._block_point(one['idx'])
		v.set_read_only(False)
		if one['id'] in self._folded:
			self._folded.discard(one['id'])
			v.insert(edit, start, one['text'])
		else:
			self._folded.add(one['id'])
			v.erase(edit, Region(start, start + one['len']))
		v.set_read_only(True)
		self._refresh_decoration()
	def _install_blocks(self, text, blocks):
		"""Compute each block's character span in the expanded text.

		Everything fold-related is plain arithmetic on stored lengths, so
		folding never needs to read the buffer back (a real PhantomSet is not
		the only Sublime API that exposes less than the tests' stand-ins).
		"""
		lines = text.split('\n')
		offsets = []
		off = 0
		for one_line in lines:
			offsets.append(off)
			off += len(one_line) + 1
		offsets.append(off)
		total = len(text)
		self._blocks = []
		self._order = []
		kept = set()
		pos_line = 0
		for idx, rec in enumerate(blocks):
			start = max(0, int(rec.get('start', 0)))
			count = max(0, int(rec.get('count', 0)))
			if start > len(lines):
				start = len(lines)
			if start + count > len(lines):
				count = max(0, len(lines) - start)
			char_start = min(total, offsets[start])
			char_end = min(total, offsets[start + count])
			one = {'id': str(rec.get('id', idx)), 'idx': idx,
			       'title': rec.get('title', ''), 'meta': rec.get('meta', ''),
			       'copy': rec.get('copy'), 'text': text[char_start:char_end],
			       'len': char_end - char_start,
			       'start': start, 'count': count}
			if start > pos_line and pos_line < len(offsets):
				self._order.append(('static', offsets[start] - offsets[pos_line]))
			self._order.append(('block', idx))
			self._blocks.append(one)
			kept.add(one['id'])
			pos_line = start + count
		if pos_line < len(lines) and pos_line < len(offsets):
			self._order.append(('static', total - offsets[pos_line]))
		# ids that vanished (the re-run lost that section) cannot stay folded
		self._folded &= kept
	def _block_by_id(self, block_id):
		for one in self._blocks:
			if one['id'] == block_id:
				return one
		return None
	def _block_point(self, idx):
		"""Current buffer point where block `idx` starts (0 when folded)."""
		pos = 0
		for entry in self._order:
			if entry[0] == 'static':
				pos += entry[1]
			else:
				other = self._blocks[entry[1]]
				if entry[1] == idx:
					return pos
				if other['id'] not in self._folded:
					pos += other['len']
		return pos
	def _visible_marks(self):
		"""Marks re-expressed for the CURRENT layout.

		A mark inside a folded block is dropped (its text is not on screen);
		every other mark shifts up by the lines hidden above it.
		"""
		if not self._blocks:
			return list(self._marks_full), None
		hidden = {}
		out = []
		for row, kind in self._marks_full:
			drop = False
			above = 0
			for one in self._blocks:
				folded = one['id'] in self._folded
				if one['start'] + one['count'] <= row:
					if folded:
						above += one['count']
				elif one['start'] <= row < one['start'] + one['count'] and folded:
					drop = True
			if drop:
				continue
			hidden_key = int(row)
			hidden[hidden_key] = above
			out.append((row, kind))
		return out, hidden
	def _refresh_decoration(self):
		"""Repaint cards, header, jump chip and marks for the current fold
		state. One PhantomSet update: its contents cannot be read back."""
		v = self.view
		style = get_test_styles(v)
		out = []
		header = self._header_phantom(self._header_html)
		if header is not None:
			out.append(header)
		jump = self._jump_phantom(self._jump_spec)
		if jump is not None:
			out.append(jump)
		for one in self._blocks:
			out.append(self._card_phantom(one, style))
		self.phantoms.update(out)
		marks, hidden = self._visible_marks()
		self.set_marks(marks, hidden_lines=hidden)
	def _card_phantom(self, one, style):
		"""The card head of one block, in the run panel's card shape.

		The -run panel's card (Highlight/test_config.html) is one .panel row of
		inline chips: an identity chip (.test), the action chips (.config), then
		the measured value inside a .config chip. This card is the same row -
		identity, copy, and the "N lines / M bytes" value in a .config chip -
		with the same colours the run card uses: the identity chip takes the
		section's verdict tint (expected green, actual/stderr/diff red when
		they disagree) and copy is the purple "detail" action.

		The identity chip IS the fold control (it links to {fold_href}); there
		is no separate fold chip. A second chip that did exactly what the title
		already did was one chip of width per card for nothing, and on a
		panel-wide column it was the chip that pushed the row over the edge.

		The anchor is the character BEFORE the block's first line, not its
		first character: Sublime draws a LAYOUT_BLOCK phantom BELOW the line
		its region points at, so anchoring on the first line put every card one
		line too low - and once the block was folded, the card drifted onto the
		previous section, which is the misalignment that was reported.
		"""
		v = self.view
		template = read_resource('Highlight/test_detail_card.html')
		# The size chip keeps its spaces unbreakable, like the run card's
		# "4&nbsp;MB": a chip that wraps in half reads as two chips.
		meta = esc(one['meta'] or '').replace(' ', '&nbsp;')
		content = template.format(
			title=esc(one['title'] or one['id']),
			test_type=one.get('kind') or '',
			kind_bg=_kind_bg(one.get('kind') or ''),
			meta=meta,
			meta_display='inline' if one['meta'] else 'none',
			fold_href='detail-fold-%s' % one['id'],
			copy_label=t('detail_copy'),
			copy_display='inline' if one['copy'] is not None else 'none',
			copy_href='detail-copy-%s' % one['id'],
		)
		content = style + content

		def onclick(event, cmd=self):
			return cmd.on_card_event(event)

		return Phantom(Region(max(0, self._block_point(one['idx']) - 1)), content,
		               sublime.LAYOUT_BLOCK, onclick)
	def on_card_event(self, event):
		"""Card clicks: fold/unfold (a buffer edit, so it re-enters this
		command through run_command to obtain an edit object) and copy."""
		v = self.view
		if event.startswith('detail-fold-'):
			v.run_command('cph_test_detail_view', {
				'action': 'fold', 'block': event[len('detail-fold-'):]})
			return True
		if event.startswith('detail-copy-'):
			one = self._block_by_id(event[len('detail-copy-'):])
			payload = (one['copy'] or '') if one else ''
			sublime.set_clipboard(payload)
			sublime.status_message('[Algorithm Competition Assistant] ' + t(
				'detail_copied', n=len(payload)))
			return True
		return False
	_DETAIL_SCOPES = {
		# Diff colours come from regions, not from a syntax definition: the
		# buffer stays plain text (selectable, copyable, and what you paste out
		# is what you saw), which is the reason a custom syntax was removed
		# here once before. Regions are decoration only and touch no bytes.
		'want': ('cph-detail-want', 'region.greenish'),
		'got': ('cph-detail-got', 'region.redish'),
	}
	#: Every kind is painted with TWO scopes. region.greenish / region.redish
	#: are what most schemes define, but a scheme that does not define them
	#: leaves the diff completely invisible - "I cannot see what is wrong" is
	#: exactly that - so the same regions are also drawn with markup.inserted
	#: / markup.deleted, which every colour scheme ships for diffs.
	_DETAIL_LAYERS = {
		'want': (('cph-detail-want', 'region.greenish'),
				 ('cph-detail-want-fb', 'markup.inserted')),
		'got': (('cph-detail-got', 'region.redish'),
				('cph-detail-got-fb', 'markup.deleted')),
	}
	def set_marks(self, marks, hidden_lines=None):
		"""Paint the diff pairs. `marks` are (line_index, kind) in the FULL
		(expanded) layout; `hidden_lines` is the count of lines currently
		folded away ABOVE a given mark (see _visible_marks: the detail view's
		blocks can be folded, and a mark must follow its text).

		Each want/got region spans the WHOLE line - from column 0 to the end
		of the line, trailing whitespace included. Width is never bought by
		editing buffer bytes: the pair reads as one green/red unit no matter
		how short the text on a line is, and an empty side (a '-'/'+' op)
		still gets its band because the region is kept even when the line is
		shorter than its partner.
		"""
		v = self.view
		bucket = {}
		for line, kind in (marks or []):
			bucket.setdefault(kind, []).append(line)
		for kind, layers in self._DETAIL_LAYERS.items():
			regions = []
			for line in bucket.get(kind, []):
				try:
					row = max(0, int(line))
					if hidden_lines:
						row = max(0, row - int(hidden_lines.get(int(line), 0)))
					# from the first column of the row to the end of that
					# line (the newline itself excluded, trailing spaces in)
					start = v.text_point(row, 0)
					end = v.line(start).end()
					if end >= start:
						regions.append(Region(start, end))
				except Exception:
					continue
			for key, scope in layers:
				if regions and scope:
					v.add_regions(key, regions, scope, '',
								  sublime.DRAW_NO_OUTLINE)
				else:
					v.erase_regions(key)
	def _jump_phantom(self, jump):
		"""The clickable 'jump to the source line' chip, or None.

		The detail view is a real (plain text) view, and a plain text view has
		no links - a phantom is the only way to make the location clickable.
		`jump` is [path, line, label] or None.
		"""
		v = self.view
		if not jump or not jump[0]:
			return None
		label = jump[2] if len(jump) > 2 else None
		html, targets = one_link(jump[0], jump[1], label=label)
		set_targets(v, targets)
		content = get_test_styles(v) + html

		def onclick(event):
			handle_jump_event(v, event)

		return Phantom(Region(0), content, sublime.LAYOUT_BLOCK, onclick)
	def _header_phantom(self, header):
		"""The badge card above the detail text, or None.

		Anchored on the SECOND line, not the first: the jump chip owns line 1
		and a LAYOUT_BLOCK phantom is drawn below the line its region points
		at, so a header on line 1 would share a row with the jump chip. The
		build reserves one empty line per phantom at the top of the page (see
		build_detail).

		Header and jump chip are assembled into ONE update() call: Sublime's
		PhantomSet has no public list of what it currently holds, so a method
		that read them back to insert one more would work in the unit tests
		(whose stand-in keeps a list) and raise AttributeError in the editor.
		"""
		v = self.view
		if not header:
			return None
		content = get_test_styles(v) + header

		def onclick(event, cmd=self):
			cmd.on_header_event(event)

		return Phantom(Region(1), content, sublime.LAYOUT_BLOCK, onclick)
	def on_header_event(self, event):
		v = self.view
		if event == 'detail-close':
			try:
				v.close()
			except Exception:
				pass
			return True
		if event in ('detail-copy-actual', 'detail-copy-expected'):
			payload = self._copy_payload[0] if event == 'detail-copy-actual' \
				else self._copy_payload[1]
			sublime.set_clipboard(payload or '')
			sublime.status_message('[Algorithm Competition Assistant] ' + t(
				'detail_copied', n=len(payload or '')))
			return True
		return handle_jump_event(v, event)
