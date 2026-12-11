"""
Algorithm Competition Assistant - 运行模式命令（跑完全部 / 只重跑失败 / 强制重新编译）

这三个模式以前只能靠改设置或手动一个个点，这里做成命令，方便挂到
命令面板与快捷键上。
"""

import os

import sublime
import sublime_plugin

from .core.cph_build_mode import (MODE_DEBUG, MODE_RELEASE, get_mode, toggle as toggle_build_mode,
                                  profiles_for_file, get_profile, set_profile)
from .core.cph_i18n import t
try:
    from .core.cph_views import run_view_for
except ImportError:
    # A partial upgrade may leave an OLD core/cph_views.py loaded.
    def run_view_for(window, source_file):
        if window is None or not source_file:
            return None
        want = os.path.normcase(os.path.normpath(source_file))
        for view in window.views():
            tagged = view.settings().get('cph_run_source')
            if tagged and os.path.normcase(os.path.normpath(tagged)) == want:
                return view
        for view in window.views():
            if (view.name() or '') == os.path.basename(source_file) + ' -run':
                return view
        return None

#: Palette captions are strings (a menu caption is static JSON and can
#: never follow the `language` setting), so they all start with the package
#: name. Same constant as cph_options.py - root modules may not import each
#: other, so it is repeated deliberately.
PREFIX = 'Algorithm Competition Assistant: '


def _is_run_view(view):
	"""The -run panel is a scratch view tagged with this setting."""
	return bool(view.settings().get('cph_run_view'))


def _paired_run_view(view, file_name):
	"""The run panel of this exact source file, if it is open."""
	return run_view_for(view.window(), file_name)


class _RunModeMixin(object):
	"""Dispatch a run with extra make_opd flags on the owning source view."""

	flags = {}

	def run(self, edit):
		view = self.view
		args = {'action': 'make_opd'}
		args.update(self.flags)

		if _is_run_view(view):
			# Invoked from inside the panel: reuse its session (source file,
			# limits, output mode) and just add the mode flag on top.
			args['load_session'] = True
			view.run_command('cph_test_manager', args)
			return

		if not view.file_name():
			sublime.status_message('[Algorithm Competition Assistant] ' + t('save_file_first'))
			return
		view.run_command('cph_view_tester', args)

	def is_enabled(self):
		return _is_run_view(self.view) or bool(self.view.file_name())


class CphRunAllTestsCommand(_RunModeMixin, sublime_plugin.TextCommand):
	"""Run every test, continuing past failures."""

	flags = {'run_all': True}


class CphRunFailedTestsCommand(_RunModeMixin, sublime_plugin.TextCommand):
	"""Re-run only the tests that are not AC yet (skips the accepted ones)."""

	flags = {'run_failed': True}


class CphRunForceRecompileCommand(_RunModeMixin, sublime_plugin.TextCommand):
	"""Run ignoring the compile cache (force a fresh compile)."""

	flags = {'force_compile': True}


class CphRunParallelCommand(_RunModeMixin, sublime_plugin.TextCommand):
	"""Judge every test at the same time with a small worker pool.

	Serial execution costs roughly the time limit times the number of tests
	when several of them time out; with the default 4 workers that drops to
	about a quarter. See core/cph_parallel and the `parallel_workers` setting.
	"""

	flags = {'parallel': True}


class CphRunCleanTestsCommand(_RunModeMixin, sublime_plugin.TextCommand):
	"""Wipe every saved sample, then run. Bound to its own shortcut so a
	clean run also works from a -run panel: clr_tests is forwarded through
	the re-dispatch and no longer overwritten by the restored session."""

	flags = {'clr_tests': True}



class CphSelectBuildProfileCommand(sublime_plugin.TextCommand):
	"""Select one named compiler configuration for the current source file."""

	def run(self, edit):
		view = self.view
		file_name = view.file_name()
		if not file_name:
			sublime.status_message('[Algorithm Competition Assistant] ' + t('save_file_first'))
			return
		profiles = profiles_for_file(file_name)
		if not profiles:
			sublime.status_message(t('build_profiles_missing'))
			return
		names = list(profiles.keys())
		current = get_profile(file_name)
		items = [[name, t('build_profile_current') if name == current else ''] for name in names]

		def choose(index):
			if index < 0 or index >= len(names):
				return
			selected = set_profile(file_name, names[index])
			sublime.status_message(t('build_profile_now', profile=selected))
			target = view if _is_run_view(view) else _paired_run_view(view, file_name)
			if target is not None:
				target.run_command('cph_test_manager', {'action': 'refresh_status'})

		window = view.window()
		if window is not None:
			window.show_quick_panel(items, choose)

	def is_enabled(self):
		return bool(self.view.file_name())


class CphToggleBuildModeCommand(sublime_plugin.TextCommand):
	"""Switch the compile command between release (-O2) and debug.

	Debug mode adds ``-g -fsanitize=undefined -fsanitize-trap=undefined
	-fno-omit-frame-pointer -D_GLIBCXX_ASSERTIONS`` and drops the
	optimisation, so a crash prints ``file:line`` and the detail view can jump
	straight to it. The trap form is deliberate: plain ``-fsanitize=undefined``
	needs libubsan at link time and ``-fsanitize=address,undefined`` needs both
	runtimes, so on toolchains that ship neither (MSYS2 mingw gcc: "ld.exe:
	cannot find -lubsan/-lasan") every debug build would fail once and fall
	back to a build with no UB detection. Trapping needs no runtime and still
	turns signed overflow and out-of-bounds array access into a non-zero exit
	code, and core/cph_gdb_trace.py recovers the line from the SIGILL. The
	assertion macro is what catches out-of-bounds ``std::vector`` access: that
	is undefined behaviour rather than a crash, so at ``-O2`` it prints garbage
	and exits 0 and the judge can only report WA. Release mode guarantees
	``-O2`` and removes the sanitizer and assertion flags again, so local
	timings mean something. The mode is remembered per source file in memory
	only - the user's settings file is never touched.
	"""

	def run(self, edit):
		view = self.view
		file_name = view.file_name()
		if not file_name:
			sublime.status_message('[Algorithm Competition Assistant] ' + t('save_file_first'))
			return
		profiles = profiles_for_file(file_name)
		if 'Release' in profiles and 'Debug' in profiles:
			mode = 'Debug' if get_profile(file_name) == 'Release' else 'Release'
			set_profile(file_name, mode)
			sublime.status_message(t('build_profile_now', profile=mode))
		elif profiles:
			# Custom profile set (e.g. Fast local / ASan): get_compile_cmd
			# ignores the legacy Debug/Release transform for named profiles,
			# so toggling would only change the label. Say that instead.
			sublime.status_message(
				'[Algorithm Competition Assistant] '
				+ t('build_profile_fixed', profile=get_profile(file_name)))
			return
		else:
			mode = toggle_build_mode(file_name)
			if mode == MODE_DEBUG:
				detail = t('build_mode_debug_detail')
			else:
				detail = t('build_mode_release_detail')
			sublime.status_message('[Algorithm Competition Assistant] '
								   + t('build_mode_now', mode=mode, detail=detail))

		# The compile cache key includes the command, so the next run
		# recompiles automatically; just refresh the panel's status label.
		target = view if _is_run_view(view) else _paired_run_view(view, file_name)
		if target is not None:
			target.run_command('cph_test_manager', {'action': 'refresh_status'})

	def is_enabled(self):
		return _is_run_view(self.view) or bool(self.view.file_name())

	def description(self):
		file_name = self.view.file_name()
		mode = get_mode(file_name) if file_name else MODE_RELEASE
		return PREFIX + t('opt_build_mode', mode=mode)


class CphTestMenuCommand(sublime_plugin.TextCommand):
	"""Pick a test and run / inspect / edit it without the mouse."""

	def run(self, edit):
		view = self.view
		if _is_run_view(view):
			view.run_command('cph_test_manager', {'action': 'show_test_menu'})
			return
		if not view.file_name():
			sublime.status_message('[Algorithm Competition Assistant] ' + t('save_file_first'))
			return
		view.run_command('cph_view_tester', {'action': 'make_opd'})

	def is_enabled(self):
		return _is_run_view(self.view) or bool(self.view.file_name())
