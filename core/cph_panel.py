"""Run panel state: main-thread hop, chain policy, status label, and CphPanelMixin
(card rendering, auto-fit, summary bar, compile bar).

Moved verbatim out of test_manager.py (docs/REFACTOR_SPEC.md sec 5.1)."""

import sublime
import os
from sublime import Region, Phantom, PhantomSet
from os import path

from .cph_settings import get_settings, get_problem_io
from .cph_jump import (
    diagnostics as parse_diagnostics,
    links_html,
    set_targets,
    handle_event as handle_jump_event,
)
from .cph_build_mode import (label as build_mode_label,
                             note_verdicts as build_mode_note_verdicts)
from .cph_views import views_owned_by
from .cph_calibrate import label as calibrate_label
from .cph_stats import record_run as stats_record_run
from .cph_stats import take_save_error as stats_take_save_error
from .cph_subtasks import (parse as subtask_parse,
								evaluate as subtask_evaluate,
								html as subtask_html)
from .cph_resources import read_resource
from ..Highlight.test_interface import get_test_styles, panel_theme, is_classic
from .cph_verdict import build_line_diff
from .cph_gdb_trace import names_source as _names_source_impl
from .cph_i18n import t

from .cph_render import (_label_prefixed, estimate_panel_width_px, _limits_for,
                         limits_summary, _pad_cell_plain)

#: Top-of-panel problem limits bar (modern/rail). Classic keeps its
#: byte-for-byte template, so it gets no bar and no per-card reference either.
def limits_bar_html(view):
	"""(html, plain_text) for the run panel's limits bar.

	The HTML fragment goes into compile.html's {limits} placeholder; the plain
	text feeds the panel width estimator (one unbreakable chip). Both are empty
	when the theme is classic or no limit is known.
	"""
	if is_classic():
		return '', ''
	tl, ml = _limits_for(view)
	text = limits_summary(tl, ml)
	if not text:
		return '', ''
	return '<span class="limits-bar">%s</span> ' % text, text


# ------------------------------------------------------ output pump plumbing
#: Bytes taken from the program's stdout per read. The pump must ask for a
#: bounded chunk: read() without a size blocks until EOF and hands back the
#: entire output as one string, which is how a silent-then-flood program got
#: past max_output_bytes and dumped megabytes into a view and the test store.
_OUT_CHUNK = 65536


def post_to_ui(fn):
	"""Run fn on the main thread.

	Sublime's view API is only safe there; the parallel path bounces for the
	same reason (see core/cph_parallel.py). Called from the main thread this
	just defers by one loop iteration, which keeps FIFO ordering.
	"""
	sublime.set_timeout(fn, 0)


#: How long past the limit the watchdog waits before killing. This only moves
#: the moment we *notice*, never how long a program is allowed to run: the
#: verdict is still made from the measured runtime against the plain limit, so
#: a run that finishes over the limit is still TLE and nothing here is more
#: generous than a judge. It saves the programs that would have finished inside
#: a judge's own slack, and matches core/cph_parallel.py's _GRACE_SECONDS.
_TLE_KILL_GRACE_S = 0.05


#: Ceiling for a run still waiting for the user to paste a sample (a fresh
#: placeholder test with no input yet). The run's clock starts at spawn, but
#: this grace is added while no input has arrived, so the plugin does not bill
#: the user's clipboard time against the program. It is a ceiling, not a pause:
#: a program that blocks on cin with an empty sample point is killed after
#: max(time_limit, this value) and judged TLE - it used to hang forever.
_INTERACTIVE_WAIT_LIMIT_S = 10.0


def chain_continues(verdict, stop_on_first=True, run_all=False,
					run_failed=False):
	"""Whether the sample chain should advance after this test point.

	"Failure" is a verdict, not a process exit code: a WA / PE / OLE run that
	was not killed still exits 0, so the old `rtcode == 0` test kept every
	remaining sample running under the default stop_on_first_failure.
	Extracted so the rule is testable without a live Sublime command.
	"""
	if not isinstance(verdict, dict):
		return bool((not stop_on_first) or run_all or run_failed)
	passed = verdict.get('type') == 'PASSED'
	# UKE means "nothing to judge against" (the sample has no stored answer),
	# not "the program failed": a set of input-only samples should still all
	# run. SK is a manual stop and must not chain into the next sample.
	unjudged = verdict.get('name') == 'UKE'
	return bool(passed or unjudged or (not stop_on_first)
				or run_all or run_failed)


def tle_advisory(runtime_ms, time_limit_ms):
	"""Fraction of the time limit used, when a passing run came too close.

	Returns None when there is nothing to say. A machine faster than the judge
	turns 1.95 s against a 2 s limit into an AC here and a TLE there, and the
	user cannot see that from a plain "AC 1950ms". This only warns - it never
	changes a verdict, because a local result must not be more generous than
	the judge's.
	"""
	if not runtime_ms or not time_limit_ms:
		return None
	try:
		ratio = float(runtime_ms) / float(time_limit_ms)
	except (TypeError, ValueError, ZeroDivisionError):
		return None
	if ratio >= 1.0 or ratio < 0.9:
		return None
	return ratio


#: Files already told "a WA in release mode may be hidden UB, try Debug".
#: One note per file per session - a wrong answer is normal, and a lecture on
#: every WA would be noise.
_WA_RELEASE_HINTED = set()


#: How many differing lines the detail view spells out. Every entry costs
#: three lines ("Line N:", expected, actual), and a diff can hold one entry
#: per line of output. At the default 8 MB max_output_bytes a single WA
#: produced 42 MB / 2.4 M lines of detail text (measured: 800k differing
#: lines -> 0.4 s to diff, 0.55 s to build, and then Sublime has to lay out
#: two million lines). The count line above still reports the true total, the
#: raw outputs right below are complete, and the run view shows the whole
#: output - so a cap here costs nothing but the wall of text.
_DETAIL_DIFF_LIMIT = 200


def _diff_with_cap(expected, stdout):
	"""build_line_diff with a display cap, safe across a partial upgrade.

	Package Control can briefly leave the NEW panel module running beside an
	OLD core/cph_verdict.py that has no ``max_ops``. Clicking detail used to
	raise TypeError there and the detail view never opened at all - the
	whole feature looked deleted. Falling back to the uncapped call keeps the
	page working; the cap is only a performance guard, not a verdict input.
	"""
	try:
		return build_line_diff(expected, stdout, max_ops=_DETAIL_DIFF_LIMIT + 1)
	except TypeError:
		return build_line_diff(expected, stdout)


def run_view_status_label(run_file, time_limit_ms, memory_limit_mb):
	"""Status-bar label for the run panel (language + limits).

	Module level on purpose: it is needed by CphTestManagerCommand (which
	draws the run view), and as a CphViewTesterCommand method it raised
	AttributeError right after the view was created - leaving an empty -run
	tab behind (v1.4.5 regression).
	"""
	try:
		ext = path.splitext(run_file or '')[1][1:]
		entry = None
		for x in (get_settings().get('run_settings') or []):
			if ext in (x.get('extensions') or []):
				entry = x
				break
		if not entry:
			return ''
		parts = [entry.get('name', 'run')]
		tl = time_limit_ms or entry.get('time_limit_ms')
		ml = memory_limit_mb or entry.get('memory_limit_mb')
		if tl:
			parts.append('TL %dms' % int(tl))
		if ml:
			parts.append('ML %dMB' % int(ml))
		mode = build_mode_label(run_file)
		if mode:
			parts.append(mode)
		# The machine calibration was measured since v2.2 and never shown
		# anywhere, so calibrating changed nothing the user could see. This is
		# display only: the verdict keeps using the plain limit.
		cal = calibrate_label(tl) if tl else ''
		if cal:
			parts.append(cal)
		# Which channel the answer comes from belongs next to the limits: a
		# problem whose statement says `add.in / add.out` and a panel judging
		# stdin output are two different runs, and the WA that follows looks
		# exactly like an algorithm bug.
		io_spec = get_problem_io(run_file)
		if (io_spec or {}).get('mode') == 'files':
			parts.append('%s %s->%s' % (t('opt_io_files'), io_spec.get('input'),
										io_spec.get('output')))
		return ' · '.join(parts)
	except Exception:
		return ''


def _replay_crash(pm, source_file, stdin_text, time_limit_ms):
	"""(file, line) from a gdb replay, or None. Never raises.

	One extra run of the binary under gdb turns "the program died somewhere
	in libstdc++" - or "it died and printed nothing" - into the user's own
	frame. It is skipped whenever the answer already exists, and any failure
	(no gdb, no binary, no symbols, a timeout) degrades to None so the
	caller keeps the verdict it already had.
	"""
	timeout = 5.0
	try:
		if time_limit_ms:
			timeout = min(5.0, max(2.0, float(time_limit_ms) / 1000.0))
	except (TypeError, ValueError):
		pass
	payload = b''
	if isinstance(stdin_text, str):
		payload = stdin_text.encode('utf-8', 'replace')
	try:
		return pm.locate_crash(source_file=source_file,
							   stdin_bytes=payload, timeout=timeout)
	except Exception:
		return None


def _names_source(location, source_file):
	"""True when `location` already points at the source under test.

	Decides whether the gdb replay is worth running: an abort whose own
	message named a libstdc++ header (``stl_vector.h:1263``) is real but not
	actionable, and the user's frame is what they have to fix.
	"""
	return _names_source_impl(location, source_file)


class CphPanelMixin(object):
	def insert_text(self, edit, text=None):
		v = self.view
		if not self.tester:
			return None
		if getattr(self.tester, 'batch_active', False):
			return None
		expected = v.line(self.delta_input).end()
		if len(v.sel()) > 1: return
		if v.sel()[0].a != expected or v.sel()[0].b != expected: return
		if text is None:
			if not self.tester.proc_run:
				return None
			to_shove = v.substr(Region(self.delta_input, v.sel()[0].b))
			v.insert(edit, v.sel()[0].b, '\n')
		else:
			to_shove = text
			v.insert(edit, v.sel()[0].b, to_shove + '\n')
		self.delta_input = v.sel()[0].b
		self.tester.insert(to_shove + '\n')
	def insert_cb(self, edit):
		v = self.view
		if not self.tester:
			return
		if getattr(self.tester, 'batch_active', False):
			return
		# Sublime prints "Unable to open clipboard" and returns '' when
		# another process holds the clipboard; just do nothing then.
		try:
			s = sublime.get_clipboard()
		except Exception:
			s = ''
		if not s:
			return
		# Insert the paste in one go. The old loop dispatched one command per
		# line, so pasting a 10k line sample meant 10k round trips through the
		# main thread (and 10k writes into the child's stdin).
		self.tester.insert(s, call_on_insert=True)
	def toggle_fold(self, i):
		v = self.view
		tester = self.tester

		_inp = self.tester.tests[i].test_string
		# output_at(): a test that was never run has no prog_out entry yet
		# (delete_test() calls this first, so a direct index crashed).
		_outp = self.tester.output_at(i)
		text = _inp + '\n' + _outp.rstrip() + '\n' + '\n'
		tie_pos = self.get_tie_pos(i)

		if tester.tests[i].fold:
			v.run_command('cph_test_manager', {
				'action': 'replace',
				'region': (tie_pos + 1, tie_pos + 1),
				'text': text
			})

			v.add_regions(self.REGION_BEGIN_KEY % i, \
				[Region(tie_pos + 1)], *self.REGION_BEGIN_PROP)

			v.add_regions('test_end_%d' % i, \
				[Region(tie_pos + len(_inp) + 2, tie_pos + len(_inp) + 2)], \
					*self.REGION_END_PROP)

			d = len(text)
			for j in range(i + 1, self.tester.test_iter):
				self.tester.tests[j].tie_pos += d

			tester.tests[i].fold = False
		else:
			v.run_command('cph_test_manager', {
				'action': 'replace',
				'region': (tie_pos + 1, tie_pos + 1 + len(text)),
				'text': ''
			})

			v.erase_regions(self.REGION_BEGIN_KEY % i)
			v.erase_regions('test_end_%d' % i)

			d = len(text)
			for j in range(i + 1, tester.test_iter):
				tester.tests[j].tie_pos -= d

			tester.tests[i].fold = True
			# an inline phantom detail would float detached after folding
			if self.get_detail_style() == 'phantom':
				self.close_test_detail(i)
		v.sel().clear()
		v.sel().add(Region(v.size()))
		self.update_configs()
	def update_summary_bar(self):
		"""Phantom at the end of the run view: whole-run summary.

		Saves scanning a long row of cards: '4/5 passed - first failure
		test 3 - total 1.24s'.
		"""
		v = self.view
		tester = self.tester
		try:
			if not get_settings().get('show_summary_bar', True) or tester is None \
					or not tester.tests or tester.proc_run:
				self.summary_phantom.update([])
				return

			passed = 0
			judged = 0
			first_fail = None
			total_ms = 0
			for i, test in enumerate(tester.tests):
				vd = getattr(test, 'verdict', None)
				name = vd.get('name') if isinstance(vd, dict) else None
				if not name or name in ('WT', 'CP', 'CPD', 'JG', 'JGD', 'CMP'):
					continue
				judged += 1
				if name == 'AC':
					passed += 1
				elif first_fail is None:
					first_fail = i + 1
				rt = getattr(test, 'runtime', None)
				if isinstance(rt, (int, float)):
					total_ms += rt

			if judged == 0:
				self.summary_phantom.update([])
				return

			parts = [t('summary_passed', passed=passed, total=judged)]
			if first_fail is not None:
				# The summary line is what a contestant reads mid-run, and the
				# failing test it names was plain text: the number you would
				# instinctively click did nothing, so the one piece of actionable
				# information on the panel had to be acted on by hand.
				parts.append('<a href="summary-detail">%s</a>'
							 % t('summary_first_fail', id=first_fail))
			parts.append(t('summary_total_time', time='%.2f' % (total_ms / 1000.0)))

			ok = passed == judged
			# No hardcoded hex and no opacity: minihtml ignores opacity, so the
			# secondary text rendered at full strength, and a fixed green/red
			# ignored the colour scheme entirely. Both now come from the
			# stylesheet, which resolves them against the theme.
			state_class = 'summary-pass' if ok else 'summary-fail'

			# Subtask groups (NOI style): a group scores only when every test
			# in it passed, so the plain pass count is not the whole story.
			groups = subtask_parse(get_settings().get('subtasks'))
			extra = ''
			if groups:
				verdicts = []
				for test in tester.tests:
					vd = getattr(test, 'verdict', None)
					verdicts.append(vd.get('name') if isinstance(vd, dict) else None)
				extra = ('<br>' + subtask_html(subtask_evaluate(verdicts, groups)))

			html = (
				'<div class="summary">'
				'<span class="%s">%s</span>'
				'<span class="summary-rest"> &nbsp;·&nbsp; %s</span>'
				'%s'
				'</div>'
			) % (state_class, parts[0], ' &nbsp;·&nbsp; '.join(parts[1:]), extra)
			# The phantom set had no navigation callback at all, which is why
			# the link above used to be decoration: a Phantom only receives
			# hrefs when one is given here.
			fail_index = (first_fail - 1) if first_fail is not None else None

			def on_summary(event, cb=self.on_test_action, i=fail_index):
				if event == 'summary-detail' and i is not None:
					cb(i, 'test-detail')

			self.summary_phantom.update([
				Phantom(Region(v.size(), v.size()), html, sublime.LAYOUT_BLOCK,
						on_summary if fail_index is not None else None)
			])
		except Exception as e:
			# The summary line going missing used to be silent, and it is the
			# one place that says "4/5 passed, first failure is test 3".
			print('[Algorithm Competition Assistant] summary bar failed: %s' % e)
	def record_stats(self):
		"""Append this run's verdicts to the local practice statistics.

		Called once per finished chain (and once per parallel batch), not per
		test: the stats count *runs*, and a run is a whole evaluation.
		"""
		try:
			tester = self.tester
			file_name = self.dbg_file
			if tester is None or not tester.tests or not file_name:
				return
			verdicts = []
			for test in tester.tests:
				verdict = getattr(test, 'verdict', None)
				if isinstance(verdict, dict) and verdict.get('name'):
					verdicts.append(verdict['name'])
			if verdicts:
				stats_record_run(file_name, verdicts)
				switched = build_mode_note_verdicts(file_name, verdicts)
				if switched == 'debug':
					sublime.status_message(
						'[Algorithm Competition Assistant] '
						+ t('build_mode_auto_debug'))
				elif switched == 'release':
					sublime.status_message(
						'[Algorithm Competition Assistant] '
						+ t('build_mode_auto_release'))
			# The store is best-effort, but silence is not: a read-only User
			# directory means the report quietly stays empty forever, and the
			# only trace used to be a console print nobody reads.
			problem = stats_take_save_error()
			if problem:
				sublime.status_message(t('stats_save_failed', error=problem))
		except Exception as e:
			print('[Algorithm Competition Assistant] stats: %s' % e)
	def get_next_title(self):
		v = self.view
		styles = get_test_styles(v)
		content = read_resource('Highlight/test_next.html')
		content = content.format(next_label=t('next_test'))
		content = styles + content

		def onclick(event, v=v):
			v.run_command('cph_test_manager', {
				'action': 'new_test'
			})

		phantom = Phantom(Region(self.view.size() - 1), content, sublime.LAYOUT_BLOCK, onclick)
		return phantom
	def _slot_layout_sig(self, tester, k):
		"""O(n) offsets and slot-presence flags without joining output strings.

		Each record unpacks as:
		(running, fold, has_acc, in_len, out_len, card_pt, accdec_pt).
		"""
		recs = []
		pt = 0
		for i in range(k):
			card = tester.tests[i]
			running = bool(tester.proc_run and i == tester.running_test)
			fold = bool(card.fold)
			in_len = len(card.test_string)
			out_len = len(tester.prog_out[i]) if i < len(tester.prog_out) else 0
			rt_zero = str(getattr(card, 'rtcode', '0')) == '0'
			has_acc = bool((not running) and (not fold) and rt_zero and out_len > 0)
			c_pt = pt
			if running:
				pt += in_len + out_len + 2
			elif not fold:
				pt += in_len + out_len + 1
			a_pt = pt
			if not fold:
				pt += 2
			recs.append((running, fold, has_acc, in_len, out_len, c_pt, a_pt))
		return (k, bool(tester.proc_run), tuple(recs))

	def _compute_slot_plan(self, tester, k, sig, want_next):
		"""Build slot -> (owner, kind), card_map and optional next-title slot."""
		slots = []
		card_map = {}
		for i, rec in enumerate(sig[2]):
			has_acc = rec[2]
			c_pt, a_pt = rec[5], rec[6]
			card_slot = len(slots)
			slots.append((i, 'card'))
			acc_slot = None
			if has_acc:
				acc_slot = len(slots)
				slots.append((i, 'acc'))
			card_map[i] = (card_slot, acc_slot, c_pt, a_pt)
		next_slot = None
		# Slot layout must be IDENTICAL for full and incremental updates:
		# next-title lives at its stable slot at the end whenever not running,
		# and only build_ids decides whether its content is redrawn now.
		if not sig[1]:
			next_slot = len(slots)
			slots.append((None, 'next'))
		return {'slots': slots, 'card_map': card_map, 'next_slot': next_slot}

	def _render_slot_entries(self, tester, plan, build_ids, float_tol):
		"""Render config/accept chips only for owners in `build_ids`."""
		out = {}
		card_map = plan['card_map']
		owners = sorted(o for o in build_ids
						if o is not None and 0 <= o < len(tester.tests))
		for owner in owners:
			card_slot, acc_slot, c_pt, a_pt = card_map[owner]
			card = tester.tests[owner]
			running = bool(tester.proc_run and owner == tester.running_test)
			out_text = tester.output_at(owner)
			out[card_slot] = card.get_config(
				owner, c_pt, self.on_test_action, out_text, self.view,
				running=running)
			if acc_slot is not None:
				acc_type = ('decline' if card.is_correct_answer(out_text, float_tol)
							else 'accept')
				out[acc_slot] = card.get_accdec(
					owner, a_pt, self.on_accdec_action, acc_type, self.view)
		if None in build_ids and plan['next_slot'] is not None:
			out[plan['next_slot']] = self.get_next_title()
		return out

	def update_configs(self, update_last=None, only_ids=None):
		"""Rebuild test cards, writing only the PhantomSets that must change.

		When `only_ids` / `update_last` touches cards whose slot positions are
		unchanged, only those cards are rendered and their PhantomSets updated.
		If an unrelated card's fold / accept-chip slot changed so slots shifted,
		every slot whose (owner, kind) changed is rewritten too, and removed
		slots are cleared - no stale neighbour card can remain on screen.
		"""
		v = self.view
		tester = self.tester
		if tester is None:
			return
		tester.flush_pending_out()
		float_tol = get_settings().get('float_tolerance', 0) or 0
		k = (tester.test_iter + 1) if tester.proc_run else tester.test_iter
		k = min(k, len(tester.tests))
		only = set(only_ids) if only_ids else ((k - 1,) if update_last else None)
		sig = self._slot_layout_sig(tester, k)
		cache_key = (id(v), id(tester), id(self.test_phantoms))
		cached = getattr(self, '_slot_plan_cache', None)
		plan = self._compute_slot_plan(tester, k, sig, want_next=(only is None))
		new_slots = plan['slots']
		phantoms = self.test_phantoms

		cache_hit = bool(cached and cached['key'] == cache_key)
		clear_slots = set()
		if only is None:
			build_ids = set(range(k))
			if plan['next_slot'] is not None:
				build_ids.add(None)
			clear_slots = set(range(len(new_slots), len(phantoms)))
		elif not phantoms and not cache_hit:
			# Fresh empty PhantomSet list: draw ONLY the requested cards.
			build_ids = set(only)
		elif cache_hit:
			build_ids = set(only)
			old_slots = cached['plan']['slots']
			max_slots = max(len(old_slots), len(new_slots))
			for slot_idx in range(max_slots):
				old_e = old_slots[slot_idx] if slot_idx < len(old_slots) else None
				new_e = new_slots[slot_idx] if slot_idx < len(new_slots) else None
				if old_e != new_e:
					if new_e is None:
						clear_slots.add(slot_idx)
					elif new_e[0] is None:
						build_ids.add(None)
					else:
						build_ids.add(new_e[0])
		else:
			# Cache lost while old phantoms may still be on screen: rewrite all.
			build_ids = set(range(k))
			if plan['next_slot'] is not None:
				build_ids.add(None)
			clear_slots = set(range(len(new_slots), len(phantoms)))

		entries = self._render_slot_entries(tester, plan, build_ids, float_tol)
		while len(phantoms) < len(new_slots):
			phantoms.append(PhantomSet(v, 'test-phantom-' + str(len(phantoms))))
		hide = v.settings().get('hide_phantoms')
		write_slots = set(range(len(new_slots))) if only is None else set(entries.keys())
		for slot_idx in sorted(write_slots):
			if 0 <= slot_idx < len(new_slots) and slot_idx < len(phantoms):
				content = entries.get(slot_idx)
				phantoms[slot_idx].update([content] if (content is not None and not hide) else [])
		for slot_idx in sorted(clear_slots):
			if 0 <= slot_idx < len(phantoms) and slot_idx not in write_slots:
				phantoms[slot_idx].update([])
		self._slot_plan_cache = {'key': cache_key, 'sig': sig, 'plan': plan}

		if not hide:
			self.schedule_auto_fit_panel_width()
		self.update_summary_bar()
	def schedule_auto_fit_panel_width(self, delay=150):
		"""Coalesce auto-fit requests into one pending measurement.

		update_configs() runs after every card edit, every fold/unfold and
		every output line, so calling sublime.set_timeout() directly queued a
		full measure + possible window.set_layout() per edit. With a burst of
		output that is dozens of relayouts a second - the stutter users
		noticed. One timer is kept at most, and a request that arrives while
		it is pending just marks the work dirty so the next run re-measures.
		"""
		if getattr(self, '_fit_scheduled', False):
			self._fit_dirty = True
			return
		self._fit_scheduled = True
		self._fit_dirty = False
		sublime.set_timeout(self._run_auto_fit_panel_width, delay)
	def _run_auto_fit_panel_width(self):
		self._fit_scheduled = False
		try:
			self.auto_fit_panel_width()
		finally:
			if getattr(self, '_fit_dirty', False):
				self._fit_dirty = False
				self.schedule_auto_fit_panel_width()
	#: The narrowest the run panel may be squeezed to, as a fraction of the
	#: window layout. A panel that fits one short card is still ~20 em wide;
	#: this only stops a degenerate measurement from collapsing the column.
	_MIN_PANEL_FRAC = 0.08
	def _aligned_card_row(self, runtime, memory):
		"""Exact-width segments for one aligned (modern/rail) card row.

		The renderer pads the identity chip to ``_IDENTITY_CELLS`` cells and
		each metric value to its fixed column with real NBSPs; the estimator
		must count those cells or the panel is sized narrower than the row it
		has to hold and the trailing action chip wraps to a second line.
		The per-card limit references are gone: the limits live once in the
		panel's top bar (``limits_summary``).
		Each segment is ``(text, chrome_px)``: chip text carries its CSS
		padding (4px 8px) + margin, a metric span only its 1px side padding.
		"""
		from .cph_render import (_IDENTITY_CELLS, _RUNTIME_VAL_COL,
								 _MEMORY_VAL_COL)
		nb = u'\u00a0'
		segs = [
			# .test chip + the one space before the first metric span.
			(nb * _IDENTITY_CELLS + ' ', 24.0),
			(_pad_cell_plain(runtime, _RUNTIME_VAL_COL), 2.0),
		]
		if memory:
			segs.append((_pad_cell_plain(memory, _MEMORY_VAL_COL), 2.0))
		# edit/run/detail: padded 4px 8px, 4px right margin; the template has a
		# plain space between edit and run and between run and detail.
		segs.extend([
			(' ' + t('edit') + ' ', 20.0),
			(t('run') + ' ', 20.0),
			(t('detail'), 20.0),
		])
		return tuple(segs)
	def _panel_chip_rows(self):
		"""Every chip row the run panel has to lay out on ONE line.

		The compile chip, the test cards and the 'next test' chip cannot wrap
		without breaking a chip in half, so they decide the panel width. The
		compiler diagnostics, the summary bar and the test input/output text
		are flowing text: they wrap between words, so counting them would keep
		the panel as wide as the longest line of a 20 KB sample - the very
		empty strip this measurement exists to remove.
		"""
		rows = []
		chip = getattr(self, '_compile_chip_text', '') or ''
		limits_text = getattr(self, '_limits_chip_text', '') or ''
		if chip or limits_text:
			row = []
			if limits_text:
				row.append(' ' + limits_text + ' ')
			if chip:
				row.append(' ' + chip + ' ')
			rows.append(tuple(row))
		# The full card row is measured even while a test is running (when the
		# card is temporarily the much narrower 'test N / stop' row): the
		# steady state is the one that must fit, or the panel would jump every
		# time a run starts and ends.
		tester = getattr(self, 'tester', None)
		aligned = (not is_classic()) and get_settings().get('panel_style', 'full') != 'classic'
		if tester is not None and getattr(tester, 'tests', None):
			for i, card in enumerate(tester.tests):
				runtime = card.get_nice_runtime().replace('&nbsp;', ' ').strip()
				if runtime == '-':
					runtime = '0ms'
				has_memory = card.memory not in ('-', None)
				memory = ''
				if has_memory:
					memory = card.get_nice_memory().replace('&nbsp;', ' ').strip()
				if aligned:
					memory_label = (_label_prefixed(memory, 'memory')
									if has_memory else '')
					rows.append(self._aligned_card_row(
						_label_prefixed(runtime, 'time'), memory_label))
					continue
				segs = [' ' + t('test_label') + ' ' + str(i + 1) + ' ',
						' ' + t('edit') + ' ',
						' ' + t('run') + ' ',
						' ' + t('detail') + ' ',
						' ' + _label_prefixed(runtime, 'time') + ' ']
				if has_memory:
					segs.append(' ' + _label_prefixed(memory, 'memory') + ' ')
				rows.append(tuple(segs))
		# Always present when the panel is not mid-run, and the only row an
		# empty panel has: without it a fresh -run view measured 0 and the
		# column would be squeezed to the floor.
		rows.append((' ' + t('next_test') + ' ',))
		return rows
	def auto_fit_panel_width(self):
		"""
		Fit the run panel group to the cards it currently shows: widen it when
		a chip row would wrap, and NARROW it when the panel is wider than the
		widest row needs.

		It used to widen only ('never shrink'). A panel that one long compile
		command or one wide card had pushed open therefore stayed open for the
		rest of the session, leaving a slab of panel background to the right of
		every short card row - the empty strip in the screenshot that prompted
		this. The panel is a column of the window layout, so the only way to
		remove that strip is to give the column back.

		A dead band keeps the two directions from fighting each other: widen
		when the viewport is narrower than needed + 4 em, narrow when it is
		wider than needed + 8 em, do nothing in between. Both targets land
		INSIDE the band (fit, or fit + 2 em), so one measurement settles and the
		next one has nothing to do - no relayout loop, no visible flicker.
		"""
		v = self.view
		w = v.window()
		if w is None or v.settings().get('hide_phantoms'):
			return
		settings = get_settings()
		if not settings.get('auto_fit_panel_width', True):
			return
		try:
			max_ratio = float(settings.get('max_panel_width_ratio', 0.5))
		except (TypeError, ValueError):
			max_ratio = 0.5
		max_ratio = min(max(max_ratio, 0.2), 0.9)

		# Cheap layout/viewport checks run before the expensive width
		# estimate: reading the panel viewport and comparing it against the
		# last applied column width settles the common "nothing to do" case
		# without touching settings or estimating text.
		layout = w.get_layout()
		cols = layout.get('cols') or []
		cells = layout.get('cells')
		if len(cols) != 3 or not cells:
			return  # only adjust the standard two-group layout
		panel_frac = 1.0 - cols[1]
		try:
			viewport_px = v.viewport_extent()[0]
		except Exception:
			return
		if viewport_px <= 0:
			return

		needed = estimate_panel_width_px(v, self._panel_chip_rows())
		if needed <= 0:
			return
		try:
			em = v.em_width()
		except Exception:
			em = 0
		if not em or em <= 0:
			return

		# `needed` is text width only; the gutter and the phantom's own block
		# margins are not in it, so the width the content actually wants is
		# needed + 4 em (the same allowance the widen-only version used).
		fit_px = needed + 4 * em
		if fit_px <= viewport_px <= fit_px + 4 * em:
			return  # inside the dead band: no change worth a relayout
		want_px = fit_px if viewport_px < fit_px else fit_px + 2 * em

		# The detail page shares this column. While it is the tab in front,
		# the column is not narrowed to the run panel's card width: the page
		# is being read, and a relayout under the reader is worse than a
		# column that is wider than the cards need. Widening stays allowed.
		if want_px < viewport_px:
			try:
				active = w.active_view()
				group = w.active_group()
			except Exception:
				active, group = None, None
			if active is not None and active is not v and group == 1:
				return

		# The window's own width, derived from the panel's current share: the
		# layout fractions are relative to it, and viewport_extent() only
		# knows the panel's text area.
		layout_px = viewport_px / max(panel_frac, 0.05)
		target_frac = min(max(want_px / layout_px, self._MIN_PANEL_FRAC), max_ratio)
		target_col1 = 1.0 - target_frac
		if abs(target_col1 - cols[1]) < 1e-3:
			return  # already there, or clamped at max_ratio
		# Sub-pixel rounding made the target wobble by a fraction of a
		# percent between refreshes; relayouting the whole window for that
		# is what produced the visible stutter. Only a real change counts.
		last = getattr(self, '_fit_last_cols1', None)
		if last is not None and abs(target_col1 - last) < 0.01:
			# Only suppress an unchanged re-measurement: if the user dragged
			# the divider (or a fold rewrote cols[1]) away from the remembered
			# target, re-applying that same target is exactly what restores
			# the panel, so the stutter guard must not suppress it.
			if abs(cols[1] - last) < 0.01:
				return
		try:
			w.set_layout({
				'cols': [cols[0], target_col1, cols[2]],
				'rows': layout.get('rows', [0, 1]),
				'cells': cells,
			})
		except Exception:
			# Not applied, so not remembered either: a remembered target that
			# never reached the layout would suppress every retry.
			return
		self._fit_last_cols1 = target_col1
	def change_process_status(self, status):
		self.view.set_status('process_status', status)
	def set_compile_bar(self, cmd, type='', chip_text=None):
		view = self.view
		styles = get_test_styles(view)
		# escape html specials so compiler output shows up correctly in minihtml
		# chip_text: short text for the panel chip. Compile failures keep the
		# full stderr OUT of the chip - the plain text below already carries
		# it (and it is copyable there), showing it twice just pushed the
		# test cards further down.
		display = cmd if chip_text is None else chip_text
		# What the chip actually says, kept for the panel width measurement:
		# the chip is one of the rows that must not wrap, and the content of
		# the last measurement is the only place that knows its text (a
		# Phantom's contents cannot be read back). A multi-line note renders
		# as several lines, so its longest one is what has to fit. An empty
		# chip clears it, so a finished run stops reserving width for a bar
		# that is gone.
		_chip_lines = (display or '').splitlines() or ['']
		self._compile_chip_text = max(_chip_lines, key=len).strip()
		cmd_escaped = (display or '').replace('&', '&amp;') \
			.replace('<', '&lt;').replace('>', '&gt;')

		# Compile state drives the chip colour: blue while compiling, red when
		# the compiler failed, yellow when it only warned. A failed compile used
		# to leave the same blue "Compiling..." chip on screen, so the panel
		# gave no hint that anything had gone wrong.
		state = {'compiling': ' test-compiling-compiling',
				 'error': ' test-compiling-error',
				 'warning': ' test-compiling-warning'}.get(type, '')

		# Compiler diagnostics carry file:line:col, so turn each one into a
		# clickable link instead of leaving a wall of text the user has to
		# read a path out of. Nothing is removed: the raw output stays above.
		base_dir = os.path.dirname(self.dbg_file or '') or None
		entries = parse_diagnostics(cmd or '')
		diag_html = ''
		if entries:
			diag_html, targets = links_html(entries, base_dir=base_dir)
			set_targets(view, targets)
		else:
			set_targets(view, [])

		# Quiet by default; the state only tints the text, never a fill, and
		# the label is NOT repeated: the chip already says "Compilation Error",
		# and saying it twice next to the raw compiler output was the loudest
		# thing on the panel.
		chip_fg = {'error': 'var(--redish)',
				   'warning': 'var(--yellowish)'}.get(
				   type, 'color(var(--foreground) alpha(0.62))')
		# The problem's limits sit once at the top of the panel instead of
		# repeating as "/2000ms /256MB" on every card.
		limits_html, limits_text = limits_bar_html(view)
		self._limits_chip_text = limits_text
		content = read_resource('Highlight/compile.html').format(
			cmd=cmd_escaped,
			state=state,
			chip_fg=chip_fg,
			compilation_error_label='',
			diagnostics=diag_html,
			limits=limits_html,
		)
		content = styles + content

		def onclick(event):
			handle_jump_event(view, event)

		phantom = Phantom(Region(0), content, sublime.LAYOUT_BLOCK, onclick)
		self.compile_phantom.update([phantom])
	def get_view_by_id(self, id):
		# The panel view can already be detached from its window while a
		# callback is in flight; asking for it used to raise
		# AttributeError: 'NoneType' object has no attribute 'views'
		# and left an empty -run tab behind.
		window = self.view.window()
		if window is None:
			return None
		for view in window.views():
			if view.id() == id:
				return view
	def toggle_hide_phantoms(self):
		view = self.view
		window = view.window()
		# This shortcut is bound in source files too, but the cards live in the
		# paired -run view, which has its own view settings and its own command
		# instance. Toggling the source view did nothing visible: its
		# update_configs() returns immediately because tester is None. Target
		# the run view that actually renders the cards instead.
		targets = []
		if view.settings().get('cph_run_view'):
			targets = [view]
		else:
			file_name = view.file_name()
			if window is not None and file_name:
				for other in views_owned_by(window, file_name, view.id()):
					if other.settings().get('cph_run_view'):
						targets.append(other)
		if not targets:
			# No panel open (or no window/file): keep the old behaviour so the
			# key never silently no-ops.
			targets = [view]
		for target in targets:
			settings = target.settings()
			settings.set('hide_phantoms', not bool(settings.get('hide_phantoms')))
			target.run_command('cph_test_manager', {'action': 'update_configs'})
