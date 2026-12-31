"""Algorithm Competition Assistant - 交互题（Interactor）

交互题没法用"跑完看输出"来判：选手程序和 interactor 要**来回对话**。这里按
testlib 的约定接线：

- interactor 由 ``interactor <输入文件> <输出文件> <标准答案文件>`` 启动，
  它从 **stdin** 读选手的输出，往 **stdout** 写要发给选手的内容；
- 选手程序照常跑，只是它的 stdout 被接到 interactor 的 stdin，interactor 的
  stdout 被接回选手的 stdin；
- interactor 的**退出码**就是判决（0=AC，1=WA，2=PE，3=FAIL，7=PC）。

选手程序复用 ProcessManager（它本来就有 read()/insert()，正好当双向中转），
所以解码、换行归一化、内存采样、终止逻辑都不用重写。

交互题不能并发跑（interactor 往往不是可重入的，而且很慢），所以走批处理但
worker 固定为 1。

放在 core/ 是因为根级插件模块之间不允许互相 import（Package Control 审查规则）。
"""

import os
import shlex
import subprocess
import tempfile
import threading
import time

from .cph_verdict import is_crash_exit_code
from .cph_judge import judge_interactive as judge_interactive_run
from .cph_checker import (EXIT_CODES, decode_output, hidden_startupinfo,
						  _reap)
from .cph_i18n import t
from .cph_state import register_live, unregister_live

from .cph_locks import LockedDict

#: interactor 路径 -> (mtime, exe)
_compiled = LockedDict()
#: path -> (mtime, error): a failed build is not retried for the same source
#: mtime, so a broken interactor cannot freeze every run with a compile.
_failed = LockedDict()
_build_lock = threading.RLock()
#: How long the solution may keep running after the interactor has exited
#: and judged, before the run stops waiting for it.
_INTERACTOR_GRACE_SECONDS = 1.5
_COMPILE_TIMEOUT = 30


def _source_newer(source, binary):
	"""True when the interactor source was edited after its binary.

	A missing source is not "newer" (the pre-built binary is all that is
	left); an unreadable binary is, so a normal rebuild is attempted.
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

DEFAULT_COMPILE_CMD = 'g++ -O2 -std=c++17 -I "{interactor_dir}" "{interactor}" -o "{interactor}.exe"'

#: 单次交互的总墙钟上限 = 时限 + 这个余量（交互本身有进程创建/管道开销）
_GRACE_SECONDS = 1.0


def config(run_settings, file):
	"""The interactor settings for this file, or None when none is set."""
	if not run_settings or not file:
		return None
	ext = os.path.splitext(file)[1][1:]
	for entry in run_settings:
		if not isinstance(entry, dict):
			# A hand-edited settings file may carry a stray string/int.
			continue
		if ext in (entry.get('extensions') or []):
			interactor = (entry.get('interactor') or '').strip()
			if not interactor:
				return None
			src_dir = os.path.dirname(os.path.abspath(file))
			# Existence decides path vs command: an interactor under a
			# directory with a space is still one path, and splitting it first
			# ran a different file (or reported interactor_missing).
			direct = interactor if os.path.isabs(interactor) else os.path.join(src_dir, interactor)
			if not os.path.isfile(direct):
				try:
					tokens = shlex.split(interactor)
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
					'compile_cmd': entry.get('interactor_compile_cmd') or DEFAULT_COMPILE_CMD,
					'time_limit_ms': entry.get('interactor_time_limit_ms') or 20000,
					'command': None,
				}
			# A value with a space is a COMMAND ("python interactor.py").
			if ' ' in interactor:
				# shlex (not str.split) so a quoted path with spaces survives;
				# and the script is the first existing file among the
				# arguments, not the last token ("python it.py --strict" used
				# to resolve to "--strict" and report interactor_missing).
				parts = shlex.split(interactor)
				path = None
				for token in parts[1:]:
					candidate = token if os.path.isabs(token) else os.path.join(src_dir, token)
					if os.path.isfile(candidate):
						path = candidate
						break
				if path is None:
					path = parts[-1]
				if not os.path.isabs(path):
					path = os.path.join(src_dir, path)
				return {
					'path': os.path.normpath(path),
					'dir': src_dir,
					'name': os.path.splitext(os.path.basename(path))[0],
					'compile_cmd': '',
					'time_limit_ms': entry.get('interactor_time_limit_ms') or 20000,
					'command': parts,
				}
			path = interactor
			if not os.path.isabs(path):
				path = os.path.join(src_dir, path)
			path = os.path.normpath(path)
			return {
				'path': path,
				'dir': os.path.dirname(path),
				'name': os.path.splitext(os.path.basename(path))[0],
				'compile_cmd': entry.get('interactor_compile_cmd') or DEFAULT_COMPILE_CMD,
				'time_limit_ms': entry.get('interactor_time_limit_ms') or 20000,
				'command': None,
			}
	return None


def _expand(cmd, cfg):
	out = cmd
	for key, value in (('interactor', cfg['path']),
					   ('interactor_dir', cfg['dir']),
					   ('interactor_name', cfg['name'])):
		out = out.replace('{%s}' % key, value)
	return out


def _is_binary(path):
	if not os.path.isfile(path):
		return False
	ext = os.path.splitext(path)[1].lower()
	if ext in ('.exe', '.out', '.bin'):
		return True
	return ext == '' and os.access(path, os.X_OK)


def executable(cfg):
	"""Path of the runnable interactor; one build per interactor at a time."""
	with _build_lock:
		return _executable(cfg)


def _executable(cfg):
	"""Path of the runnable interactor, compiling it on first use.

	Returns (path, error_message); error_message is '' on success.
	"""
	if cfg.get('command'):
		if not os.path.isfile(cfg['path']):
			return None, t('interactor_missing', path=cfg['path'], error='not found')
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
		return None, t('interactor_missing', path=cfg['path'], error=str(e))

	failed = _failed.get(key)
	if failed and failed[0] == mtime:
		return None, failed[1]

	cached = _compiled.get(key)
	if cached and cached[0] == mtime and os.path.isfile(cached[1]):
		return cached[1], ''

	cmd = _expand(cfg['compile_cmd'], cfg)
	proc = None
	try:
		# Match cph_checker.executable(): an own session on POSIX so the
		# compile timeout's _reap() can kill the shell and g++ as a group
		# instead of killpg-ing the plugin host's own group. Without this the
		# compile here diverged from the checker's identical code and could
		# terminate Sublime on timeout.
		build_kwargs = {}
		if os.name != 'nt':
			build_kwargs['start_new_session'] = True
		from . import cph_proc
		proc = cph_proc.popen(cmd, shell=True, stdin=None,
							   stdout=subprocess.PIPE,
							   stderr=subprocess.STDOUT,
							   cwd=cfg['dir'],
							   startupinfo=hidden_startupinfo(),
							   **build_kwargs)
		out = proc.communicate(timeout=_COMPILE_TIMEOUT)[0]
	except subprocess.TimeoutExpired:
		_reap(proc)
		msg = t('interactor_compile_failed', cmd=cmd,
				error='timed out after %ss' % _COMPILE_TIMEOUT)
		_failed[key] = (mtime, msg)
		return None, msg
	except Exception as e:
		_reap(proc)
		msg = t('interactor_compile_failed', cmd=cmd, error=str(e))
		_failed[key] = (mtime, msg)
		return None, msg

	if proc.returncode != 0:
		msg = t('interactor_compile_failed', cmd=cmd,
				error=decode_output(out)[-800:])
		_failed[key] = (mtime, msg)
		return None, msg
	_failed.pop(key, None)
	_compiled[key] = (mtime, exe)
	return exe, ''


def _write(path, text):
	with open(path, 'wb') as f:
		f.write((text or '').encode('utf-8', 'replace'))


def _open_interactive_solution(procs, make_solution, time_limit_ms,
							  memory_limit_mb, output_limit, register_kill):
	"""Create and configure the solution manager for one interaction."""
	solution = make_solution()
	procs['solution'] = solution
	solution.set_separate_stderr(True)
	# The dialogue is the input: a problem that also has saved file-IO
	# names must not put the solution in files mode, where every prompt
	# from the interactor is silently dropped (insert() is a no-op there).
	if hasattr(solution, 'set_io_spec'):
		try:
			solution.set_io_spec({'mode': 'stdin'})
		except Exception:
			pass
	if time_limit_ms:
		solution.set_time_limit(time_limit_ms)
	if memory_limit_mb:
		# set_time_limit only stores the number; the watchdog below is
		# what enforces it. Same for memory: the sampler has to know the
		# limit before the process starts.
		try:
			solution.set_memory_limit(memory_limit_mb)
		except Exception:
			pass
	# P1: the interactive path used to leave the solution with no output
	# cap at all (a runaway print could exhaust the plugin host's memory).
	# Hand the same max_output_bytes budget the serial manager gets.
	if output_limit:
		try:
			solution.set_output_limit(output_limit)
		except Exception:
			pass
	if register_kill is not None:
		register_kill(solution.terminate)
	return solution


def _spawn_interactor(procs, exe, cwd, in_path, out_path, ans_path,
					   register_kill):
	"""Spawn the interactor process and register it for Stop / unload."""
	prefix = list(exe) if isinstance(exe, list) else [exe]
	# cwd must come from the config: with a command-style interactor
	# ("python interactor.py") `exe` is a LIST and os.path.dirname() on it
	# raised TypeError, so every interaction ended as UKE.
	if cwd is None and isinstance(exe, str):
		cwd = os.path.dirname(exe) or None
	# Own session on POSIX: the timeout / cancel / unload paths call
	# _reap(), which uses killpg only for a process leading its own group.
	# Spawning in the host's group made a stalled interactor killpg the
	# editor itself. Windows keeps taskkill /T from _reap().
	proc_kwargs = {}
	if os.name != 'nt':
		proc_kwargs['start_new_session'] = True
	from . import cph_proc
	interactor = cph_proc.popen(
		prefix + [in_path, out_path, ans_path], shell=False,
		stdin=subprocess.PIPE, stdout=subprocess.PIPE,
		stderr=subprocess.PIPE, cwd=cwd,
		startupinfo=hidden_startupinfo(), **proc_kwargs)
	procs['interactor'] = interactor
	# The pool tracks the solution manager, but the interactor is a bare
	# Popen: register it for plugin unload and for the panel's Stop.
	live_key = 'interactor:%s:%s' % (os.getpid(), interactor.pid)
	procs['live_key'] = live_key
	register_live(live_key,
				  lambda p=interactor: p.poll() is None,
				  lambda p=interactor: _reap(p))
	if register_kill is not None:
		register_kill(lambda p=interactor: _reap(p))
	return interactor, live_key


def _start_interactive_pumps(solution, interactor, stop, collected):
	"""Start the three pump threads and return them."""
	def pump_solution():
		"""选手 -> interactor（同时留一份给面板显示）。

		成块搬运（4096）。ProcessManager._cap() 在达到 max_output_bytes 后会
		返回 '' 但仍在读管道——这里的 '' 不能当作 EOF 停止抽干，否则选手继续
		输出时堵满管道被判 TLE，截断本应得到的 OLE 就丢了。
		"""
		while not stop.is_set():
			try:
				chunk = solution.read(bfsize=4096)
			except Exception:
				return
			if chunk:
				collected['solution'].append(chunk)
				try:
					interactor.stdin.write(chunk.encode('utf-8', 'replace'))
					interactor.stdin.flush()
				except Exception:
					return
				continue
			eof = getattr(solution, '_read_eof', None)
			exited = solution.is_stopped() is not None
			if eof is True or (eof is None and exited):
				try:
					interactor.stdin.close()
				except Exception:
					pass
				return
			time.sleep(0.005)

	def pump_interactor():
		"""interactor -> 选手。"""
		while not stop.is_set():
			try:
				# read1(): at most one low-level read, so a short prompt
				# still comes through immediately; plain read(4096) would
				# block until the full 4096 bytes and deadlock a dialogue
				# whose prompts are shorter than that.
				chunk = interactor.stdout.read1(4096)
			except Exception:
				return
			if not chunk:
				# The interactor judged and left: pass the EOF on to the
				# solution, whose `while (cin >> x)` would otherwise block
				# on stdin until the deadline - and the timed-out branch
				# below then overrode the interactor's exit code, turning
				# every truly accepted interaction into a TLE.
				try:
					solution.close_stdin()
				except Exception:
					pass
				return
			# One decode, used for both the transcript and the pipe.
			decoded = decode_output(chunk)
			collected['interactor'].append(decoded)
			try:
				solution.insert(decoded)
			except Exception:
				return

	def pump_interactor_err():
		"""Drain the interactor's stderr.

		An interactor explains itself there (testlib's quitf writes to
		stderr), and an unread pipe fills up and blocks the interactor
		once the buffer is full - a deadlock that looked like a TLE.
		"""
		while not stop.is_set():
			try:
				chunk = interactor.stderr.read1(4096)
			except Exception:
				return
			if not chunk:
				return
			collected['interactor_err'].append(decode_output(chunk))

	threads = [threading.Thread(target=pump_solution),
			   threading.Thread(target=pump_interactor),
			   threading.Thread(target=pump_interactor_err)]
	for thread in threads:
		thread.daemon = True
		thread.start()
	return threads


def _wait_interactive_dialogue(interactor, solution, cancel,
							   solution_deadline, deadline, timing=None):
	"""Wait for the dialogue to finish, time out, or be cancelled."""
	timed_out = False
	solution_timed_out = False
	cancelled = False
	interactor_done_at = None
	while True:
		i_rc = interactor.poll()
		s_rc = solution.is_stopped()
		if s_rc is not None and timing is not None and 'solution_end' not in timing:
			timing['solution_end'] = time.monotonic()
		if i_rc is not None and s_rc is not None:
			break
		if i_rc is not None:
			# The interactor judged and exited; allow a short grace for the
			# solution to see EOF and exit, then keep the interactor verdict.
			if interactor_done_at is None:
				interactor_done_at = time.monotonic()
			elif (time.monotonic() - interactor_done_at
				> _INTERACTOR_GRACE_SECONDS):
				break
		if cancel is not None and cancel.is_set():
			cancelled = True
			break
		if (solution_deadline is not None
			and time.monotonic() >= solution_deadline
			and s_rc is None):
			solution_timed_out = True
			try:
				solution.terminate()
			except Exception:
				pass
			_reap(interactor)
			break
		if time.monotonic() >= deadline:
			timed_out = True
			break
		time.sleep(0.005)
	if timing is not None:
		timing['loop_end'] = time.monotonic()
	return timed_out, solution_timed_out, cancelled


def _solution_runtime_ms(solution, solution_started, timing):
	"""Solution lifetime from its spawn to observed exit, excluding joins."""
	measured = getattr(solution, 'runtime_ms', None)
	try:
		if callable(measured):
			value = measured()
			if value is not None:
				return int(value)
	except Exception:
		pass
	end_stamp = (timing.get('solution_end') or getattr(solution, 'exit_time', None)
				 or timing.get('loop_end') or time.monotonic())
	return max(0, int((end_stamp - solution_started) * 1000))


def _stop_and_join_pumps(stop, threads):
	stop.set()
	for thread in threads or ():
		thread.join(timeout=1.0)


def _finish_interactive_result(result, solution, interactor, memory,
							   runtime, solution_err, solution_output,
							   interactor_output, interactor_error,
							   cancelled, solution_timed_out, timed_out,
							   memory_limit_mb, time_limit_ms=None):
	"""Apply the judge kernel and fill the result of a finished dialogue."""
	code = interactor.poll()
	solution_code = solution.is_stopped()
	verdict_obj = judge_interactive_run(
		code, solution_code,
		cancelled=cancelled,
		timed_out=bool(solution_timed_out or timed_out),
		memory_used_mb=memory,
		memory_limit_mb=memory_limit_mb,
		solution_stderr=solution_err,
		solution_stdout=solution_output,
		output_capped=bool(getattr(solution, 'output_capped', False)),
		runtime=runtime, time_limit_ms=time_limit_ms,
	)
	verdict = verdict_obj['name']

	result.update(
		rtcode=code, solution_rtcode=solution_code,
		stdout=solution_output, stderr=solution_err,
		runtime=runtime, memory=memory,
		verdict=verdict_obj,
		interactor_output=interactor_output,
	)
	# verdict_obj['name'] is the SHORT code ('WA', 'PE', ...), not the long
	# key ('wrong_answer'). Comparing against long names never matched, so
	# the interactor's quitf message was dropped from every WA result.
	if verdict in ('WA', 'PE', 'PC', 'UKE') or (verdict == 'RE' and interactor_error):
		result['message'] = (interactor_error or interactor_output.strip())[-1000:]


def run_case(make_solution, exe, input_text, answer_text, time_limit_ms,
			 cwd=None, cancel=None, register_kill=None, wall_time_limit_ms=None,
			 memory_limit_mb=None, output_limit=None):
	"""Run one interaction and return a result dict.

	Same shape as cph_parallel._run_one so the panel code can be shared:
	{'rtcode','stdout','stderr','runtime','memory','verdict','crash','error',
	 'message','interactor_output'}

	time_limit_ms is the SOLUTION's own limit (it is applied with
	set_time_limit); wall_time_limit_ms, when given, is the interactor's
	limit and only widens the overall dialogue deadline, so the solution is
	never handed the interactor's (larger) limit by mistake.
	cancel is the run panel's threading.Event and register_kill receives
	callables that terminate this dialogue's two processes, so closing the
	panel / Ctrl+X can stop an interactive batch (the pool itself only knows
	about the per-case runner, not the processes it creates).
	"""
	from .cph_verdict import get_verdict, looks_like_crash

	result = {
		'rtcode': None, 'stdout': '', 'stderr': '', 'runtime': 0,
		'memory': None, 'verdict': None, 'crash': None, 'error': None,
		'message': '', 'interactor_output': '',
	}

	workdir = None
	in_path = out_path = ans_path = None

	solution = None
	interactor = None
	live_key = None
	procs = {'solution': None, 'interactor': None, 'live_key': None}
	stop = threading.Event()
	threads = []
	timing = {}
	collected = {'solution': [], 'interactor': [], 'interactor_err': []}

	try:
		workdir = tempfile.mkdtemp(prefix='cph-interactor-')
		in_path = os.path.join(workdir, 'input.txt')
		out_path = os.path.join(workdir, 'output.txt')
		ans_path = os.path.join(workdir, 'answer.txt')
		_write(in_path, input_text)
		_write(out_path, '')
		_write(ans_path, answer_text)

		if output_limit is None:
			try:
				from .cph_settings import get_settings
				output_limit = int(get_settings().get('max_output_bytes', 0) or 0)
			except Exception:
				output_limit = 0
		solution = _open_interactive_solution(
			procs, make_solution, time_limit_ms, memory_limit_mb,
			output_limit, register_kill)
		wall_started = time.monotonic()
		interactor, live_key = _spawn_interactor(
			procs, exe, cwd, in_path, out_path, ans_path, register_kill)

		solution.run_file()
		# Judge clock: contestant spawn moment, never the pre-spawn interactor
		# setup or the pump teardown below (docs/REFACTOR_SPEC.md sec 2).
		solution_started = getattr(solution, 'spawn_time', None) or time.monotonic()

		threads = _start_interactive_pumps(solution, interactor, stop,
										   collected)

		limit_s = float(wall_time_limit_ms or time_limit_ms or 10000) / 1000.0
		deadline = wall_started + limit_s + _GRACE_SECONDS
		solution_deadline = None
		if time_limit_ms:
			# 50 ms is only the kill-notice allowance; judge_interactive ALSO
			# checks measured runtime > time_limit_ms, so a run finishing in
			# that slack over the limit is still judged TLE, never AC.
			solution_deadline = solution_started + float(time_limit_ms) / 1000.0 + 0.05
		timed_out, solution_timed_out, cancelled = _wait_interactive_dialogue(
			interactor, solution, cancel, solution_deadline, deadline,
			timing=timing)
		runtime = _solution_runtime_ms(solution, solution_started, timing)

		if cancelled or timed_out or solution_timed_out:
			try:
				solution.terminate()
			except Exception:
				pass
			_reap(interactor)
		# Drain the last quitf line before reading interactor_error. Runtime
		# was already stamped above, before any pump join could delay it.
		_stop_and_join_pumps(stop, threads)
		solution_output = ''.join(collected['solution'])
		interactor_output = ''.join(collected['interactor'])
		interactor_error = ''.join(collected['interactor_err']).strip()

		solution_err = solution.get_stderr() if hasattr(solution, 'get_stderr') else ''
		try:
			memory = solution.finish_memory_sampling()
		except Exception:
			memory = None

		_finish_interactive_result(
			result, solution, interactor, memory, runtime, solution_err,
			solution_output, interactor_output, interactor_error, cancelled,
			solution_timed_out, timed_out, memory_limit_mb, time_limit_ms)
	except Exception as e:
		result['error'] = '%s: %s' % (type(e).__name__, e)
		result['verdict'] = get_verdict('unknown_error')
	finally:
		stop.set()
		live_key = procs.get('live_key')
		if live_key is not None:
			unregister_live(live_key)
		for proc in (procs.get('solution'), procs.get('interactor')):
			if proc is None:
				continue
			try:
				from . import cph_proc
				if cph_proc.is_popen(proc):
					_reap(proc)
				else:
					if proc.is_stopped() is None:
						proc.terminate()
					proc.close_stderr()
					release = getattr(proc, 'release_io_dir', None)
					if release is not None:
						release()
			except Exception:
				pass
		_stop_and_join_pumps(stop, threads)
		if workdir:
			try:
				for name in os.listdir(workdir):
					try:
						os.remove(os.path.join(workdir, name))
					except Exception:
						pass
				os.rmdir(workdir)
			except Exception:
				pass
	return result
