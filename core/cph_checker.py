"""Algorithm Competition Assistant - 自定义判定器（Special Judge / SPJ）

只有 token 比较 + 浮点容差时，"输出任意合法方案"的多解题根本没法测。这里支持
挂一个 checker 程序来判定，兼容 testlib。

两种调用约定（由 ``checker_style`` 选择）：

- ``testlib``（默认）：``checker <input> <output> <answer>``，三个**文件路径**。
  这正是 testlib 的 ``main`` 读 ``argv[1..3]`` 的方式，所以现成的 testlib
  checker（含 ``quitf(_ok/_wa/_pe, ...)``）可以直接用。
- ``stdin``：把「输入 / 用户输出 / 标准答案」按这个顺序写到 checker 的 stdin，
  每段用一行 ``---`` 分隔（方便写简单的 Python/脚本 checker）。

退出码按 testlib 约定映射：0=AC，1=WA，2=PE，3=FAIL（当 UKE），7=PC。
checker 自己打印的内容（testlib 的 ``quitf`` 消息）会带到详情视图里。

放在 core/ 是因为根级插件模块之间不允许互相 import（Package Control 审查规则）。
"""

import os
import shlex
import subprocess
import tempfile

from .cph_i18n import t
from .cph_verdict import is_crash_exit_code

#: testlib exit code -> verdict name
EXIT_CODES = {
	0: 'accepted',
	1: 'wrong_answer',
	2: 'presentation_error',
	3: 'unknown_error',
	4: 'unknown_error',
	5: 'unknown_error',
	6: 'unknown_error',
	7: 'partially_correct',
}

def is_mismatch(result):
	"""True only when the checker really disagreed with the output.

	judge() answers ok=False for its own failures too - a timeout, a
	binary that cannot be started, a crash, an exit code testlib does not
	define. Those are not counterexamples: treating them as one made the
	stress loop report a failing input the user's program may have solved,
	and saved the std output as the "correct" answer for it.
	"""
	return (result or {}).get('verdict') in (
		'wrong_answer', 'presentation_error', 'partially_correct')


DEFAULT_COMPILE_CMD = 'g++ -O2 -std=c++17 -I "{checker_dir}" "{checker}" -o "{checker}.exe"'

#: checker path -> (mtime, exe_path) so a checker is built once per session
_compiled = {}
#: checker path -> (mtime, error). A failed build is remembered for the same
#: source mtime so a broken checker does not retry (and block the UI) on every
#: single test; editing the source changes the mtime and clears it.
_failed = {}

#: A checker build is a compiler invocation like any other: the main compile
#: path bounds it at 30s, so this one must not be able to hang the caller
#: (which used to be the UI thread) forever.
_COMPILE_TIMEOUT = 30


def _source_newer(source, binary):
	"""True when `source` was edited after `binary` was built.

	A generated `<checker>.exe` that already exists must not shadow the
	mtime cache: without this check, fixing a checker's rule never rebuilt
	it and every later verdict silently used the old binary.

	A missing source is not "newer": the pre-built exe is all that is left,
	and refusing it turned a working checker into checker_missing.
	"""
	try:
		source_mtime = os.path.getmtime(source)
	except Exception:
		return False
	try:
		binary_mtime = os.path.getmtime(binary)
	except Exception:
		return True
	return source_mtime > binary_mtime


def config(run_settings, file, settings=None):
	"""The checker settings for this file, or None when no checker is set.

	Reads the ``checker`` key of the matching ``run_settings`` entry. An empty
	or missing value means "no checker", so the normal comparison is used.
	"""
	if not run_settings or not file:
		return None
	ext = os.path.splitext(file)[1][1:]
	for entry in run_settings:
		if not isinstance(entry, dict):
			# A hand-edited settings file may carry a stray string/int.
			continue
		if ext in (entry.get('extensions') or []):
			checker = (entry.get('checker') or '').strip()
			if not checker:
				return None
			src_dir = os.path.dirname(os.path.abspath(file))
			# What exists on disk decides path vs command. A checker living
			# under "C:\Users\My Name\..." contains a space but is a single
			# source path; splitting it first ran the wrong file (or reported
			# checker_missing).
			direct = checker if os.path.isabs(checker) else os.path.join(src_dir, checker)
			if not os.path.isfile(direct):
				try:
					tokens = shlex.split(checker)
				except ValueError:
					tokens = []
				if len(tokens) == 1:
					candidate = (tokens[0] if os.path.isabs(tokens[0])
								 else os.path.join(src_dir, tokens[0]))
					if os.path.isfile(candidate):
						direct = candidate
			if os.path.isfile(direct):
				path = os.path.normpath(direct)
				return {
					'path': path,
					'dir': os.path.dirname(path),
					'name': os.path.splitext(os.path.basename(path))[0],
					'style': (entry.get('checker_style') or 'testlib').strip().lower(),
					'compile_cmd': entry.get('checker_compile_cmd') or DEFAULT_COMPILE_CMD,
					'time_limit_ms': entry.get('checker_time_limit_ms') or 10000,
					'command': None,
				}
			# A value with a space is a COMMAND, not a source path:
			# "python checker.py" is the natural way to write a script
			# checker, and forcing it through a C++ compile command failed.
			if ' ' in checker:
				parts = shlex.split(checker)
				head = parts[0]
				# The script is the first argument that names a file, NOT the
				# last token: "python checker.py --strict" used to resolve to
				# "--strict" and report checker_missing. Fall back to the old
				# head/last rule when nothing on the command line exists yet
				# (e.g. a checker that generates its own script at runtime).
				path = None
				for token in parts[1:]:
					candidate = token if os.path.isabs(token) else os.path.join(src_dir, token)
					if os.path.isfile(candidate):
						path = candidate
						break
				if path is None:
					path = parts[-1] if len(parts) > 1 else head
				if not os.path.isabs(path):
					path = os.path.join(src_dir, path)
				return {
					'path': os.path.normpath(path),
					'dir': src_dir,
					'name': os.path.splitext(os.path.basename(path))[0],
					'style': (entry.get('checker_style') or 'testlib').strip().lower(),
					'compile_cmd': '',
					'time_limit_ms': entry.get('checker_time_limit_ms') or 10000,
					'command': parts,
				}
			path = checker
			if not os.path.isabs(path):
				path = os.path.join(src_dir, path)
			return {
				'path': os.path.normpath(path),
				'dir': os.path.dirname(os.path.normpath(path)),
				'name': os.path.splitext(os.path.basename(path))[0],
				'style': (entry.get('checker_style') or 'testlib').strip().lower(),
				'compile_cmd': entry.get('checker_compile_cmd') or DEFAULT_COMPILE_CMD,
				'time_limit_ms': entry.get('checker_time_limit_ms') or 10000,
				'command': None,
			}
	return None


def _expand(cmd, cfg):
	values = {
		'checker': cfg['path'],
		'checker_dir': cfg['dir'],
		'checker_name': cfg['name'],
	}
	out = cmd
	for key, value in values.items():
		out = out.replace('{%s}' % key, value)
	return out


def _is_binary(path):
	"""A .exe / extension-less file that exists is used as-is (no compile)."""
	if not os.path.isfile(path):
		return False
	ext = os.path.splitext(path)[1].lower()
	if ext in ('.exe', '.out', '.bin'):
		return True
	return ext == '' and os.access(path, os.X_OK)


def executable(cfg):
	"""Path of the runnable checker, compiling it on first use.

	Returns (path, error_message). error_message is '' on success.
	"""
	if cfg.get('command'):
		# Nothing to build: the command itself is the checker.
		if not os.path.isfile(cfg['path']):
			return None, t('checker_missing', path=cfg['path'], error='not found')
		return cfg['command'], ''

	exe = cfg['path'] + '.exe'
	if _is_binary(cfg['path']):
		return cfg['path'], ''
	if _is_binary(exe) and not _source_newer(cfg['path'], exe):
		return exe, ''

	try:
		key = cfg['path']
		mtime = os.path.getmtime(cfg['path'])
	except Exception as e:
		return None, t('checker_missing', path=cfg['path'], error=str(e))

	failed = _failed.get(key)
	if failed and failed[0] == mtime:
		return None, failed[1]

	cached = _compiled.get(key)
	if cached and cached[0] == mtime and os.path.isfile(cached[1]):
		return cached[1], ''

	cmd = _expand(cfg['compile_cmd'], cfg)
	proc = None
	try:
		startupinfo = hidden_startupinfo()
		compile_kwargs = dict(stdin=None, stdout=subprocess.PIPE,
							  stderr=subprocess.STDOUT, cwd=cfg['dir'])
		if os.name != 'nt':
			# Own session, so a timed-out compile can be taken down together
			# with the g++ the shell started (see _reap) instead of orphaning
			# it - the same rule the runner's compile path applies.
			# start_new_session, not preexec_fn: this runs on a worker thread
			# of a multi-threaded host, where preexec_fn is documented unsafe.
			compile_kwargs['start_new_session'] = True
		proc = subprocess.Popen(cmd, shell=True, startupinfo=startupinfo,
								**compile_kwargs)
		out = proc.communicate(timeout=_COMPILE_TIMEOUT)[0]
	except subprocess.TimeoutExpired:
		_reap(proc)
		msg = t('checker_compile_failed', cmd=cmd,
				error='timed out after %ss' % _COMPILE_TIMEOUT)
		_failed[key] = (mtime, msg)
		return None, msg
	except Exception as e:
		_reap(proc)
		msg = t('checker_compile_failed', cmd=cmd, error=str(e))
		_failed[key] = (mtime, msg)
		return None, msg

	text = decode_output(out)
	if proc.returncode != 0:
		msg = t('checker_compile_failed', cmd=cmd, error=text[-800:])
		_failed[key] = (mtime, msg)
		return None, msg
	_failed.pop(key, None)
	_compiled[key] = (mtime, exe)
	return exe, ''


def hidden_startupinfo():
	"""STARTUPINFO that keeps a console window from flashing (Windows).

	Returns None on every other platform, so it can be passed to Popen
	unconditionally.
	"""
	windows = os.name == 'nt'
	try:
		import sublime
		windows = sublime.platform() == 'windows'
	except Exception:
		pass
	if not windows:
		return None
	try:
		startupinfo = subprocess.STARTUPINFO()
		startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
		return startupinfo
	except Exception:
		return None


def decode_output(data):
	"""bytes -> str; str passes through.

	utf-8 first, then the console code page - g++ on a Chinese Windows writes
	its diagnostics in the ANSI code page, and forcing utf-8 turned every
	non-ASCII note into replacement garbage. The run path's _decode_output
	makes the same two attempts.
	"""
	if isinstance(data, str):
		return data
	try:
		return data.decode('utf-8')
	except Exception:
		pass
	try:
		import locale
		preferred = locale.getpreferredencoding(False) or 'utf-8'
		return data.decode(preferred, 'replace')
	except Exception:
		return data.decode('utf-8', 'replace')


def _write(path, text):
	with open(path, 'wb') as f:
		f.write((text or '').encode('utf-8', 'replace'))


def _reap(proc):
	"""Kill and collect a child we are abandoning, bounded and never raising.

	A checker that hangs holds its pipes and its temp directory open. Without a
	kill here, every judged test of a runaway SPJ leaked a process, and the
	following _cleanup() then failed to remove the files it still had open -
	quietly, because _cleanup swallows everything.

	The compile goes through a shell, so `proc` is sh / cmd.exe itself: a plain
	kill() reaped only the shell and left the real g++ alive, holding the
	output .exe so the next compile failed with "Permission denied". Take the
	whole tree down, the way the runner's _kill_tree does.
	"""
	if proc is None:
		return
	pid = getattr(proc, 'pid', None)
	if os.name == 'nt':
		if pid:
			try:
				subprocess.Popen(
					['taskkill', '/F', '/T', '/PID', str(pid)],
					stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
					startupinfo=hidden_startupinfo()).wait(timeout=3)
			except Exception:
				pass
	else:
		# A group kill is ONLY safe when this child leads its own process
		# group (setsid / start_new_session). The compile path does that
		# (preexec_fn=os.setsid above), but judge() and the interactor spawn
		# their Popen without it - for those, getpgid(pid) is the plugin
		# host's own group and killpg() would SIGKILL Sublime itself along
		# with every unsaved buffer. Take the group down only when the child
		# is genuinely its leader; otherwise kill just this one PID.
		try:
			import signal
			pgid = os.getpgid(pid)
			if pgid == pid:
				os.killpg(pgid, signal.SIGKILL)
			else:
				os.kill(pid, signal.SIGKILL)
		except Exception:
			pass
	try:
		proc.kill()
	except Exception:
		pass
	try:
		proc.wait(timeout=2)
	except Exception:
		pass


def judge(cfg, exe, input_text, output_text, expected_text, workdir=None):
	"""Run the checker. Returns a dict:

	{'ok': bool, 'verdict': 'accepted'|'wrong_answer'|..., 'message': str}

	`workdir` lets a caller reuse one scratch directory across rounds (the
	stress session does): each call wrote ~1 MB of files and deleted them
	again, so 1000 rounds churned ~3 GB of disk traffic. When None, a
	per-call temp directory is created and cleaned up as before.
	"""
	owns_dir = workdir is None
	if owns_dir:
		workdir = tempfile.mkdtemp(prefix='cph-checker-')
	in_path = os.path.join(workdir, 'input.txt')
	out_path = os.path.join(workdir, 'output.txt')
	ans_path = os.path.join(workdir, 'answer.txt')
	try:
		if cfg['style'] != 'stdin':
			_write(in_path, input_text)
			_write(out_path, output_text)
			_write(ans_path, expected_text)
		# A stdin-style checker reads its payload from stdin and never opens
		# the three files, so nothing is written for it.
	except Exception as e:
		# A full disk or a locked folder used to raise straight through
		# apply_checker() into on_stop(), which aborted the verdict for that
		# test with nothing on the card. Say which stage failed instead.
		if owns_dir:
			_cleanup(workdir)
		return {'ok': False, 'verdict': 'unknown_error',
				'message': t('checker_write_failed', error=str(e)[:200])}

	if isinstance(exe, list):
		prefix = list(exe)
	else:
		prefix = [exe]
	argv = prefix
	if cfg['style'] == 'stdin':
		payload = '\n---\n'.join([input_text or '', output_text or '',
								  expected_text or ''])
	else:
		argv = prefix + [in_path, out_path, ans_path]
		payload = None

	limit_s = max(1.0, float(cfg['time_limit_ms']) / 1000.0)
	proc = None
	out = b''
	code = None
	try:
		startupinfo = hidden_startupinfo()
		# Own process group on POSIX so _reap() can take the checker (and any
		# child it spawned) down on timeout with killpg - without that, a
		# timed-out checker left the group of the plugin host and killpg would
		# have killed Sublime. start_new_session is a no-op on Windows, where
		# _reap() uses taskkill /T instead.
		spawn_kwargs = {}
		if os.name != 'nt':
			spawn_kwargs['start_new_session'] = True
		proc = subprocess.Popen(
			argv, shell=False,
			stdin=subprocess.PIPE if payload is not None else None,
			stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
			cwd=cfg['dir'], startupinfo=startupinfo, **spawn_kwargs)
		out = proc.communicate(
			payload.encode('utf-8', 'replace') if payload is not None else None,
			timeout=limit_s)[0]
		code = proc.returncode
	except subprocess.TimeoutExpired:
		_reap(proc)
		if owns_dir:
			_cleanup(workdir)
		return {'ok': False, 'verdict': 'unknown_error',
				'message': t('checker_timeout', limit='%g' % limit_s)}
	except Exception as e:
		_reap(proc)
		if owns_dir:
			_cleanup(workdir)
		return {'ok': False, 'verdict': 'unknown_error',
				'message': t('checker_run_failed', error=str(e))}

	if owns_dir:
		_cleanup(workdir)
	message = decode_output(out).strip()
	name = EXIT_CODES.get(code, 'unknown_error')
	# Windows reports a crash as a positive NTSTATUS (e.g. 0xC0000005), not
	# a negative POSIX signal, so `code < 0` alone turned every Windows
	# checker crash into UKE.
	if is_crash_exit_code(code):
		name = 'runtime_error'
	return {'ok': name == 'accepted', 'verdict': name, 'message': message}


def _cleanup(workdir):
	try:
		for name in os.listdir(workdir):
			try:
				os.remove(os.path.join(workdir, name))
			except Exception:
				pass
		os.rmdir(workdir)
	except Exception:
		pass
