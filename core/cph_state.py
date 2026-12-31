"""Algorithm Competition Assistant - 跨模块共享的运行时状态

放在子包里是有原因的：Sublime 会把包根目录下的每个 .py 当成独立插件加载，
根级模块之间互相 import 会被 Package Control 审查判为错误
（"Do not import root-level plugin module"）。把共享状态放到 core/ 下，
根级插件只允许 import 子包内的模块，这样既没有该问题，也避免重复加载。

这里只放"当前是否正在做什么"这类瞬时标志，不放用户设置（那属于 cph_settings）。
"""

import os
import threading

# P2 5.3: these registries are read/written from the run-panel thread, the
# pump threads, the parallel pool workers and plugin_unloaded. Without a
# lock a prune during register could drop a live entry, or iteration could
# race with a mutation ("dictionary changed size during iteration").
_lock = threading.RLock()

state = {
	# 对拍输出页注册表：view id -> {'user_file': 被测源文件}
	# 多个文件可同时对拍，每个输出页一个会话；快捷键上下文靠它判断
	# "当前视图是不是对拍页"。
	'stress_views': {},
	# Competitive Companion 监听器
	'listener_running': False,
	'listener_port': None,
	'listener_view_id': None,
	# 当前加载的构建号。版本号的唯一来源仍是 plugin_init.VERSION（发布检查
	# 认它），这里只是把它公布给 doctor 等根级模块——根级模块之间不许互相
	# import，不放进 core 就取不到。
	'plugin_version': '',
}


def set_plugin_version(version):
	with _lock:
		state['plugin_version'] = version or ''


def plugin_version():
	"""The build this host actually loaded, or '' before it was recorded."""
	with _lock:
		return state.get('plugin_version') or ''


def register_stress_view(view_id, user_file=None):
	with _lock:
		state.setdefault('stress_views', {})[view_id] = {'user_file': user_file}


def unregister_stress_view(view_id):
	with _lock:
		state.setdefault('stress_views', {}).pop(view_id, None)


def is_stress_view(view_id):
	with _lock:
		return view_id in state.get('stress_views', {})


def set_listener(server, port=None, view_id=None):
	with _lock:
		state['listener_running'] = server is not None
		if server is None:
			state['listener_port'] = None
			state['listener_view_id'] = None
		else:
			state['listener_port'] = port
			state['listener_view_id'] = view_id


def is_listener_running():
	with _lock:
		return bool(state.get('listener_running'))


# --------------------------------------------------------------------------
# 子进程与临时目录的"还给系统"登记
#
# Sublime 不会等插件的线程：升级、Package Control 动这个包、folder install 改了
# .py 之后的重启，都会把插件卸载掉，而被测程序和它下面派生的 g++ 还在跑。Windows
# 上那个孤儿进程继续占着自己的 .exe，于是下一次编译报 "cannot open output file:
# Permission denied"，错误信息里一个字都没提到真正抓着文件的进程。
# 登记放在 core/ 里是因为根级模块之间不许互相 import（见本文件开头），卸载入口
# plugin_init 只能靠这里取到它们。
# --------------------------------------------------------------------------

# key -> (is_alive, kill)
_live = {}
# key -> absolute path of the executable a live *run* process is holding.
# compile() uses this to free a binary still running from an earlier run
# (on Windows the linker otherwise fails with "Permission denied").
_live_exe = {}
# 本插件建出来的临时目录
_temp_dirs = set()

# 每个"在源码目录之外编译程序"的功能都会开一个临时目录；启动时按这些前缀清理
# 上一次会话留下的残骸。加新功能时同步加到这里，否则它的目录永远不会被清掉。
SCRATCH_PREFIXES = ('cph-stress-', 'cph-calibrate-', 'cph-checker-',
					'cph-interactor-', 'cph-doctor-', 'cph-minimize-',
					'cph-io-')

# 一次跑几十轮的调试里，登记表不应该无限增长。超过这个数就把已经结束的丢掉。
_LIVE_CAP = 64


def register_live(key, is_alive, kill, exe_path=None):
	"""Track one child process so an unload can reap it.

	`is_alive` decides whether the process still needs killing (killing a pid
	that already exited can hit whatever the OS has since handed that pid to),
	`kill` reaps it. Nothing here raises: the caller is on a spawn path.

	`exe_path`, when given, is the binary a *run* process holds open. compile()
	uses it to reuse a still-running process's exe instead of fighting the
	OS-level "file in use" error on the next build.
	"""
	try:
		with _lock:
			_live[key] = (is_alive, kill)
			if exe_path:
				_live_exe[key] = os.path.normcase(os.path.abspath(exe_path))
			else:
				_live_exe.pop(key, None)
			if len(_live) > _LIVE_CAP:
				prune_live()
	except Exception as e:
		print('[Algorithm Competition Assistant] could not track a child process: %s' % e)


def kill_live_for_exe(exe_path):
	"""Reap tracked run processes still holding `exe_path`; return how many.

	Only processes this plugin launched and registered are touched - never a
	PID guessed from a name, so an unrelated process that happens to share the
	binary name is safe. Dead entries are forgotten but not counted.
	"""
	if not exe_path:
		return 0
	try:
		wanted = os.path.normcase(os.path.abspath(exe_path))
	except Exception:
		return 0
	killed = 0
	with _lock:
		candidates = [k for k in list(_live_exe.keys())
		              if _live_exe.get(k) == wanted]
	for key in candidates:
		if _live_exe.get(key) != wanted:
			continue
		with _lock:
			entry = _live.get(key)
		if entry is None:
			with _lock:
				_live_exe.pop(key, None)
			continue
		is_alive, killer = entry
		try:
			alive = is_alive()
		except Exception:
			alive = False
		if alive:
			try:
				killer()
				killed += 1
			except Exception as e:
				# The kill failed (access denied, a handle the OS still holds): the
				# process is alive and still has the binary open. Forgetting it here
				# left nothing that could ever reap it, and the next compile reported
				# "cannot open output file: Permission denied" with no way to find
				# out why.
				print('[Algorithm Competition Assistant] could not stop a process '
					'holding %s: %s' % (exe_path, e))
				continue
		# Dead, or killed: the binary is free now.
		with _lock:
			_live.pop(key, None)
			_live_exe.pop(key, None)
	return killed


def unregister_live(key):
	with _lock:
		_live.pop(key, None)
		_live_exe.pop(key, None)


def prune_live():
	"""Forget registrations whose process is already gone."""
	with _lock:
		for key in list(_live.keys()):
			try:
				if not _live[key][0]():
					unregister_live(key)
			except Exception:
				unregister_live(key)


def live_count():
	with _lock:
		return len(_live)


def kill_all_live():
	"""Kill everything still tracked; returns (killed, pruned, errors).

	Each callback is guarded on its own: one process that refuses to die must
	not keep the others alive, and this runs while the host is going down.
	"""
	killed = 0
	pruned = 0
	errors = 0
	with _lock:
		items = [(key, _live.get(key, (None, None)))
		         for key in sorted(_live.keys(), key=str)]
		for key, _ in items:
			_live.pop(key, None)
			_live_exe.pop(key, None)
	for key, (is_alive, kill) in items:
		try:
			if not is_alive():
				pruned += 1
				continue
			kill()
			killed += 1
		except Exception as e:
			errors += 1
			print('[Algorithm Competition Assistant] could not kill %r: %s' % (key, e))
	return killed, pruned, errors


def register_temp_dir(directory):
	"""Remember a scratch directory the plugin is responsible for."""
	if directory:
		with _lock:
			_temp_dirs.add(directory)


def unregister_temp_dir(directory):
	with _lock:
		_temp_dirs.discard(directory)


def temp_dir_count():
	with _lock:
		return len(_temp_dirs)


def clean_temp_dirs():
	"""Remove this session's scratch directories; returns how many went away."""
	import shutil
	with _lock:
		directories = list(_temp_dirs)
		_temp_dirs.clear()
	removed = 0
	for directory in directories:
		try:
			shutil.rmtree(directory, ignore_errors=True)
			removed += 1
		except Exception as e:
			print('[Algorithm Competition Assistant] could not remove %s: %s'
			      % (directory, e))
	return removed


def sweep_stale_temp_dirs(prefixes, older_than_seconds=86400, keep=None):
	"""Delete scratch directories a previous session left behind, older than a day.

	A crash, a taskkill from outside or a machine that lost power leaves
	directories in the temp root forever - the plugin makes one per stress run,
	checker build, interactor run, calibration and doctor probe - and nobody ever
	looks there. Only entries older than `older_than_seconds` are touched:
	another Sublime window on this machine may be inside a fresh one right now,
	and clearing a live scratch directory mid-run would corrupt *that* run to
	tidy up a past one. `keep` protects the caller's own directories.
	"""
	import shutil
	import time
	if isinstance(prefixes, str):
		prefixes = (prefixes,)
	keep = set(keep or ())
	root = None
	try:
		import tempfile
		root = tempfile.gettempdir()
		names = os.listdir(root)
	except Exception as e:
		print('[Algorithm Competition Assistant] stale scratch sweep skipped: %s' % e)
		return 0
	now = time.time()
	removed = 0
	for name in names:
		if not name.startswith(tuple(prefixes)):
			continue
		directory = os.path.join(root, name)
		if directory in keep:
			continue
		try:
			if not os.path.isdir(directory):
				continue
			if now - os.path.getmtime(directory) < older_than_seconds:
				continue
			shutil.rmtree(directory, ignore_errors=True)
			removed += 1
		except Exception:
			continue
	if removed:
		print('[Algorithm Competition Assistant] removed %d stale scratch director%s'
		      % (removed, 'y' if removed == 1 else 'ies'))
	return removed
