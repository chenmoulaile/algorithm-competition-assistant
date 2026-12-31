"""Answers of a test point: parsing, ordering and edit helpers.

Moved verbatim out of test_manager.py (docs/REFACTOR_SPEC.md sec 5.1)."""


from .cph_verdict import outputs_equal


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
