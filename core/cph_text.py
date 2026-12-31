"""UTF-8 byte accounting shared by every output cap.

The `max_output_bytes` setting is documented in bytes, but the serial panel,
the pipe reader in ProcessManager and the parallel worker all used to count
Python characters. For ASCII they agree; for Chinese or any non-ASCII output
one character is up to three bytes, so an 8 MB "byte" cap could hold 24 MB
of text and freeze the view.

Both helpers are deliberately tiny and dependency-free: the plugin host is
Python 3.8 / 3.14 (pinned by `.python-version`), and this module is imported
from both root-level plugins and `Modules/`.
"""


def utf8_len(text):
	"""Length of `text` in UTF-8 bytes (unpaired surrogates become '?').

	`errors='replace'` is used instead of 'strict' because a program can emit
	lone surrogates through the pipe; the cap must never raise on output.
	"""
	if not text:
		return 0
	return len(str(text).encode('utf-8', 'replace'))


def truncate_utf8(text, limit):
	"""Longest prefix of text that fits in limit UTF-8 bytes.

	Never splits a multi-byte character: the result is always valid text.
	limit <= 0 means unlimited and returns text unchanged. Encodes once even
	when the text is cut (the old utf8_len()+encode path encoded twice).
	"""
	if limit <= 0:
		return text
	text = str(text)
	encoded = text.encode('utf-8', 'replace')
	if len(encoded) <= limit:
		return text
	# Slicing the encoded bytes and dropping an incomplete tail is both
	# faster and simpler than walking characters one by one.
	return encoded[:limit].decode('utf-8', 'ignore')


def clamp_output_with_len(current, chunk, limit):
	"""Return (kept_text, kept_utf8_bytes) for one incoming output chunk.

	The chunk is encoded at most once: callers that also track the byte
	budget no longer re-encode the kept text to update their counter.
	"""
	if limit <= 0:
		if not chunk:
			return chunk, 0
		return chunk, utf8_len(chunk)
	size = current if isinstance(current, int) else utf8_len(current)
	room = limit - size
	if room <= 0:
		return '', 0
	if not chunk:
		return chunk, 0
	encoded = chunk.encode('utf-8', 'replace')
	if len(encoded) <= room:
		return chunk, len(encoded)
	kept = encoded[:room].decode('utf-8', 'ignore')
	if not kept:
		return '', 0
	return kept, len(kept.encode('utf-8', 'replace'))



def clamp_output(current, chunk, limit):
	"""Return the part of chunk that still fits, so current stays <= limit.

	limit <= 0 means unlimited. current is the UTF-8 byte count already
	collected (or the text itself, when the caller keeps the text as an
	unbuilt list of parts), so the rule is applied before the append instead
	of only after it. Counting bytes matters: max_output_bytes is documented
	in bytes, and one Chinese character is three of them.
	"""
	return clamp_output_with_len(current, chunk, limit)[0]
