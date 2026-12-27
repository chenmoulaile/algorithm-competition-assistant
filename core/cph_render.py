"""minihtml rendering helpers: verdict symbols/colours, chip labels, width estimates.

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

from .cph_answers import _primary_answer

def _large_sample_preview(value):
	"""Bound Minihtml payloads while keeping the full sample for the process.

	Very large test data belongs in the program's stdin, not in a giant
	phantom/detail HTML string. The user can still copy the full input/output
	from the existing copy commands or inspect the saved test file.
	"""
	if value is None:
		return ''
	text = str(value)
	try:
		limit = int(get_settings().get('large_sample_preview_chars', 65536) or 65536)
	except Exception:
		limit = 65536
	if limit <= 0 or len(text) <= limit:
		return text
	omitted = len(text) - limit
	return text[:limit] + '\n\n... [ACA preview truncated; %d more characters] ...' % omitted


def _count_text_units(s):
	"""Count ASCII vs wide (CJK / fullwidth) characters of a string."""
	ascii_n = 0
	wide_n = 0
	for ch in s:
		if ord(ch) > 0x2E7F:
			wide_n += 1
		else:
			ascii_n += 1
	return ascii_n, wide_n


def _card_row_segments(with_memory=False):
	"""Worst-case card row: 2-digit id, 6-digit runtime, optional memory."""
	segments = (
		' ' + t('test_label') + ' 88 ',
		' ' + t('edit') + ' ',
		' ' + t('run') + ' ',
		' ' + t('detail') + ' ',
		' 9999ms ',
	)
	if with_memory:
		segments += (' 888.88 MB ',)
	return segments


#: verdict code -> a symbol that survives greyscale / colour-blindness.
_VERDICT_SYMBOLS = {
	'AC': '\u2713',   # check mark
	'WA': '\u2717',   # ballot x
	'TLE': '\u25f7',  # clock quadrant
	'MLE': '\u25a4',  # square with horizontal fill
	'OLE': '\u25a5',  # square with vertical fill
	'RE': '\u26a0',   # warning sign
	'PE': '\u2260',   # not equal
	'CE': '\u2298',   # circled division slash
	'PC': '\u25d0',   # circle with left half black
	'SK': '\u2013',   # en dash
	'UKE': '?',
	'RF': '\u2298',
	'SE': '\u203c',   # double exclamation
	'RJ': '\u2717',
	'WT': '\u2026',
	'CP': '\u2026',
	'CPD': '\u2026',
	'JG': '\u2026',
	'JGD': '\u2026',
	'CMP': '\u2026',
}


#: Fixed character widths for the metric columns (see _pad_metric).
_RUNTIME_COL = 8


_MEMORY_COL = 10


def _verdict_symbol(name):
	"""A non-colour cue for a verdict, so the badge survives a greyscale
	filter and colour-blindness. The colour alone used to carry it: twenty
	verdicts shared six hues (TLE=CE=PC, MLE=OLE, WA=RF=SE=RJ).
	"""
	return _VERDICT_SYMBOLS.get(name, '')


#: verdict -> the hue its badge uses. Four families, not twenty hues: the
#: symbol and the code in the badge text carry the exact verdict, so colour is
#: never the only cue.
_VERDICT_HUE = {
	'AC': 'greenish',
	'WA': 'redish', 'RE': 'redish', 'RF': 'redish', 'SE': 'redish', 'RJ': 'redish',
	'TLE': 'yellowish', 'MLE': 'yellowish', 'OLE': 'yellowish',
	'CE': 'yellowish', 'PC': 'yellowish', 'PE': 'yellowish',
	'WT': 'bluish', 'CP': 'bluish', 'CPD': 'bluish', 'JG': 'bluish',
	'JGD': 'bluish', 'CMP': 'bluish',
}


def _verdict_colors(name):
	"""(background, text) for a verdict badge, as inline CSS.

	Inline rather than a class rule on purpose: class rules that matched an
	<a> element were dropped by minihtml in the field, silently, and the
	cards fell back to default link styling. Inline styles on the same
	anchors (the close button's colour, the display toggles) have always
	rendered.
	"""
	hue = _VERDICT_HUE.get(name)
	if panel_theme() == 'rail':
		# The rail theme puts ALL of its colour in one place: the row's left
		# rail, which uses this same value. The badge itself is text in that
		# hue with no fill, so nothing competes with the rail.
		if hue:
			return ('transparent', 'var(--%s)' % hue)
		return ('transparent', 'color(var(--foreground) alpha(0.55))')
	if hue:
		return ('color(var(--%s) alpha(0.30))' % hue, 'var(--%s)' % hue)
	return ('color(var(--foreground) alpha(0.18))',
			'color(var(--foreground) alpha(0.85))')


#: Verdicts that are not a failure: the row stays silent for these.
_QUIET_VERDICTS = ('AC', 'SK', 'UKE', 'WT', 'CP', 'CPD', 'JG', 'JGD', 'CMP')


def _row_bg(name):
	"""The row band: transparent while everything passes, red once something
	failed. A panel where every test passed should read as calm, and a single
	failure should be impossible to miss - which is the whole point of the
	new theme over the classic one, where passing and failing rows are tinted
	alike."""
	if panel_theme() == 'rail':
		# One barely-there fill so the rows read as cards; the rail, not the
		# fill, carries the verdict.
		return 'color(var(--foreground) alpha(0.05))'
	if name in _QUIET_VERDICTS:
		return 'transparent'
	return 'color(var(--redish) alpha(0.12))'


def _ellipsize(text, width):
	text = (text or '').replace('\t', ' ')
	if len(text) <= width:
		return text
	return text[:width - 1] + '\u2026'


def _first_diff_hint(test):
	"""'L2: 10 \u2260 11' for a wrong answer, '' otherwise.

	The first line where the program's answer differs from the expected one,
	shown on the card itself: a wrong answer is visible without opening the
	detail tab, which is the one thing the classic card makes you click for.
	"""
	name = test.verdict['name'] if test.verdict else ''
	if name not in ('WA', 'PE'):
		return ''
	try:
		expected = _primary_answer(test) or ''
		actual = getattr(test, 'stdout', '') or ''
	except Exception:
		return ''
	if not expected.strip() or not actual.strip():
		return ''
	e = expected.rstrip().split('\n')
	a = actual.rstrip().split('\n')
	for i in range(max(len(e), len(a))):
		el = e[i].rstrip() if i < len(e) else None
		al = a[i].rstrip() if i < len(a) else None
		if el == al:
			continue
		got = _ellipsize(al if al is not None else '(none)', 24)
		want = _ellipsize(el if el is not None else '(none)', 24)
		return 'L%d: %s \u2260 %s' % (i + 1, got, want)
	return ''


def _limits_for(view):
	"""(time_limit_ms, memory_limit_mb) for the file this panel belongs to."""
	tl = ml = None
	try:
		entry = get_problem_limits(view.file_name() or '') or {}
		tl = entry.get('time_limit_ms')
		ml = entry.get('memory_limit_mb')
	except Exception:
		pass
	if not tl or not ml:
		try:
			ext = os.path.splitext(view.file_name() or '')[1].lstrip('.').lower()
			for opt in (get_settings().get('run_settings') or []):
				if isinstance(opt, dict) and ext in (opt.get('extensions') or []):
					tl = tl or opt.get('time_limit_ms')
					ml = ml or opt.get('memory_limit_mb')
					break
		except Exception:
			pass
	return tl, ml


def _metric_color(value, limit):
	"""Quiet by default; yellow from 70% of the limit, red from 95%.

	A bare '1900ms' looks exactly like '200ms'; against the limit it is the
	difference between 'fine' and 'about to TLE'."""
	dim = 'color(var(--foreground) alpha(0.62))'
	try:
		v = float(value)
		l = float(limit)
	except (TypeError, ValueError):
		return dim
	if l <= 0 or v <= 0:
		return dim
	ratio = v / l
	if ratio >= 0.95:
		return 'var(--redish)'
	if ratio >= 0.70:
		return 'var(--yellowish)'
	return dim


def _kind_bg(kind):
	"""A detail section card is tinted only when its content differs from
	what was expected: a passing detail page stays quiet, and the block that
	disagrees is the one that carries colour."""
	return ('color(var(--redish) alpha(0.16))' if kind == 'test-decline'
			else 'transparent')


def _themed_verdict_text(name):
	"""The classic theme shows the bare code; the new one adds a symbol."""
	return name if is_classic() else _verdict_badge_text(name)


def _verdict_badge_text(name):
	"""'✓ AC' - symbol plus the code. The code is always there, so a font
	without the symbol degrades to the old badge instead of losing it."""
	symbol = _verdict_symbol(name)
	return ('%s %s' % (symbol, name)) if symbol else name


def _display_width(text):
	"""Rendered width in characters: an &nbsp; entity is one cell, not six."""
	return len(text.replace('&nbsp;', ' '))


def _pad_metric(value, width):
	"""Left-pad a measured value to a fixed character count with NBSP.

	minihtml has no width / min-width / flex / margin:auto, so a fixed-width
	column cannot be expressed in CSS. Padding the value itself in a
	monospace font is the only way to make the runtime and memory columns line
	up from card to card.
	"""
	if not value:
		return value
	pad = width - _display_width(value)
	if pad <= 0:
		return value
	return '&nbsp;' * pad + value


def _limit_reference(limit, unit):
	"""'/2000ms' - the number without its limit reads the same at 200ms and
	at 1900ms, so a run that is about to TLE looks identical to a fast one."""
	if not limit:
		return ''
	try:
		limit = int(limit)
	except (TypeError, ValueError):
		return ''
	if limit <= 0:
		return ''
	return '/%d%s' % (limit, unit)


def _label_prefixed(value, key):
	""""time: 2542ms" when the labels setting is on, the bare value otherwise.

	A real NBSP between the label and the value keeps minihtml from wrapping
	between them on a narrow panel (the reason the labels went away in the
	first place - the wrapped value landed on the row below). A real
	character rather than the &nbsp; entity also means the width estimator
	counts it as the one cell it occupies instead of six ASCII characters.
	"""
	if not get_settings().get('show_time_mem_labels', False):
		return value
	return t(key) + u':\u00a0' + value


def _row_font_metrics(view):
	"""(em, full_width_char) for the view's phantom font, both in DIP.

	minihtml phantoms inherit the view font, so em_width is the base unit for
	ASCII. A CJK character is about font_px wide - wider than one em at the
	default 10 pt - and counting it as such is what stops a Chinese card row
	from being measured too narrow (which, now that the panel also NARROWS to
	its measurement, would wrap a chip).

	Sublime's API reference says every coordinate/dimension API works in
	DIPs, and View.em_width() is documented as a DIP. The old code multiplied
	only the wide glyph and the CSS paddings by sublime.scale_factor(), then
	compared the result with a DIP viewport and fed it to set_layout(): on a
	125-200% display the estimate was inflated by that factor and the panel
	could never narrow to its cards.
	"""
	try:
		em = view.em_width()
	except Exception:
		em = 0
	if not em or em <= 0:
		return 0.0, 0.0
	font_pt = view.settings().get('font_size')
	if not font_pt:
		font_pt = sublime.load_settings('Preferences.sublime-settings').get('font_size', 10)
	font_px = font_pt * 4.0 / 3.0
	return em, font_px * 1.05


def _widest_row_px(view, rows, badge=False):
	"""Widest one-line chip row in `rows`, in DIP (0 when unmeasurable).

	`rows` holds tuples of segment strings, one tuple per row. `badge` adds
	the verdict badge the run panel's test cards carry; a row that has none
	(the compile chip, the 'next test' chip) must not be charged for it.
	"""
	em, wide_px = _row_font_metrics(view)
	if not em:
		return 0.0

	widest = 0.0
	for segments in rows:
		ascii_n = 0
		wide_n = 0
		for seg in segments:
			a, w = _count_text_units(seg)
			ascii_n += a
			wide_n += w
		ascii_n += 6  # single space between the inline <a> buttons

		width = ascii_n * em + wide_n * wide_px
		if badge:
			# verdict badge: 10px monospace bold, up to 3 chars + padding + margin
			width += 3 * 10 * 0.65 + 3 + 2
		# 1px padding around each of the ~6 buttons + block spacing (CSS px = DIP)
		width += 6 * 2 + 8
		widest = max(widest, width * 1.08)
	return widest


def estimate_card_width_px(view, with_memory=False, rows=None):
	"""
	Rough estimate of the rendered width (device px) of the widest row of a
	test config card, so the run panel can be widened until cards fit on a
	single line. minihtml phantoms inherit the view font, so the view's
	em_width is the base unit; the monospace assumption overestimates a
	little for proportional fonts, which is the safe direction here.

	`rows` carries the ACTUAL card rows (tuples of segment strings) when the
	caller has real cards to measure; the panel is then widened just enough
	for what is on it instead of for the worst case the panel could ever
	show (a 6-digit runtime and an 8-char memory chip on every card made the
	panel twice as wide as most problems ever need). Without it the old
	worst-case row is used, which stays the safe fallback.
	"""
	# The value carries its unit (ms / MB), so the card shows no "time:" /
	# "mem:" label unless the user turned the labels back on.
	if rows is None:
		row = list(_card_row_segments(with_memory))
		if get_settings().get('show_time_mem_labels', False):
			# segments end with the runtime and, when measured, the memory chip
			nbsp = u'\u00a0'
			if with_memory:
				row[-2] = ' ' + t('time') + ':' + nbsp + '9999ms '
				row[-1] = ' ' + t('memory') + ':' + nbsp + '888.88 MB '
			else:
				row[-1] = ' ' + t('time') + ':' + nbsp + '9999ms '
		rows = (tuple(row),)
	return _widest_row_px(view, rows, badge=True)


def estimate_panel_width_px(view, rows):
	"""Widest chip row the run panel itself has to lay out on one line.

	Same estimator as the cards, minus the verdict badge: this feeds a width
	that is applied in BOTH directions, so a row that does not carry a badge
	must not be charged for one (an inflated measurement would keep the panel
	from ever narrowing to what it actually shows).
	"""
	return _widest_row_px(view, rows, badge=False)
