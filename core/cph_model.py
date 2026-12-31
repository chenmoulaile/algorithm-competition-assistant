"""Test and Tester model classes for the run panel.

Moved verbatim out of test_manager.py (docs/REFACTOR_SPEC.md sec 5.1)."""

import sublime
import os
from sublime import Region, Phantom
from time import monotonic, sleep
import threading
from collections import OrderedDict

from ..Modules.ProcessManager import ProcessManager
from .cph_settings import get_settings, get_problem_io
from .cph_jump import esc
from .cph_checker import (config as checker_config,
							   executable as checker_executable,
							   judge as checker_judge)
from .cph_resources import read_resource
from .cph_text import utf8_len
from ..Highlight.test_interface import (get_test_styles, is_classic,
                                     panel_theme)
from .cph_verdict import get_verdict, get_verdict_by_name, outputs_equal
from .cph_i18n import t, t_message

from .cph_answers import _as_answer_list, _clean_newlines, _ordered_answers, _primary_answer
from .cph_compile import remember_compile, should_skip_compile
from .cph_render import (_first_diff_hint, _label_prefixed, _large_sample_preview,
                         _limits_for, _limit_reference, _metric_color, _row_bg,
                         _themed_verdict_text, _verdict_colors,
                         metric_cell_fields, identity_pad_html)
from .cph_panel import _INTERACTIVE_WAIT_LIMIT_S, _OUT_CHUNK, _TLE_KILL_GRACE_S, post_to_ui
from .cph_text import clamp_output_with_len, utf8_len

_ESCAPE_CACHE = OrderedDict()
_ESCAPE_CACHE_LIMIT = 64
_ESCAPE_CACHE_LOCK = threading.RLock()


def escape_html(s):
	"""Escape one preview/output string for minihtml, cached by content hash.

	Thread-safe (detail rendering and pump callbacks can overlap) and checks
	the original text on hit so a hash collision can never return wrong HTML.
	"""
	if not s:
		return ''
	key = (len(s), hash(s))
	with _ESCAPE_CACHE_LOCK:
		cached = _ESCAPE_CACHE.get(key)
		if cached is not None and cached[0] == s:
			_ESCAPE_CACHE.move_to_end(key)
			return cached[1]
	text = s.replace('\r\n', '\n').replace('\r', '')
	out = (text.replace('&', '&amp;')
		   .replace('<', '&lt;')
		   .replace('>', '&gt;')
		   .replace('\n', '<br>'))
	with _ESCAPE_CACHE_LOCK:
		_ESCAPE_CACHE[key] = (s, out)
		_ESCAPE_CACHE.move_to_end(key)
		while len(_ESCAPE_CACHE) > _ESCAPE_CACHE_LIMIT:
			_ESCAPE_CACHE.popitem(last=False)
	return out



class Test(object):
	def __init__(self, prop, start=None, end=None):
		super(Test, self).__init__()
		if type(prop) == str:
			self.test_string = _clean_newlines(prop)
			self.correct_answers = set()
			self.uncorrect_answers = set()
		else:
			# .get(): load_all_tests()/is_meaningful_test() accept a dict
			# without a 'test' key (an answer-only entry), and the missing
			# key used to abort the whole run with KeyError.
			self.test_string = _clean_newlines(str(prop.get('test') or ''))
			# Normalise exactly like add_correct_answer() (strip), or a
			# stored answer such as '3\n' never matched the program's '3'
			# in is_correct_answer() and the card kept offering accept.
			# str(... or ''): a hand-edited tests file can hold null or
			# a number, and .strip() on those raised AttributeError.
			self.correct_answers = set(
				str(_clean_newlines(x) or '').strip()
				for x in _as_answer_list(prop.get('correct_answers')))
			self.uncorrect_answers = set(
				str(_clean_newlines(x) or '').strip()
				for x in _as_answer_list(prop.get('uncorrect_answers')))

		self.start = start
		self.fold = True
		self.end = end
		self.runtime = '-'
		# Initialized here on purpose: update_configs() reads .rtcode when
		# expanding a card that was skipped by 're-run failed tests'
		# (uninitialized attribute -> AttributeError inside a phantom
		# callback).
		self.rtcode = '0'
		self.memory = '-'
		self.verdict = None
		self.verdict_name = None
		self.stdout = ''
		self.stderr = ''
		self.expected_output = ''
		self.message = ''
		# 'file:line' of a runtime error, when the program's own output
		# told us where it died (Python traceback / Java stack trace /
		# -fsanitize diagnostic).
		self.crash_line = ''
		# The same location split into its parts, so the detail view can
		# turn it into a clickable jump link (cph_jump).
		self.crash_path = ''
		self.crash_lineno = 0
		self.time_limit_ms = None
		self.memory_limit_mb = None
		# Output was truncated at max_output_bytes on this run: persisted so a
		# re-judge after editing the answer still knows it was capped.
		self.output_capped = False

		# Restore the last judge result so verdict badges and the
		# detail view survive a Sublime restart / session reload
		if type(prop) == dict:
			self.runtime = prop.get('runtime', '-')
			self.memory = prop.get('memory', '-')
			self.output_capped = bool(prop.get('output_capped', False))
			self.stdout = _clean_newlines(prop.get('stdout', '')).rstrip('\n')
			self.stderr = _clean_newlines(prop.get('stderr', ''))
			self.expected_output = _clean_newlines(prop.get('expected_output', ''))
			restored = get_verdict_by_name(prop.get('verdict'))
			if restored:
				self.verdict = restored
				self.verdict_name = restored['name']
			self.message = _clean_newlines(prop.get('message', ''))
			self.crash_line = prop.get('crash_line', '')
			self.crash_path = prop.get('crash_path', '')
			try:
				self.crash_lineno = int(prop.get('crash_lineno') or 0)
			except (TypeError, ValueError):
				self.crash_lineno = 0
			if prop.get('rtcode') is not None:
				# Restoring '0' for a saved RE re-showed accept/decline
				# on a card that never produced a usable answer.
				self.rtcode = str(prop.get('rtcode'))

	def add_correct_answer(self, answer):
		self.correct_answers.add(answer.lstrip().rstrip())

	def add_uncorrect_answer(self, answer):
		self.uncorrect_answers.add(answer.lstrip().rstrip())

	def remove_correct_answer(self, answer):
		answer = answer.lstrip().rstrip()
		if answer in self.correct_answers:
			self.correct_answers.remove(answer)

	def remove_uncorrect_answer(self, answer):
		answer = answer.lstrip().rstrip()
		if answer in self.uncorrect_answers:
			self.uncorrect_answers.remove(answer)

	def is_correct_answer(self, answer, float_tolerance=0):
		answer = answer.rstrip().lstrip()
		if answer in self.correct_answers:
			return True
		if answer in self.uncorrect_answers:
			return False
		# Use the SAME comparison the judge used to decide the verdict,
		# not a whitespace-stripped blob. _squash_ws treated "1 23" and
		# "12 3" as the same answer, so an output the judge had called WA
		# was mistaken for an already-accepted answer here and the card's
		# output got silently cleared on Stop. outputs_equal compares the
		# token sequence (whitespace-only differences still match), and
		# takes the float tolerance for the numeric problems that need it.
		for correct in self.correct_answers:
			if outputs_equal(answer, correct, float_tolerance):
				return True
		for wrong in self.uncorrect_answers:
			if outputs_equal(answer, wrong, float_tolerance):
				return False
		return None

	def append_string(self, s):
		self.test_string += s

	def set_tie_pos(self, pos):
		self.tie_pos = pos

	def set_cur_runtime(self, runtime):
		self.runtime = runtime

	def set_cur_rtcode(self, rtcode):
		self.rtcode = rtcode

	def set_verdict(self, verdict):
		self.verdict = verdict
		self.verdict_name = verdict['name'] if verdict else None

	def reset_run_state(self):
		"""Forget the previous run's result.

		Called when a fresh run starts: the verdicts loaded from the tests
		file are *last time's* results, and counting them again made the
		summary report 'N/N passed' for a run that had just failed, and
		kept green badges on tests this run never reached.
		"""
		self.verdict = None
		self.verdict_name = None
		self.runtime = '-'
		self.memory = '-'
		self.stdout = ''
		self.stderr = ''
		self.message = ''
		self.crash_line = ''
		self.crash_path = ''
		self.crash_lineno = 0
		self.rtcode = '0'

	def set_memory(self, memory):
		self.memory = memory

	def set_stdout(self, stdout):
		# The run panel's unfolded block needs two trailing newlines, but they
		# are buffer layout, not program output. Store only the program's own
		# bytes, or the detail card counts phantom lines that the body hides.
		self.stdout = stdout.rstrip('\n') if isinstance(stdout, str) else stdout

	def set_stderr(self, stderr):
		self.stderr = stderr

	def set_expected_output(self, expected):
		self.expected_output = expected

	def get_nice_runtime(self):
		runtime = self.runtime
		if runtime == '-' or runtime is None:
			return '-'
		try:
			runtime = int(runtime)
		except (ValueError, TypeError):
			return '-'
		if runtime < 5000:
			return '&nbsp;' * (2 - len(str(runtime))) + str(runtime) + 'ms'
		else:
			return str(runtime // 1000) + 's'

	def get_nice_memory(self):
		if self.memory == '-' or self.memory is None:
			return '-'
		try:
			memory = float(self.memory)
		except (ValueError, TypeError):
			return '-'
		# &nbsp; keeps "1 MB" on one line: minihtml breaks on a plain
		# space, and on a narrow panel the chip wrapped to "1" / "MB".
		if memory < 1024:
			return str(int(memory)) + '&nbsp;MB'
		else:
			return '%.2f&nbsp;GB' % (memory / 1024.0)

	def get_verdict_class(self):
		if not self.verdict:
			return 'verdict-UKE'
		return 'verdict-' + self.verdict['name']

	def get_test_class(self):
		# The CSS themes only define .test-accept / .test-decline (the
		# upstream FastOlympicCoding names). Emitting 'test-AC' /
		# 'test-wrong-answer' matched no rule, so every card silently lost
		# its green/red background tint.
		if not self.verdict:
			if str(getattr(self, 'rtcode', '0')) != '0':
				return 'test-decline'
			return ''
		name = self.verdict['name']
		if name == 'AC':
			return 'test-accept'
		if name == 'SK':
			# skipped is not a failure - keep the neutral card background
			return ''
		return 'test-decline'

	def _config_cache_signature(self, i, view, styles):
		"""Everything that changes the rendered run-card HTML (P0 8.4)."""
		settings = get_settings()
		try:
			answers = tuple(sorted(self.correct_answers))
		except Exception:
			answers = ()
		try:
			file_name = view.file_name() or ''
		except Exception:
			file_name = ''
		tl, ml = _limits_for(view)
		return (
			i, styles, file_name, tl, ml,
			settings.get('panel_style', 'full'),
			bool(settings.get('show_time_mem_labels', False)),
			is_classic(), panel_theme(),
			self.verdict.get('name') if isinstance(self.verdict, dict)
			else self.verdict,
			self.rtcode, self.runtime, self.memory,
			self.stdout, self.expected_output, answers,
			getattr(self, 'crash_path', '') or '',
			getattr(self, 'crash_lineno', 0) or 0,
			t('edit'), t('run'), t('detail'), t('test_label'),
		)
	def get_config(self, i, pt, _cb_act, _out, view, running=False):
		if not running:
			styles = get_test_styles(view)
			sig = self._config_cache_signature(i, view, styles)
			cached = getattr(self, '_config_cache', None)
			if cached is not None and cached[0] == sig:
				def onclick(event, cb=_cb_act, i=i):
					_cb_act(i, event)
				return Phantom(Region(pt), cached[1],
							   sublime.LAYOUT_BLOCK, onclick)
			# 卡片样式开关 (panel_style): "full" 保留彩色 verdict 徽章 +
			# 时间/内存/detail/jump 芯片; "classic" 是原插件 FastOlympicCoding
			# 那种只有 test / edit / run / time 的小卡片。这里只切换模板,
			# 判定/运行逻辑完全不动——隐藏徽章不等于禁用功能, 结果仍可在
			# detail 页 / 状态栏查到, 编辑运行点击照旧。两个模板用同样的
			# 占位符名, 下面的 format 传入多余 key 会被 str.format 忽略。
			# Literal paths on purpose: the suite pairs every .format() with
			# the read_resource() literal above it to prove no handed value is
			# dead, and a path built by a helper would hide the template.
			if get_settings().get('panel_style', 'full') == 'classic':
				content = read_resource('Highlight/test_config_classic.html')
			elif is_classic():
				content = read_resource('Highlight/classic/test_config.html')
			elif panel_theme() == 'rail':
				content = read_resource('Highlight/rail/test_config.html')
			else:
				content = read_resource('Highlight/test_config.html')

			verdict_class = self.get_verdict_class()
			# The raw name drives the logic below (the RE jump chip); the
			# badge TEXT may carry a symbol in the new theme, so comparing
			# the text against 'RE' would never match.
			verdict_name = self.verdict['name'] if self.verdict else 'UKE'
			verdict_short = _themed_verdict_text(verdict_name)
			test_type = self.get_test_class()

			memory_display = 'none'
			memory_str = '-'
			if self.memory != '-' and self.memory is not None:
				memory_display = 'inline'
				memory_str = _label_prefixed(self.get_nice_memory(), 'memory')

			# RE line right on the card: a clickable chip with the file:line
			# the gdb replay / diagnostic located, so the user sees WHERE
			# the program died without opening the detail tab first. Empty
			# for every other verdict and when no source line was found.
			rejump_display = 'none'
			rejump_label = ''
			rejump_title = ''
			if verdict_name == 'RE':
				_crash_path = getattr(self, 'crash_path', '') or ''
				_crash_lineno = getattr(self, 'crash_lineno', 0) or 0
				if _crash_path and _crash_lineno:
					rejump_display = 'inline'
					rejump_label = esc('↗ %s:%d' % (
						os.path.basename(_crash_path), _crash_lineno))
					rejump_title = esc(_crash_path)

			# stderr is deliberately NOT shown on the card any more: the
			# chip made every card with debug output too wide / too tall.
			# It stays in the detail view ('Error output' section).
			vbg, vfg = _verdict_colors(verdict_name)
			tl, ml = _limits_for(view)
			hint = _first_diff_hint(self)
			t_label = t('test_label')
			use_aligned = (not is_classic()) and get_settings().get('panel_style', 'full') != 'classic'
			rt_raw = _label_prefixed(self.get_nice_runtime(), 'time')
			mem_raw = (_label_prefixed(self.get_nice_memory(), 'memory')
					   if memory_display != 'none' else '')
			if use_aligned:
				# The problem limits live in the panel's top bar now; cards
				# only carry the measured values (frees two padded columns).
				cells = metric_cell_fields(rt_raw, mem_raw)
				rt_out, mem_out = cells['runtime'], cells['memory']
				tref_out, mref_out = cells['time_ref'], cells['memory_ref']
				id_pad = identity_pad_html(verdict_short, t_label, i + 1)
			else:
				rt_out, mem_out = rt_raw, memory_str
				tref_out, mref_out, id_pad = '', '', ''
			content = content.format(
				test_id=i + 1,
				test_id_pad=id_pad,
				runtime=rt_out,
				time_ref=tref_out,
				verdict_class=verdict_class,
				verdict_short=verdict_short,
				verdict_bg=vbg,
				verdict_fg=vfg,
				row_bg=_row_bg(verdict_name),
				time_color=_metric_color(self.runtime, tl),
				mem_color=_metric_color(self.memory, ml),
				diff_display='inline' if hint else 'none',
				diff_hint=esc(hint),
				test_type=test_type,
				memory_display=memory_display,
				memory=mem_out,
				memory_ref=mref_out,
				rejump_display=rejump_display,
				rejump_label=rejump_label,
				rejump_title=rejump_title,
				edit_label=t('edit'),
				run_label=t('run'),
				detail_label=t('detail'),
				test_label=t_label,
			)
			content = styles + content
			self._config_cache = (sig, content)

			def onclick(event, cb=_cb_act, i=i):
				_cb_act(i, event)

			phantom = Phantom(Region(pt), content, sublime.LAYOUT_BLOCK, onclick)
			return phantom
		else:
			styles = get_test_styles(view)
			if panel_theme() == 'rail':
				content = read_resource('Highlight/rail/test_running.html')
			else:
				content = read_resource('Highlight/test_running.html')
			content = content.format(
				test_id=i + 1,
				stop_label=t('stop'),
				test_label=t('test_label'),
			)
			content = styles + content
			def onclick(event, cb=_cb_act, i=i):
				_cb_act(i, event)

			phantom = Phantom(Region(pt), content, sublime.LAYOUT_BLOCK, onclick)
			return phantom

	def get_accdec(self, i, pt, _cb_act, type, _view):
		styles = get_test_styles(_view)
		content = read_resource('Highlight/test_accdec.html')
		if type == 'accept':
			type_label = t('accept')
		else:
			type_label = t('decline')
		content = content.format(
			chip_fg=('var(--greenish)' if type == 'accept' else 'var(--redish)'),
			type=type,
			type_label=type_label,
		)
		content = styles + content

		def onclick(event, cb=_cb_act, i=i):
			_cb_act(i, event)

		phantom = Phantom(Region(pt), content, sublime.LAYOUT_BLOCK, onclick)
		return phantom

	def get_detail(self, i, pt, _cb_act, _view):
		styles = get_test_styles(_view)
		content = read_resource('Highlight/test_detail.html')

		verdict_short = _themed_verdict_text(
			self.verdict['name'] if self.verdict else 'UKE')
		verdict_class = self.get_verdict_class()

		memory_display = 'inline' if self.memory != '-' and self.memory is not None else 'none'
		memory_str = self.get_nice_memory() if memory_display == 'inline' else '-'

		stderr_display = 'block' if self.stderr else 'none'
		message_display = 'block' if self.message else 'none'

		# sample input section
		input_text = escape_html(_large_sample_preview(self.test_string))
		input_display = 'block' if input_text.strip() else 'none'

		# Show a single answer section: the accepted correct answer if any,
		# otherwise the expected output; hidden when neither exists.
		if self.correct_answers:
			expected_label = t('correct_answer')
			expected = escape_html(_large_sample_preview(_primary_answer(self)))
			expected_display = 'block'
		elif self.expected_output:
			expected_label = t('expected_output')
			expected = escape_html(_large_sample_preview(self.expected_output))
			expected_display = 'block'
		else:
			expected_label = t('expected_output')
			expected = ''
			expected_display = 'none'

		_dvbg, _dvfg = _verdict_colors(
			self.verdict['name'] if self.verdict else 'UKE')
		content = content.format(
			test_id=i + 1,
			verdict_short=verdict_short,
			verdict_class=verdict_class,
			verdict_bg=_dvbg,
			verdict_fg=_dvfg,
			runtime=self.get_nice_runtime(),
			memory_display=memory_display,
			memory=memory_str,
			input=input_text,
			input_display=input_display,
			input_label=t('input'),
			expected=expected,
			expected_label=expected_label,
			expected_display=expected_display,
			# A phantom renders one huge minihtml block: an 8 MB stdout
			# froze the detail page even though the sample sections were
			# already capped.
			stdout=escape_html(_large_sample_preview(self.stdout)),
			stderr=escape_html(_large_sample_preview(self.stderr)),
			stderr_display=stderr_display,
			message=escape_html(_large_sample_preview(self.message)),
			message_display=message_display,
			test_label=t('test_label'),
			actual_output_label=t('actual_output'),
			error_output_label=t('error_output'),
			message_label=t('message'),
		)
		content = styles + content

		def onclick(event, cb=_cb_act, i=i):
			_cb_act(i, event)

		phantom = Phantom(Region(pt), content, sublime.LAYOUT_BLOCK, onclick)
		return phantom

	def memorize(self):
		d = {'test': self.test_string}
		if self.correct_answers:
			d['correct_answers'] = list(self.correct_answers)
		if self.uncorrect_answers:
			d['uncorrect_answers'] = list(self.uncorrect_answers)
		if self.verdict:
			d['verdict'] = self.verdict['name']
			d['rtcode'] = self.rtcode
		if self.message:
			d['message'] = self.message
		if self.crash_line:
			d['crash_line'] = self.crash_line
		if self.crash_path:
			d['crash_path'] = self.crash_path
		if self.crash_lineno:
			d['crash_lineno'] = self.crash_lineno
		if self.runtime != '-':
			d['runtime'] = self.runtime
		if self.memory != '-':
			d['memory'] = self.memory
		if self.output_capped:
			d['output_capped'] = True
		if self.stdout:
			d['stdout'] = self.stdout
		if self.stderr:
			d['stderr'] = self.stderr
		if self.expected_output:
			d['expected_output'] = self.expected_output
		return d

	def __str__(self):
		return self.test_string


class Tester(object):
	def __init__(self, process_manager, \
		on_insert, on_out, on_stop, on_status_change, \
		sync_out=False, tests=None, epoch=None, run_failed=False):
		super(Tester, self).__init__()
		self.process_manager = process_manager
		self.sync_out = sync_out
		# A mutable default would be shared by every Tester that omitted
		# the argument; set_tests()/next_test() mutate this list in place.
		self.tests = tests if tests is not None else []
		self.test_iter = 0
		self.running_test = None
		self.running_new = None
		# Only re-run tests whose last verdict is not AC ('Run failed tests')
		self.run_failed = run_failed
		# Keep going even when a test fails ('Run all tests')
		self.run_all = False
		# Output size guard: huge output is truncated instead of being
		# accumulated in full (a runaway print would freeze the editor)
		self.output_truncated = False
		self.on_insert = on_insert
		self.on_out = on_out
		self.on_stop = on_stop
		self.proc_run = False
		self.prog_out = []
		# Unflushed output chunks per test, parallel to prog_out. The pump
		# thread appends here; only a fold (the 16 ms display flush, a
		# verdict delivery, a card rebuild) joins them into the str that
		# prog_out carries. `prog_out[n] += chunk` per chunk was O(n^2) in
		# the output size, and the display got one run_command dispatch
		# per chunk on top of it.
		self._prog_out_parts = []
		self._prog_out_total = []
		self._prog_out_part_bytes = []
		self._out_lock = threading.Lock()
		self._out_pending = []
		self._out_flush_scheduled = False
		# Keep prog_out exactly as long as tests. Session-restored tests
		# have no output yet, and get_tie_pos() / toggle_fold() index it
		# directly: a short list raised IndexError, which made "delete
		# test" (Ctrl+D and the test menu) fail silently for every test
		# this session had not run yet - typically an empty sample.
		while len(self.prog_out) < len(self.tests):
			self.prog_out.append('')
			self._prog_out_parts.append([])
			self._prog_out_total.append(0)
			self._prog_out_part_bytes.append(0)
		self.on_status_change = on_status_change
		# Epoch of this tester within the owning CphTestManagerCommand.
		# Stale listener threads of a killed process may still fire
		# __on_stop after a new Tester replaced this one; on_stop uses
		# the epoch to drop those outdated callbacks.
		self.epoch = epoch
		# Parallel / interactive batches: the pool owns the processes, so
		# the panel's serial manager cannot stop them. These fields make
		# the batch visible to the running-state machinery (Run again,
		# Ctrl+X, closing the panel) and let it be cancelled.
		self.batch_active = False
		self.batch_cancelled = False
		self._batch_cancel = None
		self._batch_managers = []
		self._batch_kills = []
		self._batch_lock = threading.Lock()
		# Set by the TLE watchdog when it kills the process for
		# exceeding the time limit, so on_stop can judge TLE
		self.tle_killed = False
		# Generation of the current run. Every insert_test() bumps it
		# and the listener / watchdog threads of the previous run stop
		# touching the state: a leftover watchdog used to observe the
		# *next* test still running with the old start_time and kill it
		# immediately, which was reported as a bogus TLE.
		self._active_gen = 0
		# The program's clock. It stays None while the plugin is still
		# waiting for the sample to be pasted into the panel, so neither
		# the displayed runtime nor the TLE watchdog counts the time the
		# user spends copying the sample from the statement.
		self._clock_start = None
		# True for a test that was just created interactively (its input
		# is not known yet).
		self.awaiting_input = False
		# True once the user fed a sample or the run began with a real
		# sample: a placeholder (fresh test, empty input) only gets the
		# waiting grace, the time limit is still always enforced.
		self._run_has_input = False
		if type(self.process_manager) != ProcessManager:
			self.process_manager.set_calls(self.__on_out, self.__on_stop, on_status_change)

	def note_activity(self):
		"""The program got input or produced output.

		The clock itself starts at spawn (insert_test), so the time limit is
		always enforced; this only records that the placeholder is no longer
		waiting for the user's paste, which removes the waiting grace the
		watchdog adds to a placeholder run.
		"""
		if self._clock_start is None:
			self._clock_start = monotonic()
		self._run_has_input = True

	def run_generation(self):
		"""The current run generation.

		Not used by the shipped code - it is how the regression suite can
		assert the guard that stops a killed thread from an older run from
		writing over the new one, without reaching into a private name.
		"""
		return self._active_gen

	def _judge_checker(self):
		"""Run the configured SPJ checker off the UI thread.

		Returns None when no checker is configured, else (verdict, message).
		Both the compile (first use) and the run used to happen inside the
		main-thread on_stop callback: a g++ compile or a slow checker froze
		the whole editor, up to checker_time_limit_ms per test point.
		"""
		try:
			pm = self.process_manager
			target = getattr(pm, 'file', None)
			cfg = checker_config(get_settings().get('run_settings'), target)
		except Exception as e:
			return (None, 'checker config: %s: %s'
					% (type(e).__name__, e))
		if not cfg:
			return None
		if getattr(self, 'tle_killed', False) or getattr(
				self.process_manager, 'terminated', False):
			# The checker judges complete output. A run the watchdog
			# killed (TLE) or the user stopped (SK) has none, and a real
			# judge never reaches the checker for such a solution either -
			# so do not compile and run it just to judge partial bytes.
			return (None, '')
		try:
			exe, error = checker_executable(cfg)
			if error:
				return (None, error)
			test = self.tests[self.running_test]
			answers = _ordered_answers(test)
			if not answers:
				answers = [getattr(test, 'expected_output', '') or '']
			result = checker_judge(cfg, exe, test.test_string,
								   self.prog_out[self.running_test].rstrip(),
								   answers[0])
			message = result.get('message') or ''
			if message:
				message = '%s %s' % (t_message(
					'checker_judged', verdict=result['verdict']), message)
			return (get_verdict(result['verdict']), message)
		except Exception as e:
			return (None, 'checker: %s: %s' % (type(e).__name__, e))

	def __on_stop(self, rtcode, runtime=-1, crash_line=None, gen=None):
		if gen is not None and gen != self._active_gen:
			# Thread of an older run (its process was replaced): its
			# result belongs to a test that no longer exists.
			return
		# The checker below can take seconds, and a new run / 'next test'
		# may start meanwhile: running_test then points at another test,
		# and this run's verdict would be written onto it. Pin both now.
		stopped_test = self.running_test
		stopped_gen = self._active_gen
		# The verdict is about to be made from prog_out: fold whatever the
		# pump still held in its parts list in first.
		self.fold_outputs(self.running_test)
		self.prog_out[self.running_test] = self.prog_out[self.running_test].rstrip()
		self.proc_run = False

		# CRITICAL: clear the ProcessManager's running marker. Without
		# this the next insert_test()/run() raises AssertionError
		# ('cant run process because is already running') and both the
		# manual 'next test' button and the automatic multi-sample
		# advance chain die after the first test.
		if type(self.process_manager) == ProcessManager:
			self.process_manager.is_run = False

		if self.running_new:
			self.test_iter += 1

		# The checker is compiled and judged here, on the pump thread:
		# this used to run inside the main-thread on_stop below, where a
		# slow checker blocked the editor for up to its 10s limit.
		# A run that never spawned has no output to check, and letting
		# the checker run would compile it just to reject an empty file.
		if getattr(self, '_spawn_failed', False):
			checker_result = (None, '')
		else:
			checker_result = self._judge_checker()

		# State above is updated inline; everything below touches views and
		# must run on the main thread. This callback arrives from the pump
		# thread, and building the verdict cards / phantoms off-thread is
		# what made the panel crash at random.
		def deliver(self=self, rtcode=rtcode, runtime=runtime,
					crash_line=crash_line, checker=checker_result,
					stopped_test=stopped_test, stopped_gen=stopped_gen):
			if stopped_gen != self._active_gen or \
					stopped_test != self.running_test:
				# A newer run took the panel while the checker ran.
				return
			if type(self.process_manager) == ProcessManager:
				self.on_status_change('STOPPED')
			# The verdict redraws the panel from prog_out on the main
			# thread: anything the pump queued for display but the 16 ms
			# coalescer had not inserted yet must be on screen and inside
			# prog_out BEFORE the judgement is drawn above it, or the
			# late flush inserted it after the rewrite - at whatever
			# delta_input the chain had moved to - and the text strayed
			# into the wrong card (or the top of the panel).
			self.flush_pending_out()
			self.on_stop(rtcode, runtime, crash_line=crash_line,
						 epoch=self.epoch, checker=checker)

		post_to_ui(deliver)

	def __on_out(self, s, gen=None):
		if gen is not None and gen != self._active_gen:
			return
		if not s:
			return
		n = self.running_test
		if s.strip():
			# The program is doing something: the run clock is running
			# even if it never reads the input we sent.
			self.note_activity()
		limit = get_settings().get('max_output_bytes', 0) or 0
		with self._out_lock:
			while n >= len(self._prog_out_parts):
				self._prog_out_parts.append([])
				self._prog_out_total.append(0)
			while len(self._prog_out_part_bytes) < len(self._prog_out_parts):
				self._prog_out_part_bytes.append(0)
			kept, kept_bytes = clamp_output_with_len(
				self._prog_out_total[n], s, limit)
			if kept:
				self._prog_out_parts[n].append(kept)
				self._prog_out_total[n] += kept_bytes
				self._prog_out_part_bytes[n] += kept_bytes
		if kept:
			self.post_out(kept)
		if len(kept) < len(s) and not self.output_truncated:
			# The cap is now reached. Keep draining the pipe so the program
			# is never blocked on a full pipe buffer, but say so instead of
			# silently showing a mysterious WA: a marker in the output plus
			# the detail view's message section.
			self.output_truncated = True
			# The marker inside the output stream follows the interface
			# language; the [Message] copy below follows message_language
			# (t_message) - they are different surfaces with different
			# settings.
			marker = '\n' + t('output_truncated_warn') + '\n'
			marker_bytes = utf8_len(marker)
			with self._out_lock:
				self._prog_out_parts[n].append(marker)
				self._prog_out_total[n] += marker_bytes
				self._prog_out_part_bytes[n] += marker_bytes
			self.tests[n].message = t_message('output_truncated_warn')
			self.post_out(marker)
			print('[Algorithm Competition Assistant] %s' % t('output_truncated_warn'))

	def post_out(self, text):
		"""Hand output to the main thread for display, coalesced.

		One dispatch per chunk tied the panel redraw count to the
		program's write() count - 8 MB of sync output meant millions of
		main-thread hops. Chunks queue here and ONE 16 ms timer folds
		them into a single dispatch; a burst therefore costs at most
		~60 redraws a second no matter how fast the program prints.
		"""
		self._out_pending.append(text)
		if not self._out_flush_scheduled:
			self._out_flush_scheduled = True
			post_to_ui(self._flush_out)

	def _flush_out(self):
		"""Main thread: one display insert for everything queued."""
		self._out_flush_scheduled = False
		if self._out_pending:
			batch = ''.join(self._out_pending)
			del self._out_pending[:]
			self.on_out(batch, epoch=self.epoch)

	def fold_outputs(self, n=None):
		"""Join the unflushed pump chunks into prog_out (any thread).

		Threads that own a run (the pump) and the main thread both call
		this; the lock keeps an append racing a join from corrupting the
		parts list. Cheap when there is nothing to fold, so callers do
		not need to check first. Only the newly flushed parts are measured:
		the whole accumulated output is never re-encoded here.
		"""
		with self._out_lock:
			indices = range(len(self._prog_out_parts)) if n is None else (n,)
			for i in indices:
				if i >= len(self._prog_out_parts) or i >= len(self.prog_out):
					continue
				parts = self._prog_out_parts[i]
				if not parts:
					continue
				part_bytes = 0
				for part in parts:
					part_bytes += utf8_len(part)
				while len(self._prog_out_part_bytes) <= i:
					self._prog_out_part_bytes.append(0)
				accounted = self._prog_out_part_bytes[i]
				if part_bytes != accounted:
					# Parts appended directly (tests / older writers) were not
					# counted in __on_out; fold them in without re-encoding the
					# already-folded prefix.
					self._prog_out_total[i] += part_bytes - accounted
				self._prog_out_part_bytes[i] = 0
				joined = self.prog_out[i] + ''.join(parts)
				del parts[:]
				# max_output_bytes counts UTF-8 BYTES; len() is characters, so
				# the incremental part_bytes accounting above keeps the budget
				# exact for CJK output too.
				self.prog_out[i] = joined
	def flush_pending_out(self):
		"""Main thread: display + fold everything still pending.

		Called before a verdict is delivered and before the cards are
		rebuilt: the output must be on screen and inside prog_out before
		the judgement drawn above it is made from it.
		"""
		self._out_flush_scheduled = False
		self._flush_out()
		self.fold_outputs()

	def _start_pump(self):
		"""Drain the running program on a private thread.

		Sublime shares one worker between every set_timeout_async callback
		in every plugin, and this pump blocks for the whole run, so running
		it there stalls auto-run-on-save and every other plugin for as long
		as the program takes.
		"""
		pump = threading.Thread(target=self.__process_listener)
		pump.daemon = True
		pump.start()

	def __process_listener(self):
		proc = self.process_manager
		# This thread belongs to one run only. insert_test() bumps the
		# generation; a stale thread must stop reading (the shared
		# ProcessManager object has been replaced by then, so it would
		# else consume the new program's output twice).
		gen = self._active_gen
		# Hard TLE: kill the process once it exceeds the time limit
		# (cph-ng style). The blocking stdout read below would never
		# unblock for silent infinite loops, hence the watchdog thread.
		limit_ms = None
		try:
			limit_ms = proc.get_time_limit_ms()
		except Exception:
			limit_ms = None
		watchdog = threading.Thread(
			target=self.__tle_watchdog,
			args=(gen, limit_ms)
		)
		watchdog.daemon = True
		watchdog.start()
		files_io = bool(getattr(proc, 'is_io_files', lambda: False)())
		try:
			while proc.is_stopped() is None:
				if gen != self._active_gen:
					return
				if self.sync_out:
					# 1024, not 1: read() returns as soon as ANY byte is
					# available, so a larger bfsize only cuts the number
					# of pump loops (per byte it also cost one decode and
					# one __on_out hop). Interactivity is unchanged.
					s = proc.read(bfsize=1024)
				else:
					s = proc.read(_OUT_CHUNK)
				# A file-IO run is answered in a file. Its stdout is debug
				# printing at best, and showing it as the program's answer
				# would judge the wrong thing - but the pipe is still drained
				# above, because a program whose stdout fills up blocks and
				# would then be reported as TLE.
				if not files_io:
					self.__on_out(s, gen)
				if not s:
					# EOF while the process still runs (freopen to a file,
					# fclose(stdout), a grandchild holding the pipe): read()
					# returns '' at once, so this loop spun a full core.
					# Wait for the process instead of polling the pipe.
					sleep(0.01)
			# Final drain. The process is gone so whatever is left is
			# already in the pipe, but a single bounded read would drop
			# everything past the first chunk: keep going until EOF.
			# In its own thread with a join timeout, because a grandchild
			# that inherited stdout can keep the pipe open after the
			# direct child exited - a plain read() would then block
			# forever, __on_stop would never run and the panel would stay
			# RUNNING (terminate() cannot kill an exited process).
			drain_failure = {}

			def _final_drain(files_io=files_io, gen=gen, failure=drain_failure):
				try:
					while True:
						s = proc.read(_OUT_CHUNK)
						if not s:
							break
						if not files_io:
							self.__on_out(s, gen)
				except Exception as e:
					failure['error'] = e

			try:
				drain_thread = threading.Thread(target=_final_drain)
				drain_thread.daemon = True
				drain_thread.start()
				drain_thread.join(timeout=2.0)
				if drain_thread.is_alive():
					# Whatever is still unread stays unread; say the
					# output may be incomplete instead of hanging.
					drain_failure.setdefault(
						'error', 'stdout stayed open after the process exited')
				if drain_failure:
					raise drain_failure['error']
			except Exception as e:
				# A failed final drain can leave the tail of the answer
				# unread, and a truncated output judged against a complete
				# one is a WA that does not exist. The truncation flag is the
				# honest thing to raise here - it already says "what you see
				# may not be all the program printed".
				print('[Algorithm Competition Assistant] final output drain '
				      'failed: %s' % e)
				if not self.output_truncated:
					self.output_truncated = True
					n = self.running_test
					self.tests[n].message = t_message('output_truncated_warn')
					self.post_out('\n' + t('output_truncated_warn') + '\n')
		except Exception as e:
			# Draining the output must never skip the memory-sampler stop
			# and on_stop below: an exception here used to leak a thread
			# polling a dead pid and leave the status stuck on RUNNING.
			print('[Algorithm Competition Assistant] output listener error: %s' % e)
		if files_io and gen == self._active_gen:
			# Read the answer back from the file the program wrote (or say
			# that it never created it - not the same thing at all).
			try:
				text, note = proc.collect_output()
			except Exception as e:
				print('[Algorithm Competition Assistant] file output not read: %s' % e)
				text, note = ('', '')
			if note:
				self.__on_out('\n' + note + '\n', gen)
			elif text:
				self.__on_out(text, gen)
		if gen != self._active_gen:
			return
		# Only the time the program was actually working with its input
		# counts: while the plugin was still waiting for the sample to
		# be pasted, the clock never started.
		start_time = self._clock_start
		# Stop at the exit the manager stamped, not here: the drain above
		# and the memory-sampler teardown are our work, and a judge never
		# bills them to the program. Without the stamp (a duck-typed
		# manager) fall back to now.
		end_time = getattr(proc, 'exit_time', None)
		if start_time is None:
			runtime = 0
		elif end_time is not None and end_time >= start_time:
			runtime = int((end_time - start_time) * 1000)
		else:
			# monotonic(): _clock_start is monotonic (note_activity /
			# _spawn_moment); mixing time() in here handed the fallback
			# a wall-vs-monotonic difference (~1.8e9 s) as the runtime.
			runtime = int((monotonic() - start_time) * 1000)
		# Freeze the peak memory reading before the process disappears
		try:
			if type(proc) == ProcessManager:
				proc.finish_memory_sampling()
		except Exception as e:
			# The card then shows "-" for memory, which the user reads as
			# "this platform cannot measure it" rather than "the sampler
			# failed this run". Name it in the console at least: an MLE that
			# was never measured must not look like a pass.
			print('[Algorithm Competition Assistant] memory sampling failed: %s' % e)
		self.__on_stop(proc.is_stopped(), runtime, gen=gen)

	def _watchdog_wait(self, proc, seconds):
		"""wait(timeout=...) rather than blind pipe polling; bounded slices.

		Slices are capped at 0.1s so user input arriving mid-wait (which removes
		the paste grace) or a generation change is noticed promptly. Duck-typed
		managers without wait_for_exit fall back to a short sleep + is_stopped().
		"""
		seconds = max(0.0, float(seconds))
		waiter = getattr(proc, 'wait_for_exit', None)
		if callable(waiter):
			try:
				return waiter(min(seconds, 0.1)) is not None
			except Exception:
				pass
		sleep(min(0.01, seconds))
		return proc.is_stopped() is not None

	@staticmethod
	def _watchdog_terminate(proc):
		try:
			proc.terminate()
		except Exception as e:
			print('[Algorithm Competition Assistant] TLE kill failed: %s' % e)

	def __tle_watchdog(self, gen, limit_ms):
		limit_s = (float(limit_ms) / 1000.0) if limit_ms else None
		proc = self.process_manager
		kill_since = None
		last_kill_try = 0.0
		kill_warned = False
		no_clock_warned = False
		while True:
			if gen != self._active_gen:
				return
			if proc.is_stopped() is not None:
				return
			now = monotonic()
			start_time = self._clock_start
			no_clock = start_time is None
			if no_clock and not no_clock_warned:
				no_clock_warned = True
				print('[Algorithm Competition Assistant] watchdog: missing clock '
					  'start for a live process, forcing TLE')
				sublime.status_message('[Algorithm Competition Assistant] '
									   + t('watchdog_no_clock'))
			# An unfed manual-paste placeholder gets the interactive waiting
			# ceiling (independent of the judge limit); once input is complete
			# (stdin closed) or pasted, the plain limit applies from spawn.
			effective = limit_s
			if not getattr(self, '_run_has_input', False):
				effective = _INTERACTIVE_WAIT_LIMIT_S if limit_s is None else max(
					limit_s, _INTERACTIVE_WAIT_LIMIT_S)
			overdue = (no_clock or (effective is not None and start_time is not None
					   and now - start_time >= effective + _TLE_KILL_GRACE_S))
			if overdue and kill_since is None:
				kill_since = now
				last_kill_try = now
				self.tle_killed = True
				self._watchdog_terminate(proc)
			elif kill_since is not None and proc.is_stopped() is None:
				# Never abandon a RUNNING panel after one failed kill: retry
				# within a bounded escalation window, then warn once.
				if now - last_kill_try >= 0.1 and now - kill_since < 0.4:
					last_kill_try = now
					self._watchdog_terminate(proc)
				if now - kill_since >= 0.4:
					if not kill_warned:
						kill_warned = True
						sublime.status_message('[Algorithm Competition Assistant] '
											   + t('process_kill_failed'))
					return
			remaining = 0.05
			if kill_since is None and effective is not None and start_time is not None:
				remaining = (effective + _TLE_KILL_GRACE_S) - (now - start_time)
			if self._watchdog_wait(proc, remaining):
				return

	def insert(self, s, call_on_insert=False):
		if getattr(self, 'batch_active', False):
			# The batch owns its per-case pipes; the serial manager has no
			# process, and running_test may still point at the old card.
			return
		n = self.running_test
		if self.proc_run:
			self.tests[n].append_string(s)
			self.process_manager.write(s)
			if s and s.strip():
				# The user just fed the program: from here on the clock
				# runs and the time limit is enforced.
				self.note_activity()
			if call_on_insert:
				self.on_insert(s, epoch=self.epoch)

	def _spawn_moment(self):
		"""When the current process came to life, as the manager saw it.

		The manager owns that timestamp because it is the one calling Popen;
		falling back to now() keeps a duck-typed process manager (the
		interactive and parallel stand-ins) working unchanged.
		"""
		stamp = getattr(self.process_manager, 'spawn_time', None)
		# monotonic(): must share ProcessManager.spawn_time's clock, the
		# runtime is (exit_time - this) and a mixed pair would wander
		# with wall-clock steps.
		return stamp if stamp is not None else monotonic()

	def insert_test(self, id=None):
		if id is None:
			id = self.test_iter
		tests = self.tests

		# Both callers reach this on a worker thread (the process spawn
		# and the stdin write below block, which is why they do not belong
		# on the main thread), so the two view touches are handed over.
		def set_running(self=self):
			if type(self.process_manager) == ProcessManager:
				self.on_status_change('RUNNING')

		post_to_ui(set_running)

		self.proc_run = True
		self.tle_killed = False
		self.output_truncated = False
		# New generation: listeners / watchdogs of the previous run stop
		# here, and this run's threads can be told apart from theirs.
		self._active_gen += 1
		# A test whose input is not known yet (freshly created with
		# Ctrl+Enter / 'next test') starts with the clock paused: the
		# user still has to paste the sample, and that wait must not
		# count as runtime or trip the TLE watchdog.
		input_text = tests[id].test_string
		# NOI / CSP-S style problems are judged from files: the program
		# itself opens add.in and writes add.out, so the sample has to exist
		# as a file it can find and the answer has to be read back from the
		# file it produces. Everything else keeps running over a pipe, with
		# no change to what a stdin problem does. The source file comes from
		# the manager this tester drives, not from the panel: a duck-typed
		# tester (the interactive path, the suite's fakes) has no dbg_file.
		io_spec = get_problem_io(getattr(self.process_manager, 'file', None))
		files_io = (io_spec or {}).get('mode') == 'files'
		if files_io and type(self.process_manager) == ProcessManager:
			self.process_manager.set_io_spec(io_spec, input_text)
		elif type(self.process_manager) == ProcessManager:
			self.process_manager.set_io_spec({'mode': 'stdin'})
		self._spawn_failed = False
		try:
			self.process_manager.run()
		except Exception as e:
			# The compile cache can say "source unchanged" while the
			# artifact is gone, and a custom run_cmd can be wrong. Letting
			# the exception escape killed the listener thread with the
			# panel stuck on RUNNING and no verdict; report it as a failed
			# run instead.
			detail = '%s: %s' % (type(e).__name__, e)
			print('[Algorithm Competition Assistant] could not start %s: %s'
			  % (getattr(self.process_manager, 'file', '?'), detail))
			self._spawn_failed = True
			self._clock_start = None
			self._run_has_input = False
			message = t_message('run_failed', error=detail)
			self.prog_out[self.running_test] = message + '\n'
			self.tests[self.running_test].message = message
			self.__on_stop(1, 0, gen=self._active_gen)
			return
		# The program's clock starts when the process came to life, never
		# before it: creating the child costs tens of milliseconds on
		# Windows and none of that is the program's doing. Feeding the
		# sample is included, because on a judge the program spends its
		# own time reading stdin.
		# A file-IO run has nothing to wait for: the sample was on disk
		# before the program started, so the clock starts now even for an
		# empty test point (the judge would have given it an empty file too).
		# The watchdog clock starts at spawn, ALWAYS. The old code left it
		# None while a placeholder was waiting for the sample to be pasted,
		# so the watchdog's "start_time is None" branch never fired and a
		# program blocked on cin with an empty sample point ran forever.
		# "Waiting for input" is now a pause applied in the watchdog (extra
		# grace), not a reason for the watchdog to stop working.
		self._clock_start = self._spawn_moment()
		# Input is complete whenever stdin is closed (even an empty file on a
		# 0-test source): only an explicitly manual-paste placeholder leaves
		# stdin open and gets the interactive waiting ceiling.
		awaiting = self.awaiting_input
		self._run_has_input = bool(files_io or not awaiting)

		def feed(text=input_text, files=files_io, awaiting=awaiting):
			try:
				if text:
					self.process_manager.write(text)
				# The stored sample is the whole input, so the program must
				# see EOF - exactly like on the judge. An EMPTY sample is
				# the placeholder waiting for the user to paste, so stdin
				# stays open only while awaiting input; a stored empty test
				# is a complete input and closes it.
				if files or (text and text.strip()) or not awaiting:
					self.process_manager.close_stdin()
			except Exception:
				pass

		# A large sample is fed on its own thread: write() blocks once the
		# OS pipe buffer is full, and this used to run BEFORE the pump and
		# the TLE watchdog even started - a program that never reads stdin
		# could hang the run forever with a configured time limit. Small
		# samples stay synchronous (they always fit in the buffer).
		if len(input_text or '') > 1024:
			feeder = threading.Thread(target=feed)
			feeder.daemon = True
			feeder.start()
		else:
			feed()
		post_to_ui(lambda: self.on_insert(input_text, epoch=self.epoch))

	def next_test(self, tie_pos, cb, manual=True):
		n = self.test_iter
		tests = self.tests
		prog_out = self.prog_out

		if getattr(self, 'batch_active', False):
			# A parallel/interactive batch is not this serial manager's
			# process; treating its idle PM as "stale" would start a
			# second run on the same panel and corrupt both.
			sublime.status_message(t('process_already_running'))
			return

		if self.proc_run:
			# Recover from a stale proc_run whose listener thread died
			# without calling __on_stop: if the process has really
			# exited, proceed instead of blocking 'next test' forever.
			pm = self.process_manager
			stale = (type(pm) == ProcessManager and pm.is_stopped() is not None)
			if stale:
				self.proc_run = False
				if type(pm) == ProcessManager:
					pm.is_run = False
			else:
				sublime.status_message(t('process_already_running'))
				return

		# Only a USER-INITIATED new blank test is a paste placeholder. An
		# automatic Run on a file with zero tests runs one complete empty
		# input (stdin closed) at the plain time limit instead of idling.
		self.awaiting_input = bool(manual and n >= len(tests))

		# Pad up to n: 'Run failed tests' can jump the iterator past
		# accepted tests, so a single append is not enough (it used to
		# raise IndexError on tests[n] / prog_out[i] and kill the whole
		# chain in both the listener thread and update_configs).
		while n >= len(tests):
			tests.append(Test(''))
		while n >= len(prog_out):
			prog_out.append('')
			self._prog_out_parts.append([])
			self._prog_out_total.append(0)
			self._prog_out_part_bytes.append(0)
		tests[n].set_tie_pos(tie_pos)
		self.running_test = n
		self.running_new = True

		def go(self=self, cb=cb):
			self.insert_test()
			if type(self.process_manager) == ProcessManager:
				self._start_pump()
			# The chain callback rebuilds the test cards - PhantomSets and
			# view settings - and this closure runs on a worker thread, so
			# the callback has to be handed over like everything else that
			# touches a view.
			post_to_ui(cb)

		sublime.set_timeout_async(go, 10)

	def run_test(self, id):
		if getattr(self, 'batch_active', False):
			sublime.status_message(t('process_already_running'))
			return
		# The test menu can run any test directly, before the chain ever
		# materialised it. prog_out starts empty, so self.prog_out[id]
		# raised IndexError and the run never started (status stuck at
		# COMPILING).
		while id >= len(self.prog_out):
			self.prog_out.append('')
			self._prog_out_parts.append([])
			self._prog_out_total.append(0)
			self._prog_out_part_bytes.append(0)
		# Compiling inside a phantom click callback froze the whole
		# editor for up to 30s; do it on the async worker instead and
		# reuse the compile cache when the sources are unchanged.
		process_manager = self.process_manager

		def compile_worker(self=self, process_manager=process_manager):
			try:
				if should_skip_compile(process_manager):
					cmp_data = (0, t('compile_cached'))
				else:
					cmp_data = process_manager.compile()
					if cmp_data is not None and cmp_data[0] == 0:
						remember_compile(process_manager)
			except Exception as e:
				cmp_data = (1, str(e))

			def start():
				if cmp_data is not None and cmp_data[0] != 0:
					# do not run a stale binary after a failed compile
					post_to_ui(lambda: self.on_status_change('STOPPED'))
					sublime.status_message(t('compile_error'))
					return
				self.running_test = id
				self.running_new = False
				# Re-running a test whose input is on file: the clock
				# starts with the process, no interactive wait.
				self.awaiting_input = False
				self.prog_out[id] = ''
				self._prog_out_parts[id] = []
				self._prog_out_total[id] = 0
				self._prog_out_part_bytes[id] = 0
				self.insert_test(id)
				if type(self.process_manager) == ProcessManager:
					self._start_pump()

			# Spawning the process and pushing the whole sample into its
			# stdin both block; on the main thread that was an editor
			# freeze for as long as the program took to read.
			sublime.set_timeout_async(start, 0)

		self.on_status_change('COMPILING')
		sublime.set_timeout_async(compile_worker, 10)

	def get_tests(self):
		return self.tests

	def set_tests(self, tests):
		self.tests.clear()
		for test in tests:
			self.tests.append(Test(test))
		# Same invariant as __init__: prog_out must be as long as tests,
		# or get_tie_pos()/toggle_fold() raise IndexError.
		while len(self.prog_out) < len(self.tests):
			self.prog_out.append('')
			self._prog_out_parts.append([])
			self._prog_out_total.append(0)
			self._prog_out_part_bytes.append(0)

	def output_at(self, i):
		"""Output of test i; '' when it was never materialised.

		The test menu can act on any test - including session-restored
		ones this session never ran - so indexing prog_out directly used
		to raise IndexError inside a Sublime callback (silently swallowed).
		"""
		if 0 <= i < len(self.prog_out):
			# Fold ONLY this test's parts: folding every part list on every
			# output_at() made an N-card panel walk do O(N^2) lock/loop work.
			self.fold_outputs(i)
			return self.prog_out[i]
		return ''

	def accept_out(self, nth):
		tests = self.tests
		if nth >= len(self.prog_out):
			return None
		out = self.output_at(nth).rstrip().lstrip()
		tests[nth].add_correct_answer(out)
		tests[nth].remove_uncorrect_answer(out)

	def decline_out(self, nth):
		tests = self.tests
		if nth >= len(self.prog_out):
			return None
		out = self.output_at(nth).rstrip().lstrip()
		tests[nth].remove_correct_answer(out)
		tests[nth].add_uncorrect_answer(out)

	def begin_batch(self, cancel):
		"""Mark a parallel/interactive pool as this tester's running work."""
		self.batch_active = True
		self.batch_cancelled = False
		self._batch_cancel = cancel
		with self._batch_lock:
			self._batch_managers = []
			self._batch_kills = []
		self.proc_run = True

	def add_batch_manager(self, manager):
		"""Track one per-case manager; kill it at once if already cancelled."""
		with self._batch_lock:
			stop_now = self.batch_cancelled
			if not stop_now:
				self._batch_managers.append(manager)
		if stop_now:
			try:
				manager.terminate()
			except Exception:
				pass

	def add_batch_kill(self, kill):
		"""Track an extra process (interactor) the pool created."""
		with self._batch_lock:
			stop_now = self.batch_cancelled
			if not stop_now:
				self._batch_kills.append(kill)
		if stop_now:
			try:
				kill()
			except Exception:
				pass

	def cancel_batch(self):
		"""Stop every process this batch owns; safe from the UI thread.

		The flag is set synchronously (workers stop at the next case) and
		the actual kills run on a daemon thread: a Windows taskkill /T can
		take seconds and must not block the editor.
		"""
		if not self.batch_active:
			return
		self.batch_cancelled = True
		self.proc_run = False
		cancel = self._batch_cancel
		if cancel is not None:
			cancel.set()
		with self._batch_lock:
			managers = list(self._batch_managers)
			kills = list(self._batch_kills)
			self._batch_managers = []
			self._batch_kills = []

		def _stop_all():
			for manager in managers:
				try:
					manager.terminate()
				except Exception:
					pass
			for kill in kills:
				try:
					kill()
				except Exception:
					pass

		thread = threading.Thread(target=_stop_all)
		thread.daemon = True
		thread.start()

	def finish_batch(self):
		"""The pool has returned: drop the running state and the kill list."""
		self.batch_active = False
		self.batch_cancelled = False
		self.proc_run = False
		self._batch_cancel = None
		with self._batch_lock:
			self._batch_managers = []
			self._batch_kills = []

	def terminate(self):
		self.process_manager.terminate()

	def terminate_async(self):
		"""Stop the program without blocking the caller.

		Every UI path that stops a run (closing the panel, re-running over
		a live process, the stop button) reaches this from the main thread,
		where the real kill would freeze the editor for up to 3 seconds.
		"""
		if self.batch_active:
			self.cancel_batch()
			return
		pm = self.process_manager
		if type(pm) == ProcessManager:
			pm.terminate_async()
		else:
			pm.terminate()
