"""
Algorithm Competition Assistant - 对拍 (Stress Test) 功能
"""

import sublime
import sublime_plugin
import os
import random
import re
import shlex
import signal
import subprocess
import tempfile
import shutil
import threading
import time

from .core.cph_settings import (get_settings, load_all_tests, save_tests,
                                get_stress_files, set_stress_files,
                                usable_program, last_io_error, get_problem_io,
                                PACKAGE_NAME, settings_file, tests_lock)
from .core.cph_stats import record_stress
from .core.cph_tests_merge import merge_tests
from .core.cph_state import (register_stress_view, unregister_stress_view,
                             register_live, unregister_live,
                             register_temp_dir, unregister_temp_dir)
from .core.cph_target import context_menu_enabled, visible as context_menu_visible
from .core.cph_i18n import t
from .core.cph_verdict import (normalize_lines, outputs_equal,
                               is_crash_exit_code, looks_like_crash)
from .core.cph_build_mode import (get_mode as _build_mode,
                                  transform as _apply_build_mode,
                                  get_profile as _get_build_profile,
                                  profiles_for_file as _profiles_for_file)
from .core import cph_checker
from .core import cph_judge
from .core.cph_locks import LockedDict
from .core.cph_views import STRESS_FLAG, tag_plugin_view
from .core import cph_proc
from .Modules.ProcessManager import _LenientFormat
from .Modules.build_artifact import (output_path_from_compile_cmd,
                                     isolate_output, resolve_artifact,
                                     retarget_path, print_safe)


class _Aborted(Exception):
    """Raised when the user stops a stress test mid-round."""


# One session per stress run, keyed by the id of its output view. Several
# files can be stress tested at the same time; each gets its own page, its
# own scratch build directory and its own Stop.
_sessions = LockedDict()


def _new_session(user_file, std_file, gen_file, time_limit, max_rounds,
                 view_id=None):
    sess = {
        'running': True,
        'stop_requested': False,
        'std_file': std_file,
        'generator_file': gen_file,
        'user_file': user_file,
        'time_limit': time_limit,
        'max_rounds': max_rounds,
        'current_round': 0,
        'current_seed': None,
        # The program running right now, so Stop can kill it instead of
        # waiting out its time limit.
        'current_proc': None,
        # cph_state keys of the processes this run spawned, so finishing (or
        # unloading) can release both the tracking entry and the scratch dir.
        'live_keys': set(),
        # Scratch directory the stress binaries are built into.
        'build_root': None,
        'build_seq': 0,
        'last_diff': None,
        'last_counterexample': None,
        'stress_view_id': view_id,
    }
    if view_id is not None:
        # Never overwrite a live session on the same page: the old worker
        # would keep running with no entry left to stop it (an orphan holding
        # its .exe on Windows). Same source file is guaranteed by the page
        # identity, so a live one here is a bug or a race - stop it first.
        old = _sessions.get(view_id)
        if old is not None and old is not sess:
            old['stop_requested'] = True
            proc = old.get('current_proc')
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        _sessions[view_id] = sess
        register_stress_view(view_id, user_file=user_file)
    return sess


def _running_for(user_file):
    """The session currently stress testing this exact file, or None."""
    key = os.path.normcase(user_file or '')
    for sess in _sessions.values():
        if sess['running'] and                 os.path.normcase(sess.get('user_file') or '') == key:
            return sess
    return None


def _minimizing_for(user_file):
    """The session currently minimizing a counterexample for this file, or None.

    A minimizer is not a stress loop, but it writes to the same stress page
    and the same tests file. Starting a new run while it works mixed the two
    outputs and let the old worker's `minimizing` flag stay on a dead session.
    """
    key = os.path.normcase(user_file or '')
    for sess in _sessions.values():
        if sess.get('minimizing') and os.path.normcase(sess.get('user_file') or '') == key:
            return sess
    return None


def _running_sessions():
    return [s for s in _sessions.values() if s['running']]


def _session_for_view(view):
    """The session this view belongs to: its own page, or its source file."""
    sess = _sessions.get(view.id())
    if sess is not None:
        return sess
    file_name = view.file_name()
    if file_name:
        key = os.path.normcase(file_name)
        for sess in _sessions.values():
            if os.path.normcase(sess.get('user_file') or '') == key:
                return sess
    return None


#: Hints for the two programs a stress test needs, matched against the stem
#: of every source file next to the file under test.
_STD_HINTS = ('std', 'brute', 'bf', 'baoli', 'sol', 'standard', 'correct',
              'right', '暴力')
_GEN_HINTS = ('gen', 'data', 'maker', 'make', 'rand', 'random', 'generator',
              'shuju', '生成', '数据')

_FALLBACK_EXTS = ('cpp', 'cc', 'cxx')


def _source_extensions():
    """Every source extension the package knows how to run."""
    exts = set(_FALLBACK_EXTS)
    try:
        for entry in (get_settings().get('run_settings') or []):
            for ext in (entry.get('extensions') or []):
                exts.add(str(ext).lower().lstrip('.'))
    except Exception:
        pass
    return exts


def _candidate_files(directory, kind, exclude=()):
    """Files in `directory` that look like the std / generator program.

    Typing the path of std.cpp and gen.cpp by hand for every run was the
    slowest part of setting a stress test up, and both files almost always
    sit right next to the file under test.
    """
    hints = _STD_HINTS if kind == 'std' else _GEN_HINTS
    exts = _source_extensions()
    skip = set()
    for item in (exclude or ()):
        if item:
            skip.add(os.path.normcase(os.path.abspath(item)))
    hits = []
    try:
        names = sorted(os.listdir(directory))
    except Exception:
        return hits
    for name in names:
        full = os.path.join(directory, name)
        if not os.path.isfile(full):
            continue
        if os.path.splitext(name)[1].lower().lstrip('.') not in exts:
            continue
        if os.path.normcase(os.path.abspath(full)) in skip:
            continue
        # A 0-byte std.cpp is the placeholder every template leaves behind, not
        # a reference program: against it any output is a "counterexample".
        if not usable_program(full):
            continue
        stem = os.path.splitext(name)[0].lower()
        for hint in hints:
            if hint in stem:
                hits.append(full)
                break
    # `std.cpp` before `std_old.cpp`: the shortest matching name is the one
    # that was meant.
    hits.sort(key=lambda p: (len(os.path.basename(p)),
                             os.path.basename(p).lower()))
    return hits


def _remembered_file(settings, key):
    """A path from an earlier run, when it still exists."""
    path = settings.get(key) or ''
    if path and os.path.exists(path):
        return [path]
    return []


def _same_program(first, second):
    """True when both paths are the one and the same file.

    Windows answers the same file under a different drive letter case or
    spelling, so both sides go through normcase + abspath before comparing.
    """
    if not first or not second:
        return False
    try:
        return (os.path.normcase(os.path.abspath(first))
                == os.path.normcase(os.path.abspath(second)))
    except Exception:
        return False


#: How the two programs a stress test needs are found.
_FILES_SAME_DIR = 'same_dir'
_FILES_PICK_ONCE = 'pick_once'
_FILES_AUTO = 'auto'


def _files_mode(settings):
    """same_dir: only beside the source. pick_once: ask once per file, then
    remember. auto: the old search that also falls back to the global pair."""
    mode = str((settings or {}).get('stress_file_source', _FILES_PICK_ONCE)
               or '').strip().lower()
    return mode if mode in (_FILES_SAME_DIR, _FILES_PICK_ONCE, _FILES_AUTO) \
        else _FILES_PICK_ONCE


def _same_dir_pair(src_dir, user_file):
    """The std and the generator sitting next to the file under test.

    The first hit wins rather than "exactly one": _candidate_files sorts by
    shortest name, so `std.cpp` is preferred over `std_old.cpp` - the naming
    convention the whole package already relies on. Which two files were picked
    is printed in the status bar, so a folder with several candidates is not a
    silent choice.
    """
    std_hits = _candidate_files(src_dir, 'std', exclude=[user_file])
    gen_hits = _candidate_files(src_dir, 'gen', exclude=[user_file] + std_hits)
    return ((std_hits[0] if std_hits else None),
            (gen_hits[0] if gen_hits else None))


def _same_dir_miss_text(src_dir):
    return t('stress_same_dir_missing', dir=src_dir)


def _ask_pair(window, src_dir, std_hits, gen_hits, on_begin, ask):
    """Ask for std first and the generator second, with each step labelled.

    An empty candidate list is not a dead end: _pick_file then opens the
    system dialog, starting in the folder of the file under test.
    """
    def pick_gen(std_file):
        _pick_file(window, src_dir, t('choose_generator_file'),
                   [g for g in gen_hits
                    if os.path.normcase(g) != os.path.normcase(std_file)],
                   lambda gen_file: on_begin(std_file, gen_file), ask=ask)

    _pick_file(window, src_dir, t('choose_std_file'), std_hits, pick_gen, ask=ask)


_PS_OPEN_FILE = """
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -AssemblyName System.Windows.Forms
# The dialog looked soft and low-resolution on a scaled display because
# powershell.exe is not DPI-aware: Windows renders the whole window at 100%
# and stretches the bitmap. Declaring per-monitor awareness before any window
# exists makes the common dialog draw at the panel's native resolution.
# Every step is optional - on a host without the compiler or the API the
# dialog still opens, just as soft as before.
Add-Type -Namespace 'Native' -Name 'Dpi' -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
[DllImport("shcore.dll")] public static extern int SetProcessDpiAwareness(int awareness);
[DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr value);
'@
try {{ [void][Native.Dpi]::SetProcessDpiAwarenessContext([IntPtr](-4)) }} catch {{}}
try {{ [void][Native.Dpi]::SetProcessDpiAwareness(4) }} catch {{}}
try {{ [void][Native.Dpi]::SetProcessDPIAware() }} catch {{}}
$dir = [System.Text.Encoding]::UTF8.GetString(
    [System.Convert]::FromBase64String('{dir}'))
$title = [System.Text.Encoding]::UTF8.GetString(
    [System.Convert]::FromBase64String('{title}'))
$dlg = New-Object System.Windows.Forms.OpenFileDialog
if ($dir) {{ $dlg.InitialDirectory = $dir }}
$dlg.Title = $title
$dlg.CheckFileExists = $true
$dlg.Filter = 'Source files (*.cpp;*.cc;*.cxx)|*.cpp;*.cc;*.cxx|All files (*.*)|*.*'
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.WindowState = 'Minimized'
$owner.ShowInTaskbar = $false
$owner.Show()
$res = $dlg.ShowDialog($owner)
$owner.Dispose()
if ($res -eq [System.Windows.Forms.DialogResult]::OK) {{
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    Write-Output $dlg.FileName
}}
"""


def _native_pick(window, start_dir, title, on_done, on_fallback):
    """The system file dialog, opened in the source file's directory.

    Runs on a worker thread: the dialog can stay open for as long as the user
    likes, and Sublime must not freeze while it does.
    """
    if sublime.platform() != 'windows':
        return False
    import base64
    try:
        script = _PS_OPEN_FILE.format(
            dir=base64.b64encode(start_dir.encode('utf-8')).decode('ascii'),
            title=base64.b64encode(title.encode('utf-8')).decode('ascii'))
        encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    except Exception:
        return False
    argv = ['powershell', '-NoProfile', '-STA', '-EncodedCommand', encoded]

    def worker():
        picked = ''
        try:
            proc = cph_proc.popen(argv, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE,
                                  startupinfo=cph_proc.hidden_startupinfo())
            out, _err = proc.communicate()
            text = (out or b'').decode('utf-8', 'replace').strip()
            if text:
                picked = text.splitlines()[0].strip()
        except Exception:
            picked = ''

        def finish():
            if picked and os.path.exists(picked):
                on_done(picked)
            else:
                on_fallback()
        sublime.set_timeout(finish, 0)

    thread = threading.Thread(target=worker)
    thread.daemon = True
    thread.start()
    return True


def _titled_panel(window, title, items, on_select):
    """A quick panel that states which file it is asking for.

    Sublime gives a quick panel no header, and the stress flow opens two of
    them in a row (std, then the generator), so the list of file names looked
    identical either way. The question is put in as the first row: choosing it
    re-opens the same panel instead of picking anything.
    """
    rows = [title] + list(items)

    def select(index):
        if index < 0:
            return
        if index == 0:
            _titled_panel(window, title, items, on_select)
            return
        on_select(index - 1)

    window.show_quick_panel(rows, select)


def _browse_panel(window, directory, title, on_done):
    """Walk the file system with a quick panel, starting at `directory`."""
    exts = _source_extensions()

    def show(path):
        dirs = []
        files = []
        try:
            names = sorted(os.listdir(path))
        except Exception:
            names = []
        for name in names:
            full = os.path.join(path, name)
            if os.path.isdir(full):
                dirs.append(full)
            elif os.path.splitext(name)[1].lower().lstrip('.') in exts:
                files.append(full)
        entries = list(dirs) + list(files)
        items = [t('stress_browse_up')]
        items += [os.path.basename(d) + '/' for d in dirs]
        items += [os.path.basename(f) for f in files]

        def on_select(index):
            if index < 0 or index >= len(items):
                return
            target = None if index == 0 else entries[index - 1]
            if target is None:
                parent = os.path.dirname(path.rstrip(os.sep))
                show(parent or path)
            elif os.path.isdir(target):
                show(target)
            else:
                on_done(target)

        _titled_panel(window, title, items, on_select)

    show(directory)


def _path_panel(window, start_dir, title, on_done):
    """Type a path into a Sublime input panel, pre-filled with the directory.

    The panel opens holding the directory of the file under test (plus its
    trailing separator), so using a differently named std / generator - or
    rotating several - is a matter of typing the file name. Typing a folder
    name and pressing enter moves the panel into that folder; Esc cancels.
    """
    initial = start_dir or ''
    if initial:
        initial = os.path.abspath(initial)
        if os.path.basename(initial):
            # A drive root ("C:\") already ends with its separator.
            initial += os.sep

    def accept(value):
        path = (value or '').strip().strip('"').strip("'")
        if not path:
            # Nothing typed: reopen the panel instead of failing silently.
            _path_panel(window, start_dir, title, on_done)
            return
        if not os.path.isabs(path) and start_dir:
            path = os.path.join(start_dir, path)
        path = os.path.expanduser(path)
        try:
            path = os.path.abspath(path)
            is_dir = os.path.isdir(path)
            exists = os.path.exists(path)
        except Exception:
            is_dir = exists = False
        if is_dir:
            # Stepping into a typed folder: reopen the panel inside it.
            _path_panel(window, path, title, on_done)
        elif exists:
            on_done(path)
        else:
            sublime.error_message(t('file_not_found') + ': ' + path)
            # Reopen with the same starting point so a typo can be fixed
            # without going through the whole flow again.
            _path_panel(window, start_dir, title, on_done)

    # The callback must not be named `on_done`: that name would shadow the
    # parameter and turn the `on_done(path)` call into infinite recursion.
    window.show_input_panel(title, initial, accept, None, None)


def _typed_or_browse(window, start_dir, title, on_done):
    """The system dialog was cancelled (or there is none): offer both ways.

    The typed-path panel comes first: it starts at the source directory, so
    picking any file is one word of typing rather than a dialog hunt.
    """
    items = [t('stress_type_path'), t('stress_browse_more')]

    def on_select(index):
        if index == 0:
            _path_panel(window, start_dir, title, on_done)
        elif index == 1:
            _browse_panel(window, start_dir, title, on_done)

    _titled_panel(window, title, items, on_select)


def _open_file_dialog(window, start_dir, title, on_done):
    """Pick a file: the system dialog where there is one, a panel otherwise.

    Every path also reaches the typed-path panel, pre-filled with the source
    directory; "panel" skips the system dialog and starts there right away.
    """
    mode = str(get_settings().get('stress_file_picker', 'auto') or 'auto').lower()

    # A modal system dialog covers the Sublime window, so the status bar and
    # the console repeat what the caption asks. Two dialogs in a row used to
    # be indistinguishable from behind them.
    sublime.status_message('Algorithm Competition Assistant: ' + title)
    print('[Algorithm Competition Assistant] %s' % title)

    def fallback():
        _typed_or_browse(window, start_dir, title, on_done)

    if mode == 'panel':
        _path_panel(window, start_dir, title, on_done)
        return
    if mode in ('auto', 'native'):
        if _native_pick(window, start_dir, title, on_done, fallback):
            return
    fallback()


def _pick_file(window, start_dir, title, candidates, on_done, ask=False):
    """One file: an exact hit is used silently, otherwise ask.

    `ask` (the "with options" flow) shows the choice even for a single hit,
    with a typed-path entry for any file name the naming hints do not know.
    """
    if len(candidates) == 1 and not ask:
        on_done(candidates[0])
        return
    if candidates:
        items = [os.path.basename(c) for c in candidates]
        items.append(t('stress_type_path'))
        items.append(t('stress_browse_more'))

        def on_select(index):
            if index < 0 or index >= len(items):
                return
            if index < len(candidates):
                on_done(candidates[index])
            elif index == len(candidates):
                _path_panel(window, start_dir, title, on_done)
            else:
                _open_file_dialog(window, start_dir, title, on_done)
        _titled_panel(window, title, items, on_select)
        return
    _open_file_dialog(window, start_dir, title, on_done)


#: Setting carrying the full source path on a stress page. Without it two
#: open main.cpp files shared one page: the second run cleared the first one's
#: output and overwrote its session, leaving the old worker unstoppable.
STRESS_SOURCE = STRESS_FLAG


def _stress_tag(view):
    try:
        return view.settings().get(STRESS_SOURCE)
    except Exception:
        return None


def _open_stress_view(view, user_file):
    """Open (or reuse) the stress page of this exact source file."""
    window = view.window()
    wanted = os.path.basename(user_file) + ' -stress'
    want = os.path.normcase(os.path.abspath(user_file))
    stress_view = None
    for v in window.views():
        tagged = _stress_tag(v)
        if tagged:
            if os.path.normcase(tagged) == want:
                stress_view = v
                break
        elif v.name() == wanted:
            # Legacy page from an older session (no tag). Reuse it only when
            # its session is absent or really belongs to this file.
            sess = _sessions.get(v.id())
            if sess is None or os.path.normcase(
                    sess.get('user_file') or '') == want:
                stress_view = v
                break

    if stress_view is None:
        stress_view = window.new_file()
        stress_view.set_name(wanted)
        stress_view.set_scratch(True)
        stress_view.run_command('set_setting', {'setting': 'word_wrap', 'value': True})
        stress_view.run_command('set_setting', {'setting': 'fold_buttons', 'value': False})
        stress_view.run_command('set_setting', {'setting': 'line_numbers', 'value': False})
    tag_plugin_view(stress_view, 'stress',
                    value=os.path.normcase(os.path.abspath(user_file)))

    window.focus_view(stress_view)
    stress_view.run_command('select_all')
    stress_view.run_command('left_delete')
    return stress_view


def _launch(view, user_file, std_file, gen_file, time_limit, max_rounds):
    window = view.window()
    if window is None:
        return
    stress_view = _open_stress_view(view, user_file)
    sess = _new_session(user_file, std_file, gen_file, time_limit, max_rounds,
                        view_id=stress_view.id())

    sublime.status_message(t('stress_running'))

    worker = threading.Thread(target=_run_stress_loop, args=(sess,))
    worker.daemon = True
    worker.start()


class CphStartStressTestCommand(sublime_plugin.TextCommand):
    def is_visible(self, event=None, **kwargs):
        """Context menu: only offered where stress testing makes sense."""
        return context_menu_visible(self.view, event)

    def run(self, edit, choose=False):
        _start_flow(self.view, choose)


class CphStressWithOptionsCommand(sublime_plugin.TextCommand):
    """Stress test with the files and the limits chosen by hand.

    The plain command picks std/gen next to the file under test and uses the
    configured limits; this one always asks, for the times the guess is wrong
    or the round count has to change.
    """

    def is_visible(self, event=None, **kwargs):
        if event is not None and not context_menu_enabled():
            return False
        return True

    def run(self, edit):
        _start_flow(self.view, True)


def _begin_stress(view, user_file, std_file, gen_file, choose=False):
    if not std_file or not os.path.exists(std_file):
        sublime.error_message(t('file_not_found') + ': ' + str(std_file))
        return
    if not gen_file or not os.path.exists(gen_file):
        sublime.error_message(t('file_not_found') + ': ' + str(gen_file))
        return
    # Comparing a program with itself passes every round, which reads like
    # a clean result and means nothing - and "itself" includes the file
    # under test, which the manual pickers were happy to hand back.
    clash = None
    if _same_program(std_file, gen_file):
        clash = std_file
    elif _same_program(std_file, user_file):
        clash = std_file
    elif _same_program(gen_file, user_file):
        clash = gen_file
    if clash:
        sublime.error_message(t('stress_same_file',
                                file=os.path.basename(clash)))
        _start_flow(view, True)
        return
    # Stress feeds every round through a pipe. A problem that is judged from
    # add.in / add.out would therefore read a file that is not there and
    # print nothing - and since std and the generator get the same empty
    # treatment, every round would "agree". A run that reports "1000 rounds
    # all consistent" having compared nothing is the exact failure mode this
    # batch exists to remove, so it is refused instead of being run.
    io_spec = get_problem_io(user_file)
    if (io_spec or {}).get('mode') == 'files':
        sublime.error_message(t('stress_files_mode_refused',
                                input=io_spec.get('input') or '',
                                output=io_spec.get('output') or ''))
        return
    # per problem file, and nowhere else. This used to also write the pair
    # into stress_std_file / stress_generator_file, which turned the last
    # problem's files into the default for every later one: a fresh problem
    # then "stress tested" against another problem's std and generator,
    # without a dialog and without a hint on screen.
    set_stress_files(user_file, std_file, gen_file)

    try:
        time_limit = float(get_settings().get('stress_time_limit_seconds', 2) or 2)
    except (TypeError, ValueError):
        time_limit = 2.0
    if time_limit <= 0:
        # 0 (or a negative value, or the string "0", which the `or 2`
        # above cannot see through) reached the run loop as "no deadline":
        # one looping round then hung the whole session with nothing on
        # screen to say why. Clamp like the generator limit does.
        time_limit = 2.0
    try:
        max_rounds = int(get_settings().get('stress_max_rounds', 1000) or 1000)
    except (TypeError, ValueError):
        max_rounds = 1000
    # A negative/zero max (the `or 1000` above cannot catch -1) made the
    # loop run zero times and report a bogus "all timeout"; an enormous
    # value with no wall-clock cap ran forever. Clamp once, here, so both
    # the choose and the direct path get the same bound.
    max_rounds = _clamp_rounds(max_rounds)

    if choose:
        ask_limits(window, user_file, std_file, gen_file, time_limit,
                   max_rounds, view)
        return
    sublime.status_message('%s: %s / %s'
                           % (PACKAGE_NAME,
                              os.path.basename(std_file),
                              os.path.basename(gen_file)))
    _launch(view, user_file, std_file, gen_file, time_limit, max_rounds)


def _start_flow(view, choose=False):
    user_file = view.file_name()
    if not user_file:
        # The stress page is a scratch view and it takes focus when a run
        # starts, so pressing the key again used to answer "save the file
        # first" instead of restarting the test of its own file.
        sess = _sessions.get(view.id())
        if sess and sess.get('user_file') and os.path.exists(sess['user_file']):
            user_file = sess['user_file']
    if not user_file:
        sublime.error_message(t('save_file_first'))
        return

    # Re-entrancy guard, per file: a second Start for the same file used to
    # silently overwrite the state of the loop that is still running. Other
    # files are free to start their own run next to it.
    if _running_for(user_file):
        sublime.status_message('Algorithm Competition Assistant: ' + t('stress_already_running'))
        return
    if _minimizing_for(user_file):
        sublime.status_message('Algorithm Competition Assistant: ' + t('stress_minimize_stop_first'))
        return

    window = view.window()
    if window is None:
        return
    settings = sublime.load_settings(settings_file)

    # Where std and the generator come from. `pick_once` asks the first time
    # for this file and remembers the answer beside its test data; `same_dir`
    # never asks and only accepts a pair found next to the source; `auto` is
    # the old search (folder, then what was used last time, then ask).
    mode = _files_mode(get_settings())
    src_dir = os.path.dirname(user_file)
    remembered = get_stress_files(user_file) if mode == _FILES_PICK_ONCE \
        else (None, None)

    def begin(std_file, gen_file):
        _begin_stress(view, user_file, std_file, gen_file, choose)

    if remembered[0] and remembered[1]:
        begin(remembered[0], remembered[1])
        return

    if mode == _FILES_SAME_DIR:
        std_file, gen_file = _same_dir_pair(src_dir, user_file)
        if std_file and gen_file:
            begin(std_file, gen_file)
            return
        # Nothing to fall back to without asking, and asking is exactly what
        # this mode refuses - so say where it looked, then let the user point
        # at the files instead of leaving a key press with no way forward.
        sublime.error_message(_same_dir_miss_text(src_dir))
        _ask_pair(window, src_dir, [], [], begin, True)
        return

    if mode == _FILES_PICK_ONCE:
        std_file, gen_file = _same_dir_pair(src_dir, user_file)
        if std_file and gen_file:
            begin(std_file, gen_file)
            return
        # Nothing complete beside the source: ask. The partial same-folder hit
        # and the last pair used anywhere are offered as the first rows, but a
        # single candidate is NOT an automatic answer here - that shortcut is
        # what ran a new problem against the previous problem's std and
        # generator. One Enter press costs nothing; a wrong reference program
        # costs the conclusion of the whole stress run.
        std_hits = [std_file] if std_file \
            else _remembered_file(settings, 'stress_std_file')
        gen_hits = [gen_file] if gen_file \
            else _remembered_file(settings, 'stress_generator_file')
        _ask_pair(window, src_dir, std_hits, gen_hits, begin, True)
        return

    # Look next to the file under test first: that is where the std and the
    # generator of *this* problem live. Only then fall back to a pair the user
    # pinned by hand in stress_std_file / stress_generator_file - the plugin
    # itself stopped writing those keys on purpose (a fresh problem then ran
    # against the previous problem's files), so they are usually empty and the
    # flow ends up asking.
    std_hits = _candidate_files(src_dir, 'std', exclude=[user_file])
    if not std_hits:
        std_hits = _remembered_file(settings, 'stress_std_file')
    gen_hits = _candidate_files(src_dir, 'gen', exclude=[user_file] + std_hits)
    if not gen_hits:
        gen_hits = _remembered_file(settings, 'stress_generator_file')

    if choose or len(std_hits) != 1 or len(gen_hits) != 1:
        _ask_pair(window, src_dir, std_hits, gen_hits, begin, choose)
        return

    begin(std_hits[0], gen_hits[0])


def _to_number(text, kind, default):
    try:
        return kind(text)
    except (TypeError, ValueError):
        return default


#: An unbounded round count turned one bad setting ("-1", or a huge value)
#: into either an instant "all timeout" report or an endless run: with no
#: wall-clock cap configured, range(1, max_rounds + 1) really ran forever.
_MAX_ROUNDS_CAP = 1000000


def _clamp_rounds(rounds):
    """Round count actually used by a run: always a positive, bounded int."""
    try:
        n = int(rounds)
    except (TypeError, ValueError):
        n = 1000
    return max(1, min(n, _MAX_ROUNDS_CAP))


def ask_limits(window, user_file, std_file, gen_file, time_limit, max_rounds,
               view):
    def make_on_rounds(limit):
        def on_rounds(value):
            rounds = _to_number((value or '').strip(), int, max_rounds)
            rounds = _clamp_rounds(rounds)
            _launch(view, user_file, std_file, gen_file, limit, rounds)
        return on_rounds

    def on_limit(value):
        limit = _to_number((value or '').strip(), float, time_limit)
        if limit <= 0:
            limit = time_limit
        # Close over the time limit the user just typed: passing the ORIGINAL
        # time_limit here made the "custom time limit" input a no-op.
        window.show_input_panel(t('stress_max_rounds') + ':', str(max_rounds),
                                make_on_rounds(limit), None, None)

    window.show_input_panel(t('stress_time_limit') + ' (seconds):',
                            str(time_limit), on_limit, None, None)


class CphStopStressTestCommand(sublime_plugin.TextCommand):
    def is_visible(self, event=None, **kwargs):
        """Only offer 'Stop stress test' while a stress test is running.

        This one is a state gate rather than a file-context gate, so it stays
        correctly hidden in the View menu and the command palette too.
        """
        if event is not None and not context_menu_enabled():
            return False
        return bool(_running_sessions())

    def run(self, edit):
        # The Stop key is bound to the stress page only, so on that page it
        # stops exactly the run the user is looking at.
        sess = _session_for_view(self.view)
        if sess is None:
            running = _running_sessions()
            if len(running) == 1:
                sess = running[0]
            elif running:
                sublime.status_message(
                    'Algorithm Competition Assistant: ' + t('stress_multi_running', n=len(running)))
                return
            else:
                sublime.status_message(
                    'Algorithm Competition Assistant: ' + t('stress_none_running'))
                return
        if sess['running']:
            sess['stop_requested'] = True
            proc = sess.get('current_proc')
            if proc is not None:
                # Kill the program that is running right now instead of
                # waiting for the round's time limit to expire: with a 10s
                # generator limit, "stop" looked like it did nothing.
                killer = threading.Thread(target=_kill_tree, args=(proc,))
                killer.daemon = True
                killer.start()
            sublime.status_message('Algorithm Competition Assistant: ' + t('process_terminated'))
        else:
            # This run is already over; clear anything it left behind so
            # starting works again.
            _finish_stress(sess)
            sublime.status_message(
                'Algorithm Competition Assistant: ' + t('stress_none_running'))


def _lang_entry(file):
    """run_settings entry matching this file, or None."""
    run_settings = sublime.load_settings(settings_file) \
        .get('run_settings') or []
    ext = os.path.splitext(file)[1][1:]
    for entry in run_settings:
        if ext in (entry.get('extensions') or []):
            return entry
    return None


def _format_cmd(template, file, drop_args=True):
    src_dir = os.path.dirname(file)
    base = os.path.splitext(os.path.basename(file))[0]
    cmd = template or ''
    # optional multi-file placeholders are meaningless for stress programs
    cmd = cmd.replace('{extra_sources}', '').replace('{include_dirs}', '')
    if drop_args:
        cmd = cmd.replace('{args}', '')
    # Exactly the placeholders ProcessManager.format_command() knows, and
    # just as lenient. {file} is a documented placeholder, and the main Run
    # path accepts it, while stress used to abort with KeyError: 'file'; a
    # misspelled name must only warn (doctor reports it) instead of killing
    # the run.
    values = _LenientFormat({
        'file': os.path.basename(file),
        'source_file': file,
        'source_file_dir': src_dir,
        'file_name': base,
        'args': '',
    })
    return cmd.format_map(values)


_QUOTED_OR_PLAIN = re.compile(r'("[^"]*"|\'[^\']*\')')
_LOCAL_DEFINE = re.compile(r'(^|\s)-D(?:LOCAL|DEBUG)(?=\s|$)')


def _strip_local_define(cmd):
    """Drop -DLOCAL (and -DDEBUG) from a stress build command.

    Those defines switch the user's own template into local judging mode:
    `#ifdef LOCAL` blocks read from files or print debug output. During a
    stress run that output goes into a pipe nobody reads and slows every
    single round, so the stress binaries are built without them. The main
    Run path keeps the user's command exactly as configured.
    """
    parts = _QUOTED_OR_PLAIN.split(cmd)
    for i in range(0, len(parts), 2):
        parts[i] = _LOCAL_DEFINE.sub(r'\1', parts[i])
    return ''.join(parts).strip()


def _compile_program(file, time_limit=30, sess=None):
    """Build a stress-test program using the SAME config as the main flow.

    Previously this was hardcoded to `g++ -std=c++11 -O2`, so the stress
    binary could differ from what the judge-like runner actually builds.

    Returns (ok, path, reason): `reason` is a short explanation for the
    panel when the build failed, instead of a bare "failed to compile".
    """
    entry = _lang_entry(file)
    if entry is None:
        print_safe('[Algorithm Competition Assistant] stress: no run_settings entry for %s' % file)
        return False, None, 'no run_settings entry for this file type'

    if not os.path.exists(file):
        # The compiler only says "No such file or directory" for this, which
        # looks like a broken path rather than an unsaved buffer.
        return False, None, 'the file is not on disk (save it first)'

    src_dir = os.path.dirname(file)
    base = os.path.splitext(os.path.basename(file))[0]
    profile_name = _get_build_profile(file)
    profile = (_profiles_for_file(file) or {}).get(profile_name)
    template = None
    using_profile = False
    if isinstance(profile, str):
        template, using_profile = profile, True
    elif isinstance(profile, dict):
        commands = profile.get('compile_cmds') or {}
        preference = str(get_settings().get('compiler_preference', 'auto') or 'auto').lower()
        if preference not in ('auto', 'gcc', 'clang', 'msvc'):
            preference = 'auto'
        order = ([preference] if preference != 'auto' else ['gcc', 'clang', 'msvc'])
        order += [name for name in ('gcc', 'clang', 'msvc') if name not in order]
        executables = {'gcc': ('g++', 'gcc'), 'clang': ('clang++', 'clang'),
                       'msvc': ('cl',)}
        for compiler in order:
            candidate = commands.get(compiler)
            if not candidate:
                continue
            available = any(shutil.which(exe) for exe in executables.get(compiler, ()))
            if preference != 'auto' or available:
                template, using_profile = candidate, True
                break
        if template is None:
            template = profile.get('compile_cmd')
            using_profile = template is not None
    if not using_profile:
        template = entry.get('compile_cmd')
    if not template:
        # no compile_cmd: the run command is the entry point
        return True, file, ''

    cmd = _format_cmd(template, file)
    cmd = _strip_local_define(cmd)
    # Named profiles are complete commands; only legacy entries use the
    # separate Release/Debug transform.
    if not using_profile:
        cmd = _apply_build_mode(cmd, _build_mode(file))
    # Build into a scratch directory: the same .exe is the one the user
    # rebuilds by hand, and running it for thousands of rounds made that
    # rebuild fail with "Permission denied" until the run was over.
    out_dir = _build_dir(sess)
    exe_path = None
    if out_dir:
        cmd, exe_path = isolate_output(cmd, out_dir)
    if not exe_path:
        # No -o in the command: a custom entry with no compile artifact.
        # There is no artifact to verify or execute; the run
        # command is the entry point (see _program_command). Treating
        # the fallback as an executable made such entries fail with
        # "produced no Main.exe" (Windows) or try to run a .class (POSIX).
        if output_path_from_compile_cmd(cmd) is None:
            return True, file, ''
        exe_path = output_path_from_compile_cmd(cmd)
        if not os.path.isabs(exe_path):
            exe_path = os.path.join(src_dir, exe_path)
    artifact_dir = os.path.dirname(exe_path) or src_dir

    started_at = time.time()
    try:
        rc, out, err = _popen_capture(
            cmd, src_dir, shell=True, timeout=time_limit,
            abort=(lambda: sess['stop_requested']) if sess is not None else None,
            sess=sess)
        if rc != 0:
            print_safe('[Algorithm Competition Assistant] Compile error in %s:\n%s' % (file, err))
            detail = (err or out or '').strip().splitlines()
            return False, None, ('compiler exit code %s%s'
                                 % (rc, (': ' + detail[0][:200]) if detail else ''))
        # A successful compile that wrote nothing (or wrote a different name
        # than the one asked for) used to fail later as "cannot run"; check
        # now so the message points at the real problem.
        real = resolve_artifact(exe_path, artifact_dir, started_at)
        if real is None:
            print_safe('[Algorithm Competition Assistant] stress: %s compiled but %r is missing'
                       % (file, os.path.basename(exe_path)))
            return False, None, ('the compiler produced no %s'
                                 % os.path.basename(exe_path))
        if real != exe_path:
            print_safe('[Algorithm Competition Assistant] stress: binary of %s is %r on disk'
                       % (base, os.path.basename(real)))
        return True, real, ''
    except _Aborted:
        # Stopped while the compiler was running: say the run was stopped,
        # not that the program failed to build.
        raise
    except Exception as e:
        print_safe('[Algorithm Competition Assistant] Compile error: %s' % str(e))
        return False, None, str(e)[:200]


def _track_proc(sess, proc):
    """Register a round's process so unloading the plugin reaps it.

    The stress worker is a daemon thread: Sublime does not wait for it when
    the package unloads, so an upgrade or a .py edit on a folder install used
    to leave the current round's program - and the scratch directory it writes
    into - behind. On Windows that orphan then holds its own .exe open.
    """
    if sess is None or proc is None:
        return
    key = 'stress:%s:%s' % (sess.get('stress_view_id'), getattr(proc, 'pid', '?'))
    try:
        sess.setdefault('live_keys', set()).add(key)
        register_live(key, lambda p=proc: p.poll() is None,
                      lambda p=proc: _kill_tree(p))
    except Exception as e:
        print('[Algorithm Competition Assistant] stress child not tracked: %s' % e)


def _kill_tree(proc):
    """Kill a stress child and every process in its isolated process group."""
    try:
        pid = proc.pid
    except Exception:
        return
    if pid is None:
        return
    if sublime.platform() == 'windows':
        # taskkill addresses a PID, so never target it after the leader exited.
        try:
            if proc.poll() is not None:
                return
        except Exception:
            pass
        try:
            killer = subprocess.Popen(
                ['taskkill', '/F', '/T', '/PID', str(pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                startupinfo=cph_proc.hidden_startupinfo())
            killer.wait(timeout=3)
            return
        except Exception:
            pass
    else:
        # A shell can exit while a descendant in its process group keeps
        # running. poll() on the leader is not a reliable group-liveness test.
        try:
            os.killpg(pid, signal.SIGKILL)
            return
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def _capture_limit():
    """Bytes one stress program's stream may buffer (0/unset -> 64 MB).

    The normal run path clamps at max_output_bytes, but the stress loop used
    to append every chunk forever: a generator or solution in a print loop
    could exhaust the plugin host's memory inside its own time limit. The
    cap is larger when the setting is 0 ("unlimited") because a stress run
    still needs a bound; it is about memory safety, not judging.
    """
    try:
        limit = int(get_settings().get('max_output_bytes', 8388608) or 0)
    except (TypeError, ValueError):
        limit = 8388608
    if limit <= 0:
        limit = 64 * 1024 * 1024
    return limit


def _drain(stream, sink, sess=None, limit=None):
    total = 0
    capped = False
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            total += len(chunk)
            if limit and total > limit:
                # Keep draining the pipe (the program must not block on a full
                # buffer), but stop growing the list. The round is abandoned
                # before its truncated bytes are compared; see
                # _capture_truncated().
                capped = True
                continue
            sink.append(chunk)
    except Exception:
        pass
    finally:
        if capped and sess is not None:
            sess['capture_truncated'] = True


def _capture_truncated(sess):
    """Pop the per-round truncation flag and tell the user why we stopped."""
    if sess is None:
        return False
    if not sess.pop('capture_truncated', False):
        return False
    limit = _capture_limit()
    sublime.set_timeout(
        lambda: _append_stress(
            sess, '\n[Algorithm Competition Assistant] ' + t(
                'stress_output_too_large', limit=limit) + '\n'), 0)
    return True


def _feed(proc, data):
    try:
        proc.stdin.write(data)
        proc.stdin.flush()
    except Exception:
        pass
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass


def _communicate_abortable(proc, data, timeout, abort, sess=None):
    """Read a program's output while staying able to kill it early.

    Popen.communicate(timeout) cannot do this: it kills the process itself as
    soon as the timeout expires and cannot be resumed, so pressing Stop had
    to wait out the whole time limit of the round that was running. Draining
    the pipes on reader threads and polling the process keeps the decision
    here. Raises subprocess.TimeoutExpired / _Aborted.
    """
    out_parts = []
    err_parts = []
    threads = []
    limit = _capture_limit()
    if proc.stdout is not None:
        th = threading.Thread(target=_drain,
                              args=(proc.stdout, out_parts, sess, limit))
        th.daemon = True
        th.start()
        threads.append(th)
    if proc.stderr is not None:
        th = threading.Thread(target=_drain,
                              args=(proc.stderr, err_parts, sess, limit))
        th.daemon = True
        th.start()
        threads.append(th)
    feeder = None
    if data is not None and proc.stdin is not None:
        feeder = threading.Thread(target=_feed, args=(proc, data))
        feeder.daemon = True
        feeder.start()

    deadline = (time.monotonic() + timeout) if timeout and timeout > 0 else None
    timed_out = False
    aborted = False
    while True:
        try:
            # wait(timeout) returns the instant the child dies; the old
            # poll() + sleep(0.02) kept every round alive ~10-20 ms per
            # process past its real exit (three programs per round, so
            # ~30-60 s of pure sleep over a 1000-round session).
            proc.wait(timeout=0.05)
            break
        except subprocess.TimeoutExpired:
            pass
        if abort is not None and abort():
            aborted = True
            _kill_tree(proc)
            break
        if deadline is not None and time.monotonic() >= deadline:
            timed_out = True
            _kill_tree(proc)
            break
    for th in threads:
        th.join(timeout=2)
    if feeder is not None:
        feeder.join(timeout=2)
    if timed_out:
        raise subprocess.TimeoutExpired(getattr(proc, 'args', ''), timeout)
    if aborted:
        raise _Aborted()
    return b''.join(out_parts), b''.join(err_parts)


def _popen_capture(cmd, cwd, input_text=None, shell=False, timeout=30, env=None,
                   abort=None, sess=None):
    """Run a command and capture its output as text.

    Uses Popen instead of subprocess.run: Sublime's plugin host is Python
    3.3, which has no subprocess.run (3.5+) and no text/encoding arguments
    (3.6/3.7+). Raises subprocess.TimeoutExpired on timeout, _Aborted when
    `abort()` turns true while the command is still running.
    """
    if env:
        # Extra variables (the stress seed) on top of the inherited ones.
        merged = dict(os.environ)
        merged.update(env)
    else:
        merged = None
    proc = cph_proc.popen(
        cmd,
        cwd=cwd,
        shell=shell,
        env=merged,
        stdin=subprocess.PIPE if input_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        startupinfo=cph_proc.hidden_startupinfo(),
        start_new_session=(os.name != 'nt')
    )
    if sess is not None:
        sess['current_proc'] = proc
        _track_proc(sess, proc)
    data = input_text.encode('utf-8', 'replace') if isinstance(input_text, str) else input_text
    # P1 (docs/REFACTOR_SPEC.md sec 2): stress used to run without any
    # memory sampling. The sampler reads the OS peak (Windows
    # PeakWorkingSetSize / POSIX VmHWM), so even a short program gets its
    # real peak; the value lands on the session for the round's judge.
    sampler = None
    if sess is not None:
        try:
            from .Modules.memprobe import MemorySampler, bytes_to_mb
            sampler = MemorySampler(proc.pid)
            sampler.start()
        except Exception:
            sampler = None
    try:
        out, err = _communicate_abortable(proc, data, timeout, abort, sess=sess)
    finally:
        if sess is not None:
            sess['current_proc'] = None
        if sampler is not None:
            try:
                peak = sampler.stop()
                sess['last_memory_mb'] = bytes_to_mb(peak) if peak else None
            except Exception:
                pass
    # Use the same utf-8 -> console-codepage fallback as the run and checker
    # paths: a Chinese Windows generator printing GBK used to become
    # replacement chars here, and the bytes saved as the "correct" sample
    # then never matched a later run decoded differently.
    return (proc.returncode,
            cph_checker.decode_output(out or b''),
            cph_checker.decode_output(err or b''))


def _program_argv(file):
    """Command line to run a program, taken from run_settings.run_cmd."""
    entry = _lang_entry(file)
    if entry is None:
        return None
    run_cmd = entry.get('run_cmd')
    if not run_cmd:
        return None
    cmd = _format_cmd(run_cmd, file)
    windows = (sublime.platform() == 'windows')
    try:
        parts = shlex.split(cmd, posix=not windows)
    except Exception:
        return [cmd]
    if windows:
        # posix=False keeps the surrounding quotes: strip them, otherwise
        # the path would be passed to CreateProcess with literal quotes.
        cleaned = []
        for p in parts:
            if len(p) > 1 and p[0] == '"' and p[-1] == '"':
                p = p[1:-1]
            cleaned.append(p)
        parts = cleaned
    if parts:
        # The compiler may have written the binary under a different name
        # (non-ASCII -o names go through the ANSI codepage on Windows), which
        # used to make every round fail with "cannot run".
        parts[0] = retarget_path(parts[0], os.path.dirname(file))
    return parts


# "The program did not run at all" versus "the program ran and died" share one
# non-zero exit code and must not be reported the same way: the first is a
# broken setup, the second is a real counterexample. Launcher failures are
# recognisable because Python brackets the OS number ("[Errno 2] ...",
# "[WinError 2] ...") or names the exception class, and a shell says "not
# recognized". A program's own perror() text ("fopen: No such file or
# directory") deliberately does NOT match - that program ran and failed, which
# is exactly what a stress test is supposed to hand over.
_NEVER_STARTED_RE = re.compile(
    r'\[Errno \d+\]|\[WinError \d+\]'
    r'|^(?:FileNotFoundError|NotADirectoryError|PermissionError|OSError)\b'
    r'|is not a valid Win32 application'
    r'|not recognized as an internal or external command'
    r'|no run command configured',
    re.I)


def _never_started(err):
    """True when stderr says the program could not be launched at all."""
    if not err:
        return False
    return bool(_NEVER_STARTED_RE.search(err.strip()))


def _run_program(program, input_data, cwd=None, time_limit=2.0, env=None,
                 sess=None):
    """Run a program with the run_settings command; program is a source file."""
    argv = _program_argv(program) if not isinstance(program, list) else program
    if not argv:
        return (-1, '', 'no run command configured', False)
    if cwd is None:
        # A bare launcher name out of a run_cmd has an empty
        # dirname, and Popen(cwd='') raises WinError 123 on Windows; None
        # lets the child inherit the host directory instead.
        cwd = os.path.dirname(program if isinstance(program, str) else argv[0]) or None
    try:
        rc, out, err = _popen_capture(argv, cwd, input_text=input_data,
                                     timeout=time_limit, env=env,
                                     abort=(lambda: sess['stop_requested'])
                                     if sess is not None else None,
                                     sess=sess)
        return (rc, out, err, False)
    except subprocess.TimeoutExpired:
        return (-1, '', '', True)
    except _Aborted:
        # Stop was pressed: let the loop wind down instead of reporting this
        # round as a timeout.
        raise
    except Exception as e:
        return (-1, '', str(e), False)


def _build_dir(sess=None):
    """A fresh scratch directory for one stress binary."""
    root = sess.get('build_root') if sess is not None else None
    if not root:
        return None
    seq = (sess.get('build_seq') or 0) + 1
    sess['build_seq'] = seq
    path = os.path.join(root, str(seq))
    try:
        os.makedirs(path)
        return path
    except Exception:
        return None


def _program_command(exe, source_file):
    """argv for one stress program, or None to go through run_cmd.

    Compiled languages run the binary that was just built; interpreted ones
    (an interpreted entry) have no binary and keep using their run command.
    """
    if exe and os.path.normcase(exe) != os.path.normcase(source_file):
        return [exe]
    return None


def _finish_stress(sess):
    """Release everything a run owned, whether it ended or was stopped."""
    root = sess.get('build_root')
    if root:
        unregister_temp_dir(root)
        try:
            import shutil
            shutil.rmtree(root, ignore_errors=True)
        except Exception:
            pass
    workdir = sess.pop('checker_workdir', None)
    if workdir:
        unregister_temp_dir(workdir)
        try:
            import shutil
            shutil.rmtree(workdir, ignore_errors=True)
        except Exception:
            pass
    for key in sess.get('live_keys') or ():
        unregister_live(key)
    sess['live_keys'] = set()
    sess['build_root'] = None
    sess['build_seq'] = 0
    sess['current_proc'] = None
    sess['current_round'] = 0
    _stop_stress(sess)


def _record_stress_rounds(user_file, rounds):
    """Count a finished stress run into the practice statistics.

    ``core.cph_stats.record_stress`` exists since the very first stats schema
    but nothing ever called it, so the "stress_rounds" field of every problem
    stayed 0 and the statistics page under-reported how much work was done.
    The module is defensive by contract ("never raises"), and a broken stats
    file must not take a stress run down with it, so the call is wrapped once
    more here instead of trusting that.
    """
    if not rounds:
        return
    try:
        record_stress(user_file, rounds)
    except Exception:
        pass


def _stress_prepare_context(sess):
    """Compile the three programs and read the per-run limits and checker.

    Returns a context dict, or None when a program failed to build (the
    failure is already in the panel and the session has been stopped).
    """
    user_file = sess['user_file']
    std_file = sess['std_file']
    gen_file = sess['generator_file']
    time_limit = sess['time_limit']
    max_rounds = sess['max_rounds']
    ok1, user_exe, why1 = _compile_program(user_file, sess=sess)
    if not ok1:
        sublime.set_timeout(
            lambda w=why1: _append_stress(sess, 
                '[Algorithm Competition Assistant] Failed to compile user program: '
                + os.path.basename(user_file) + (': ' + w if w else '') + '\n'), 0)
        _stop_stress(sess)
        return

    ok2, std_exe, why2 = _compile_program(std_file, sess=sess)
    if not ok2:
        sublime.set_timeout(
            lambda w=why2: _append_stress(sess, 
                '[Algorithm Competition Assistant] Failed to compile std: '
                + os.path.basename(std_file) + (': ' + w if w else '') + '\n'), 0)
        _stop_stress(sess)
        return

    ok3, gen_exe, why3 = _compile_program(gen_file, sess=sess)
    if not ok3:
        sublime.set_timeout(
            lambda w=why3: _append_stress(sess, 
                '[Algorithm Competition Assistant] Failed to compile generator: '
                + os.path.basename(gen_file) + (': ' + w if w else '') + '\n'), 0)
        _stop_stress(sess)
        return

    # Run the binaries that were just built instead of looking the run
    # command up again every round, and keep the working directory of the
    # source file (programs often read files next to it).
    user_argv = _program_command(user_exe, user_file)
    std_argv = _program_command(std_exe, std_file)
    gen_argv = _program_command(gen_exe, gen_file)
    user_cwd = os.path.dirname(user_file) or None
    std_cwd = os.path.dirname(std_file) or None
    gen_cwd = os.path.dirname(gen_file) or None

    # The generator is allowed to take longer than the program under
    # test: producing a large sample is not the same as solving it.
    try:
        generator_limit = float(
            get_settings().get('stress_generator_time_limit_seconds', 10) or 10)
    except (TypeError, ValueError):
        generator_limit = 10.0
    if generator_limit <= 0:
        generator_limit = 10.0

    # Multi-solution problems: comparing the two outputs line by line
    # reports a difference on almost every round even though both are
    # valid. When a checker is configured it decides instead.
    checker_cfg = cph_checker.config(
        (get_settings().get('run_settings') or []), user_file, get_settings())
    checker_exe = None
    if checker_cfg is not None:
        exe, why = cph_checker.executable(checker_cfg)
        if not exe:
            sublime.set_timeout(
                lambda w=why: _append_stress(sess, 
                    '[Algorithm Competition Assistant] Failed to build checker: %s\n' % w), 0)
            _stop_stress(sess)
            return
        checker_exe = exe

    try:
        float_tol = float(get_settings().get('float_tolerance', 0) or 0)
    except (TypeError, ValueError):
        float_tol = 0.0

    started_extra = ''
    if checker_exe is not None:
        started_extra += '  checker: %s (%s)\n' % (
            os.path.basename(str(checker_cfg.get('path') or '')),
            checker_cfg.get('style') or 'testlib')
    elif float_tol > 0:
        started_extra += '  float tolerance: %g\n' % float_tol

    sublime.set_timeout(
        lambda: _append_stress(sess, 
            '[Algorithm Competition Assistant] Stress test started\n'
            '  user: %s\n  std:  %s\n  gen:  %s\n'
            '  time limit: %ss/round, generator limit: %ss, max rounds: %d\n'
            '%s\n'
            % (os.path.basename(user_file), os.path.basename(std_file),
               os.path.basename(gen_file), time_limit, generator_limit,
               max_rounds, started_extra)
        ), 0)

    try:
        wall_limit = float(get_settings().get('stress_max_wall_seconds', 0) or 0)
    except (TypeError, ValueError):
        wall_limit = 0.0
    return {
        'user_argv': user_argv,
        'std_argv': std_argv,
        'gen_argv': gen_argv,
        'user_cwd': user_cwd,
        'std_cwd': std_cwd,
        'gen_cwd': gen_cwd,
        'generator_limit': generator_limit,
        'checker_cfg': checker_cfg,
        'checker_exe': checker_exe,
        'float_tol': float_tol,
        'wall_limit': wall_limit,
    }


def _stress_round_programs(sess, ctx, round_count, state):
    """Generator, user and std for one round.

    Returns (action, data). action is None when the round can be compared,
    'continue' to skip the round, or 'break' to end the run.
    """
    user_file = sess['user_file']
    std_file = sess['std_file']
    gen_file = sess['generator_file']
    time_limit = sess['time_limit']
    gen_argv = ctx['gen_argv']
    gen_cwd = ctx['gen_cwd']
    generator_limit = ctx['generator_limit']
    user_argv = ctx['user_argv']
    user_cwd = ctx['user_cwd']
    std_argv = ctx['std_argv']
    std_cwd = ctx['std_cwd']
    gen_timeouts = state['gen_timeouts']
    sess['current_round'] = round_count
    # A fresh seed per round, handed to the generator through the
    # environment (CPH_SEED) so a counterexample can be replayed:
    # "found a counterexample" is only actionable when you can make
    # the generator produce exactly that test again.
    seed = random.randrange(1, 2147483647)
    sess['current_seed'] = seed

    # The generator gets its own, larger budget. Generating the test
    # is legitimately slower than solving it, and measuring it with
    # the program's limit made a correct setup stop at
    # "Generator failed at round 1" (a timeout was reported as a
    # failure because the TLE flag was dropped here).
    ret, inp, gen_err, gen_tle = _run_program(
        gen_argv or gen_file, '', cwd=gen_cwd,
        time_limit=generator_limit,
        env={'CPH_SEED': str(seed)}, sess=sess)
    if _capture_truncated(sess):
        return 'break', None
    if gen_tle:
        gen_timeouts += 1
        state['gen_timeouts'] = gen_timeouts
        state['gen_timeouts_total'] += 1
        sublime.set_timeout(
            lambda r=round_count, l=generator_limit: _append_stress(sess, 
                '[Algorithm Competition Assistant] ' + t('stress_generator_tle', round=r, limit=l) + '\n'), 0)
        if gen_timeouts >= 3:
            sublime.set_timeout(
                lambda l=generator_limit: _append_stress(sess, 
                    '[Algorithm Competition Assistant] ' + t('stress_generator_limit_hint', limit=l) + '\n'), 0)
            return 'break', None
        return 'continue', None
    # Only a *consecutive* generator timeout counts toward the limit.
    # A round whose generator did not time out resets the streak, so
    # three scattered timeouts do not stop the whole run.
    gen_timeouts = 0
    state['gen_timeouts'] = gen_timeouts
    if ret != 0:
        # Say *why*: exit code plus whatever the generator printed.
        sublime.set_timeout(
            lambda r=round_count, rc=ret, e=gen_err: _append_stress(sess, 
                '[Algorithm Competition Assistant] ' + t('stress_generator_failed', round=r, code=rc)
                + ('\n  ' + e.strip()[:500] if e.strip() else '') + '\n'), 0)
        return 'break', None

    ret1, user_out, user_err, tle1 = _run_program(
        user_argv or user_file, inp, cwd=user_cwd, time_limit=time_limit, sess=sess)
    if _capture_truncated(sess):
        return 'break', None
    user_memory_mb = sess.pop('last_memory_mb', None)
    if tle1:
        sublime.set_timeout(
            lambda r=round_count: _append_stress(sess, 
                '[Algorithm Competition Assistant] Round %d: user program TLE\n' % r), 0)
        if not state['tle_hint_shown']:
            # By far the most common cause on a correct solution: the
            # compile command defines LOCAL, so a debug macro left
            # inside the main loop prints O(n^2) of stderr. Saying it
            # once saves a long hunt (and a stderr dump would be huge).
            state['tle_hint_shown'] = True
            sublime.set_timeout(
                lambda: _append_stress(sess, 
                    '[Algorithm Competition Assistant] ' + t('stress_tle_hint') + '\n'), 0)
        return 'continue', None
    if ret1 != 0:
        # Two failures share one non-zero exit code and must not be
        # reported the same way. A program that was never launched
        # (missing binary, bad run_cmd) is a broken setup: comparing
        # its empty output invented a counterexample that does not
        # exist. A program that did run and then died - a signal, an
        # NTSTATUS crash, abort(), or a plain `return 1` - failed on
        # *this* input, and the input that crashes your program is the
        # most valuable thing a stress run can hand you.
        if _never_started(user_err):
            sublime.set_timeout(
                lambda e=user_err: _append_stress(sess, 
                    '[Algorithm Competition Assistant] ' + t('stress_cannot_run',
                                           program=os.path.basename(user_file),
                                           reason=e.strip()[:300]) + '\n'), 0)
            return 'break', None
        sublime.set_timeout(
            lambda rc=ret1, e=user_err, o=user_out: _on_stress_crash(
                round_count, inp, rc, o, e, sess), 0)
        return 'break', None

    ret2, std_out, std_err, tle2 = _run_program(
        std_argv or std_file, inp, cwd=std_cwd, time_limit=time_limit, sess=sess)
    if _capture_truncated(sess):
        return 'break', None
    if tle2:
        sublime.set_timeout(
            lambda r=round_count: _append_stress(sess, 
                '[Algorithm Competition Assistant] Round %d: std program TLE\n' % r), 0)
        return 'continue', None
    if ret2 != 0:
        # The reference solution is what "correct" means in this whole
        # setup. When it dies, the bytes it managed to print before
        # dying are a truncation, and comparing that against a program
        # that ran cleanly reports a counterexample - the user then
        # "fixes" a solution that was already right. std running out of
        # time is skipped above; std *dying* is a bug in std, so stop,
        # name the exit code and its stderr, and save nothing.
        if _never_started(std_err):
            sublime.set_timeout(
                lambda e=std_err: _append_stress(sess, 
                    '[Algorithm Competition Assistant] ' + t('stress_cannot_run',
                                           program=os.path.basename(std_file),
                                           reason=e.strip()[:300]) + '\n'), 0)
            return 'break', None
        sublime.set_timeout(
            lambda rc=ret2, e=std_err: _append_stress(sess,
                '\n' + '=' * 60 + '\n[Algorithm Competition Assistant] '
                + t('stress_program_died', round=round_count,
                    program=os.path.basename(std_file), code=rc) + '\n'
                + '[' + t('stress_stderr_for',
                          program=os.path.basename(std_file)) + ']\n'
                + (e.strip()[:2000] if e.strip() else '(empty stderr)') + '\n'
                + '=' * 60 + '\n'), 0)
        _stop_stress(sess)
        return 'break', None
    return None, {
        'inp': inp,
        'rtcode': ret1,
        'user_out': user_out,
        'user_err': user_err,
        'user_memory_mb': user_memory_mb,
        'std_out': std_out,
        'std_err': std_err,
    }


def _stress_round_compare(sess, ctx, round_count, data, state):
    """Compare the round outputs; True means stop the loop."""
    user_file = sess['user_file']
    checker_cfg = ctx['checker_cfg']
    checker_exe = ctx['checker_exe']
    float_tol = ctx['float_tol']
    inp = data['inp']
    ret1 = data['rtcode']
    user_out = data['user_out']
    user_err = data['user_err']
    user_memory_mb = data['user_memory_mb']
    std_out = data['std_out']
    std_err = data['std_err']
    state['compared'] += 1
    checker_msg = ''
    if checker_exe is not None:
        # Both answers can be valid: let the checker decide. One
        # scratch directory for the whole session: every round used
        # to create and delete its own (three ~1 MB files), which
        # churned ~3 GB of disk over 1000 rounds.
        workdir = sess.get('checker_workdir')
        if workdir is None:
            try:
                workdir = tempfile.mkdtemp(prefix='cph-stress-checker-')
                register_temp_dir(workdir)
            except Exception:
                workdir = None
            sess['checker_workdir'] = workdir
        res = cph_checker.judge(checker_cfg, checker_exe, inp,
                                user_out, std_out, workdir=workdir)
        checker_msg = (res.get('message') or '').strip()
        # Only a real disagreement is a counterexample. judge() also answers
        # ok=False when the checker itself failed (timeout, could not be
        # started, crashed, an exit code testlib does not define) - and treating
        # that as a diff reported a counterexample the user's program may never
        # have produced, then saved the std output as the 'correct' answer for
        # that input, which polluted the sample file.
        verdict_name = res.get('verdict')
        if cph_checker.is_mismatch(res):
            is_diff = True
        elif res.get('ok'):
            is_diff = False
        else:
            msg = t('stress_checker_failed', round=round_count,
                verdict=verdict_name or 'unknown_error',
                message=checker_msg or '-')
            sublime.set_timeout(
                lambda m=msg: _append_stress(sess,
                    '\n[Algorithm Competition Assistant] ' + m + '\n'), 0)
            _stop_stress(sess)
            return True
    else:
        # Single judge kernel (docs/REFACTOR_SPEC.md sec 2): the same
        # rules as serial/parallel/interactive. PE counts as AC
        # (a whitespace-only difference is not a counterexample) and
        # the configured float tolerance applies. time_limit_ms is
        # left None: the loop enforces its own limit by killing the
        # round (tle1 -> continue above); wall-clock around the call
        # would bill process spawn to the program.
        _entry = _lang_entry(user_file) or {}
        _verdict = cph_judge.judge(
            rtcode=ret1, runtime=0, time_limit_ms=None,
            memory_limit_mb=_entry.get('memory_limit_mb'),
            stderr=user_err, stdout=user_out,
            expected_outputs=[std_out],
            memory_used_mb=user_memory_mb,
            float_tolerance=float_tol, regard_pe_as_ac=True)
        is_diff = _verdict['name'] != 'AC'
        if _verdict['name'] == 'MLE':
            _used = user_memory_mb
            _lim = _entry.get('memory_limit_mb')
            _msg = t('stress_user_mle', round=round_count,
                      used=('%.1f' % _used) if _used is not None else '?',
                      limit=_lim)
            sublime.set_timeout(
                lambda m=_msg: _append_stress(
                    sess, '\n[Algorithm Competition Assistant] ' + m + '\n'), 0)
            return True

    if is_diff:
        sess['last_diff'] = {
            'round': round_count,
            'input': inp,
            'user_output': user_out,
            'std_output': std_out,
            'checker_message': checker_msg,
        }
        sublime.set_timeout(
            lambda m=checker_msg, ue=user_err, se=std_err: _on_stress_failed(
                round_count, inp, user_out, std_out, m, sess,
                user_err=ue, std_err=se), 0)
        return True
    return False


def _run_stress_loop(sess):
    user_file = sess['user_file']
    std_file = sess['std_file']
    gen_file = sess['generator_file']
    time_limit = sess['time_limit']
    max_rounds = sess['max_rounds']
    wall_start = time.time()
    sess['build_seq'] = 0
    sess['build_root'] = None
    try:
        # Every stress binary gets its own scratch directory, so the .exe in
        # the source directory stays free for the user to rebuild.
        sess['build_root'] = tempfile.mkdtemp(prefix='cph-stress-')
        # Registered so a plugin unload while a round is running still removes
        # it - the worker is a daemon thread and is not waited for.
        register_temp_dir(sess['build_root'])
    except Exception:
        sess['build_root'] = None
    try:
        sublime.set_timeout(
            lambda: _append_stress(sess, '[Algorithm Competition Assistant] Compiling programs...\n'), 0)

        ctx = _stress_prepare_context(sess)
        if ctx is None:
            return
        wall_limit = ctx['wall_limit']

        round_count = 0
        state = {
            'compared': 0,
            'gen_timeouts': 0,
            'gen_timeouts_total': 0,
            'tle_hint_shown': False,
        }
        for round_count in range(1, max_rounds + 1):
            if sess['stop_requested']:
                sublime.set_timeout(
                    lambda: _append_stress(sess, '\n[Algorithm Competition Assistant] ' + t('process_terminated') + ' at round %d\n' % round_count), 0)
                break
            if wall_limit > 0 and time.time() - wall_start >= wall_limit:
                # A run that is still going after this long is not going to
                # finish any time soon; say so instead of hanging.
                sublime.set_timeout(
                    lambda l=wall_limit: _append_stress(sess, 
                        '\n[Algorithm Competition Assistant] ' + t('stress_wall_limit', limit=l) + '\n'), 0)
                break
            if round_count == 1 or round_count % 10 == 0:
                # Without this there is no way to tell a slow run from a hung
                # one, which is what "it never ends" looked like.
                sublime.set_timeout(
                    lambda r=round_count: sublime.status_message(
                        'Algorithm Competition Assistant: ' + t('stress_round', round=r)
                        + ' / %d' % max_rounds), 0)

            action, data = _stress_round_programs(sess, ctx, round_count, state)
            if action == 'break':
                break
            if action == 'continue':
                continue
            if _stress_round_compare(sess, ctx, round_count, data, state):
                break
            if round_count <= 10 or round_count % 10 == 0:
                sublime.set_timeout(
                    lambda r=round_count: _append_stress(sess, 
                        t('stress_round', round=r) + ' ... OK\n'
                    ), 0)
        else:
            if state['compared']:
                sublime.set_timeout(
                    lambda: _append_stress(sess, 
                        '\n[Algorithm Competition Assistant] ' + t('stress_passed', rounds=round_count) + '\n'
                    ), 0)
            else:
                # Every round hit `continue` (TLE), so nothing was ever
                # compared: the for/else used to still announce "passed".
                sublime.set_timeout(
                    lambda: _append_stress(sess, 
                        '\n[Algorithm Competition Assistant] ' + t('stress_all_timeout') + '\n'
                    ), 0)
        # Feed the practice statistics. `round_count` is the number of rounds
        # the loop actually attempted; a run that stopped at the wall limit or
        # on Stop is still work the user did, so it is counted too. The write
        # is best effort: statistics must never be able to fail a stress run.
        _record_stress_rounds(user_file, round_count)
        # "Passed: N rounds" alone does not say how much of the run actually
        # compared anything: a run where 90 of 100 rounds timed out prints the
        # same sentence as one where all 100 did real work. One summary line
        # makes the difference visible without reading the whole panel.
        sublime.set_timeout(
            lambda r=round_count, c=state['compared'], gt=state['gen_timeouts_total']: _append_stress(sess, 
                '[Algorithm Competition Assistant] ' + t('stress_summary', rounds=r, compared=c, timeouts=gt) + '\n'
            ), 0)
        # Always say the run is over: a panel that just stopped growing is
        # what "it never ends" looked like.
        elapsed = time.time() - wall_start
        sublime.set_timeout(
            lambda e=elapsed: _append_stress(sess, 
                '\n[Algorithm Competition Assistant] ' + t('stress_finished', seconds='%.1f' % e) + '\n'
            ), 0)
        sublime.set_timeout(
            lambda e=elapsed: sublime.status_message(
                'Algorithm Competition Assistant: ' + t('stress_finished', seconds='%.1f' % e)), 0)
    except _Aborted:
        sublime.set_timeout(
            lambda: _append_stress(sess, '\n[Algorithm Competition Assistant] ' + t('process_terminated') + '\n'), 0)
    except Exception as e:
        # Bind `e` as a default argument: Python deletes the except-variable
        # when the block ends, so a bare `lambda: ... % e` raised NameError
        # by the time the deferred callback actually ran (the message never
        # appeared and the real error was swallowed).
        sublime.set_timeout(
            lambda e=e: _append_stress(sess, '[Algorithm Competition Assistant] Error: %s\n' % str(e)), 0)
    finally:
        _finish_stress(sess)


def _stop_stress(sess):
    sess['running'] = False
    sess['stop_requested'] = False


def _append_stress(sess, text):
    if sess is None:
        return
    view_id = sess.get('stress_view_id')
    if view_id is None:
        return
    for window in sublime.windows():
        for v in window.views():
            if v.id() == view_id:
                v.run_command('append', {'characters': text})
                v.show(v.size())
                return


def _insert_limit():
    """The stress_max_insert_bytes cap for __tests (bytes; -1 = no limit)."""
    try:
        return int(get_settings().get('stress_max_insert_bytes', 2000))
    except (TypeError, ValueError):
        return 2000


def _utf8_size(text):
    """The size of `text` in bytes, the unit of stress_max_insert_bytes."""
    try:
        return len(text.encode('utf-8'))
    except Exception:
        return len(text)


def _stderr_block(sess, name, stream):
    """A labelled stderr section, or '' when there was nothing on that stream."""
    if not stream or not stream.strip():
        return ''
    return '\n[' + t('stress_stderr_for', program=name) + ']\n' + \
        stream.strip()[:2000] + '\n'


def _save_counterexample(sess, inp, answer, crash=False):
    """Persist the failing input as a regression test; return the report text.

    The mismatch path and the crash path need the same three things - the size
    cap, the merge (which never overwrites an answer marked by hand) and an
    honest sentence about whether the write actually landed - so they share one
    implementation. Without the last one a counterexample that never reached
    the disk looked exactly like one that did.
    """
    text = ''
    try:
        if not get_settings().get('stress_save_counterexample', True):
            return text
        user_file = sess.get('user_file')
        if not user_file:
            return text
        limit = _insert_limit()
        size = _utf8_size(inp)
        if limit >= 0 and size > limit:
            # Say why nothing was saved instead of failing silently.
            return '\n[Algorithm Competition Assistant] ' + \
                t('stress_counterexample_too_big', size=size, limit=limit) + '\n'
        with tests_lock():
            merged, conflicts = merge_tests(load_all_tests(user_file), [{
                'test': inp,
                'correct_answers': [answer] if answer else [],
                # Keep the generator seed with the counterexample so
                # 'Stress: replay last seed' can reproduce it exactly.
                'seed': sess.get('current_seed')}])
            saved = save_tests(user_file, merged)
        if saved:
            if conflicts:
                # The input already existed with a DIFFERENT answer, and the
                # merge policy keeps the old one. Saying "added" here made the
                # next replay disagree with the page.
                text += '\n[Algorithm Competition Assistant] ' + \
                    t('answer_conflict_kept') + '\n'
            elif crash and not answer:
                # A crashed program has no expected output. Storing its partial
                # stdout would make every later run "wrong" against a
                # truncation, so the test is saved with no answer and the panel
                # judges it as RE - which is the honest record.
                text += '\n[Algorithm Competition Assistant] ' + \
                    t('stress_counterexample_crash', total=len(merged)) + '\n'
            else:
                text += '\n[Algorithm Competition Assistant] ' + \
                    t('stress_counterexample_added', total=len(merged)) + '\n'
        else:
            # `save_tests` returns False when the file refused the write
            # (read-only, no permission, full disk). That used to be a console
            # line, and a console nobody opens looks like a saved test.
            err = last_io_error() or {}
            text += '\n[Algorithm Competition Assistant] ' + \
                t('stress_counterexample_save_failed',
                  reason=('%s: %s' % (err.get('path') or '?', err.get('reason') or '?'))
                  if err else 'the tests file refused the write') + '\n'
    except Exception as e:
        print_safe('[Algorithm Competition Assistant] failed to save counterexample: %s' % e)
        text += '\n[Algorithm Competition Assistant] ' + \
            t('stress_counterexample_save_failed', reason=str(e)[:200]) + '\n'
    return text


def _on_stress_failed(round_count, inp, user_out, std_out, checker_message='',
                       sess=None, user_err='', std_err=''):
    # Keep everything needed to reproduce this counterexample later
    # ('Stress: replay last counterexample').
    sess['last_counterexample'] = {
        'seed': sess.get('current_seed'),
        'input': inp,
        'user_out': user_out,
        'std_out': std_out,
        'round': round_count,
    }

    text = '\n' + '=' * 60 + '\n'
    text += '[Algorithm Competition Assistant] ' + t('stress_failed', round=round_count) + '\n'
    text += '=' * 60 + '\n\n'
    seed = sess.get('current_seed')
    if seed is not None:
        # Without the seed the counterexample cannot be regenerated; say it
        # out loud so it can be replayed (or set CPH_SEED by hand).
        text += '[Algorithm Competition Assistant] ' + t('stress_seed', seed=seed) + '\n\n'
    if checker_message:
        # testlib's quitf message: the only explanation of *why* the two
        # outputs are not both valid.
        text += '[Algorithm Competition Assistant] ' + t('stress_checker_message',
                                       message=checker_message[:500]) + '\n\n'
    text += '[' + t('stress_input') + ']\n'
    text += _stress_preview(inp) + '\n'
    text += '\n[' + t('stress_user_output') + ']\n'
    text += _stress_preview(user_out) + '\n'
    text += '\n[' + t('stress_std_output') + ']\n'
    text += _stress_preview(std_out) + '\n'
    text += '\n[' + t('stress_diff') + ']\n'
    # Avoid constructing an enormous line-by-line diff in the stress page.
    user_lines = _stress_preview(user_out).splitlines()
    std_lines = _stress_preview(std_out).splitlines()
    max_lines = min(max(len(user_lines), len(std_lines)), 2000)
    for i in range(max_lines):
        u = user_lines[i] if i < len(user_lines) else ''
        s = std_lines[i] if i < len(std_lines) else ''
        if u != s:
            text += 'Line %d:\n' % (i + 1)
            text += '  user: %s\n' % u
            text += '  std:  %s\n' % s

    # Both streams used to be thrown away. A sanitizer report, an interpreter
    # traceback or a "wrong answer on the last line because the answer is
    # still being computed" message lives on stderr, and without it a diff of
    # two truncated outputs reads like a random disagreement.
    text += _stderr_block(sess, os.path.basename(sess.get('user_file') or 'user'), user_err)
    text += _stderr_block(sess, os.path.basename(sess.get('std_file') or 'std'), std_err)

    text += _save_counterexample(sess, inp, (std_out or '').strip())
    _append_stress(sess, text)
    _stop_stress(sess)
    _launch_auto_minimizer(sess)


def _on_stress_crash(round_count, inp, rc, user_out, user_err, sess):
    """Report a counterexample that is a crash rather than a wrong answer.

    The run stops before std is reached, so there is nothing to compare and no
    expected output to store. This is still the input the user asked the stress
    test to find: an input that kills the program is worth more than one that
    merely disagrees, and it used to be reported as a plain mismatch (or, when
    stderr happened to be empty, silently compared as an empty answer).
    """
    name = os.path.basename(sess.get('user_file') or '')
    sess['last_counterexample'] = {
        'seed': sess.get('current_seed'),
        'input': inp,
        'user_out': user_out,
        'std_out': '',
        'round': round_count,
        'crash': True,
    }

    text = '\n' + '=' * 60 + '\n'
    text += '[Algorithm Competition Assistant] ' + \
        t('stress_user_died', round=round_count, code=rc) + '\n'
    text += '=' * 60 + '\n\n'
    if is_crash_exit_code(rc) or looks_like_crash(user_err) or looks_like_crash(user_out):
        # Name the verdict the test panel will give for this same input, so the
        # number in the report connects to something the user can point at.
        text += 'RE\n'
    seed = sess.get('current_seed')
    if seed is not None:
        text += '[Algorithm Competition Assistant] ' + t('stress_seed', seed=seed) + '\n\n'
    text += '[' + t('stress_input') + ']\n'
    text += _stress_preview(inp) + '\n'
    if (user_out or '').strip():
        text += '\n[' + t('stress_user_output') + ']\n' + _stress_preview(user_out) + '\n'
    text += _stderr_block(sess, name or 'user', _stress_preview(user_err))

    text += _save_counterexample(sess, inp, '', crash=True)
    _append_stress(sess, text)
    _stop_stress(sess)
    _launch_auto_minimizer(sess)



def _stress_preview(value):
    text = str(value or '')
    try:
        limit = int(get_settings().get('large_sample_preview_chars', 65536) or 65536)
    except (TypeError, ValueError):
        limit = 65536
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit] + '\n... [preview truncated; %d characters omitted]' % (len(text) - limit)


def _ddmin_lines(text, fails, max_attempts=200):
    """Delta-debug line chunks while preserving the failing property."""
    lines = text.splitlines(True)
    if len(lines) < 2:
        return text, 0
    granularity = 2
    attempts = 0
    while len(lines) >= 2 and attempts < max_attempts:
        chunk = max(1, (len(lines) + granularity - 1) // granularity)
        reduced = False
        for start in range(0, len(lines), chunk):
            candidate = lines[:start] + lines[start + chunk:]
            attempts += 1
            if fails(''.join(candidate)):
                lines = candidate
                granularity = max(2, granularity - 1)
                reduced = True
                break
            if attempts >= max_attempts:
                break
        if not reduced:
            if granularity >= len(lines):
                break
            granularity = min(len(lines), granularity * 2)
    return ''.join(lines), attempts


def _shrink_integer_tokens(text, fails, max_attempts=120):
    """Try zero/one/half for numeric tokens, always validating the candidate."""
    pattern = re.compile(r'(?<![A-Za-z_])[-+]?\d+')
    attempts = 0
    while attempts < max_attempts:
        matches = list(pattern.finditer(text))
        changed = False
        for match in matches:
            try:
                old = int(match.group(0))
            except Exception:
                continue
            choices = []
            for value in (0, 1, -1, old // 2):
                if value != old and value not in choices:
                    choices.append(value)
            for value in choices:
                candidate = text[:match.start()] + str(value) + text[match.end():]
                attempts += 1
                if fails(candidate):
                    text = candidate
                    changed = True
                    break
                if attempts >= max_attempts:
                    break
            if changed or attempts >= max_attempts:
                break
        if not changed:
            break
    return text, attempts


def _minimize_counterexample(sess, state, say):
    """Rebuild both programs in a private temp dir, then ddmin the saved input."""
    user_file = sess.get('user_file')
    std_file = sess.get('std_file')
    if not (user_file and std_file):
        say('[ACA] Cannot minimize: source or reference file is missing.\n')
        return
    entry = _lang_entry(user_file) or {}
    if entry.get('checker'):
        say('[ACA] Automatic minimization currently skips custom-checker (SPJ) cases.\n')
        return

    work = _new_session(user_file, std_file, sess.get('generator_file'),
                        sess.get('time_limit', 2), 1)
    # Expose the work session so closing the page can stop its process: the
    # minimizer outlives the stress loop, and without this link the close
    # handler only saw a finished session and left it running.
    sess['minimizer_session'] = work
    try:
        try:
            work['build_root'] = tempfile.mkdtemp(prefix='cph-minimize-')
            register_temp_dir(work['build_root'])
        except Exception as e:
            say('[ACA] Cannot create temporary build directory: %s\n' % e)
            return
        ok_user, user_exe, why = _compile_program(user_file, sess=work)
        if not ok_user:
            say('[ACA] User program compile failed: %s\n' % (why or 'unknown error'))
            return
        ok_std, std_exe, why = _compile_program(std_file, sess=work)
        if not ok_std:
            say('[ACA] Reference program compile failed: %s\n' % (why or 'unknown error'))
            return
        user_argv = _program_command(user_exe, user_file) or user_exe
        std_argv = _program_command(std_exe, std_file) or std_exe
        original = state.get('input') or ''
        original_crash = bool(state.get('crash'))
        work['current_seed'] = state.get('seed')
        timeout = max(0.1, float(sess.get('time_limit', 2) or 2))
        tolerance = get_settings().get('float_tolerance', 0) or 0
        budget = max(1.0, float(get_settings().get('stress_minimize_time_limit_seconds', 20) or 20))
        deadline = time.monotonic() + budget
        cache = {}

        def still_fails(candidate):
            if sess.get('stop_requested'):
                # The page was closed (or Stop pressed): stop compiling and
                # running candidates instead of finishing the whole budget.
                return False
            if time.monotonic() >= deadline:
                return False
            cache_key = (len(candidate), hash(candidate))
            cached = cache.get(cache_key)
            # Hash collisions are theoretically possible; compare the input
            # itself so a collision can never accept the wrong reduction.
            if cached is not None and cached[0] == candidate:
                return cached[1]
            rc_u, out_u, err_u, tle_u = _run_program(
                user_argv, candidate, cwd=os.path.dirname(user_file) or None,
                time_limit=timeout, sess=work)
            if original_crash:
                result = bool(tle_u or rc_u != 0 or looks_like_crash(err_u) or looks_like_crash(out_u))
                cache[cache_key] = (candidate, result)
                return result
            if tle_u or rc_u != 0:
                # The original was a wrong answer, not a crash/timeout. Do
                # not accept a different failure mode as a valid reduction.
                cache[cache_key] = (candidate, False)
                return False
            rc_s, out_s, err_s, tle_s = _run_program(
                std_argv, candidate, cwd=os.path.dirname(std_file) or None,
                time_limit=timeout, sess=work)
            result = (not tle_s and rc_s == 0 and
                      not outputs_equal(out_u, out_s, tolerance))
            cache[cache_key] = (candidate, result)
            return result

        if not still_fails(original):
            say('[ACA] Original counterexample did not reproduce; source files or build environment may have changed.\n')
            return
        say('[ACA] Minimizing counterexample (line reduction, then integer shrinking)...\n')
        try:
            total_attempts = int(get_settings().get('stress_minimize_max_attempts', 320) or 320)
        except (TypeError, ValueError):
            total_attempts = 320
        total_attempts = max(20, min(2000, total_attempts))
        line_budget = max(1, (total_attempts * 2) // 3)
        token_budget = max(1, total_attempts - line_budget)
        reduced, line_attempts = _ddmin_lines(original, still_fails, max_attempts=line_budget)
        reduced, token_attempts = _shrink_integer_tokens(reduced, still_fails, max_attempts=token_budget)
        if not still_fails(reduced):
            reduced = original
        if len(reduced) >= len(original):
            say('[ACA] No smaller failing input was found after %d checks.\n' % len(cache))
            return

        # Re-run once to capture the reference output for the reduced case.
        rc_s, out_s, err_s, tle_s = _run_program(
            std_argv, reduced, cwd=os.path.dirname(std_file) or None,
            time_limit=timeout, sess=work)
        state['input'] = reduced
        state['std_out'] = out_s if not tle_s and rc_s == 0 else ''
        state['minimized'] = True
        latest = sess.get('last_counterexample')
        if isinstance(latest, dict):
            latest.update(state)
        save_text = _save_counterexample(work, reduced, (state['std_out'] or '').strip(),
                                         crash=original_crash)
        say('[ACA] Minimized input: %d -> %d characters; %d executions checked.\n'
            % (len(original), len(reduced), len(cache)))
        say(save_text)
        preview_limit = int(get_settings().get('large_sample_preview_chars', 65536) or 65536)
        preview = reduced[:preview_limit]
        if len(reduced) > preview_limit:
            preview += '\n... [preview truncated; %d characters omitted]' % (len(reduced) - preview_limit)
        say('[ACA] Reduced input preview:\n' + preview + '\n')
    finally:
        sess.pop('minimizer_session', None)
        _finish_stress(work)



def _launch_minimizer(sess, state, automatic=False):
    if not sess or not state or sess.get('minimizing'):
        return False
    sess['minimizing'] = True

    def say(message):
        sublime.set_timeout(lambda m=message: _append_stress(sess, m), 0)

    def worker():
        try:
            _minimize_counterexample(sess, dict(state), say)
        finally:
            sess['minimizing'] = False

    label = 'Automatically minimizing' if automatic else 'Starting'
    say('\n[ACA] %s last counterexample...\n' % label)
    thread = threading.Thread(target=worker)
    thread.daemon = True
    thread.start()
    return True


def _launch_auto_minimizer(sess):
    if get_settings().get('stress_auto_minimize', True):
        _launch_minimizer(sess, sess.get('last_counterexample'), automatic=True)


class CphStressMinimizeCommand(sublime_plugin.TextCommand):
    """Minimize the last saved stress counterexample."""

    def run(self, edit):
        sess = _sessions.get(self.view.id()) or _session_for_view(self.view)
        state = sess.get('last_counterexample') if sess else None
        if not state or not state.get('input'):
            sublime.status_message(t('stress_no_counterexample'))
            return
        if sess.get('running'):
            sublime.status_message(t('stress_minimize_stop_first'))
            return

        _launch_minimizer(sess, state, automatic=False)


class CphStressReplayCommand(sublime_plugin.TextCommand):
	"""Re-run the last counterexample from its recorded generator seed.

	The stress loop hands the generator a fresh seed every round (CPH_SEED) and
	stores it with the counterexample, so the exact failing test can be
	reproduced instead of hoping the random search hits it again.
	"""

	def run(self, edit):
		# Replay belongs to the page it was invoked on: with several stress
		# pages open, each keeps its own last counterexample. From a source
		# view there is no session under this view id - resolve the file's
		# stress page instead (Minimize already did).
		sess = _sessions.get(self.view.id()) or _session_for_view(self.view)
		# Start and Minimize refuse while the minimizer owns the session; Replay
		# did not, so a click during minimization started a second compile-and-run
		# worker that appended to the same page and could save a counterexample
		# while the minimizer was still running.
		if sess and sess.get('minimizing'):
			sublime.status_message('[Algorithm Competition Assistant] '
				+ t('stress_minimize_stop_first'))
			return
		state = sess.get('last_counterexample') if sess else None
		if not state or state.get('seed') is None:
			sublime.status_message('[Algorithm Competition Assistant] ' + t('stress_no_counterexample'))
			return
		gen_file = sess.get('generator_file')
		user_file = sess.get('user_file')
		std_file = sess.get('std_file')
		if not (gen_file and user_file and std_file):
			sublime.status_message('[Algorithm Competition Assistant] ' + t('stress_no_counterexample'))
			return

		seed = state['seed']
		_append_stress(sess, '\n[Algorithm Competition Assistant] ' + t('stress_replaying', seed=seed) + '\n')

		def say(msg):
			# The worker below runs on its own thread, and the view API
			# (append) is main-thread only; post every line back the same way
			# the main stress loop reports progress. `m=msg` keeps the text
			# alive for the deferred call.
			sublime.set_timeout(lambda m=msg: _append_stress(sess, m), 0)

		def worker():
			# The stress loop already finished by the time Replay is clicked:
			# _finish_stress cleared its build_root and live_keys. Compiling
			# against that dead session wrote the .exe next to the user's
			# source (clobbering a binary they were using) and left live
			# registrations behind. Give the replay its OWN scratch session,
			# released in the finally below.
			work = _new_session(user_file, std_file, gen_file, 2, 1)
			try:
				try:
					work['build_root'] = tempfile.mkdtemp(prefix='cph-stress-')
					register_temp_dir(work['build_root'])
				except Exception:
					work['build_root'] = None
				ok, gen_exe, why = _compile_program(gen_file, sess=work)
				if not ok:
					say('[Algorithm Competition Assistant] generator: %s\n' % (why or 'failed'))
					return
				# A compiled generator returns the .exe path. _run_program
				# looks up run_settings by EXTENSION, and "exe" is in none of
				# them, so passing the raw string failed with "no run command
				# configured" for every compiled language. Wrap it into argv
				# exactly like the main loop's _program_command does.
				gen_argv = _program_command(gen_exe, gen_file) or gen_exe
				rc, inp, err, tle = _run_program(
					gen_argv, '', cwd=os.path.dirname(gen_file) or None,
					time_limit=float(
						get_settings().get('stress_generator_time_limit_seconds', 10) or 10),
					env={'CPH_SEED': str(seed)}, sess=work)
				if rc != 0 or tle or _never_started(err):
					say('[Algorithm Competition Assistant] generator failed: rc=%s %s\n'
						% (rc, err[:200]))
					return
				say('[Algorithm Competition Assistant] regenerated %d bytes\n' % len(inp))
				ok1, user_exe, why1 = _compile_program(user_file, sess=work)
				ok2, std_exe, why2 = _compile_program(std_file, sess=work)
				if not (ok1 and ok2):
					say('[Algorithm Competition Assistant] compile failed: %s%s\n'
						% (why1 or '', why2 or ''))
					return
				limit = float(get_settings().get('stress_time_limit_seconds', 2) or 2)
				# argv looked up once, like the main loop does (see
				# _program_command there): _run_program would otherwise walk
				# the settings + format + shlex for the same binary on
				# every replay.
				user_argv = _program_command(user_exe, user_file) or _program_argv(user_file)
				std_argv = _program_command(std_exe, std_file) or _program_argv(std_file)
				# cwd, like the main loop hands one over (see _run_program's
				# fallback for what an empty dirname used to do here).
				rc1, user_out, e1, tle1 = _run_program(
					user_argv or user_exe, inp, cwd=os.path.dirname(user_file) or None,
					time_limit=limit, sess=work)
				rc2, std_out, e2, tle2 = _run_program(
					std_argv or std_exe, inp, cwd=os.path.dirname(std_file) or None,
					time_limit=limit, sess=work)
				if tle1 or tle2:
					say('[Algorithm Competition Assistant] ' + t('stress_replay_tle') + '\n')
					return
				# A nonzero exit or a launcher that never started used to be
				# ignored: two empty outputs were reported as "outputs match".
				# Only compare when BOTH programs actually ran cleanly.
				if rc1 != 0 or rc2 != 0 or _never_started(e1) or _never_started(e2):
					say('[Algorithm Competition Assistant] '
						+ t('stress_replay_failed', user=rc1, std=rc2) + '\n')
					return
				if normalize_lines(user_out) == normalize_lines(std_out):
					say('[Algorithm Competition Assistant] ' + t('stress_replay_same') + '\n')
				else:
					# _on_stress_failed writes to the view and saves a test, so
					# the whole call is handed to the main thread.
					sublime.set_timeout(
						lambda: _on_stress_failed(state.get('round') or 0, inp,
												  user_out, std_out, sess=sess), 0)
			except Exception as e:
				say('[Algorithm Competition Assistant] replay error: %s\n' % e)
			finally:
				_finish_stress(work)

		thread = threading.Thread(target=worker)
		thread.daemon = True
		thread.start()


class CphStressEvents(sublime_plugin.EventListener):
    """Keep sessions in sync with their pages.

    Closing a stress page stops its run (if any) and drops the session, so
    the Stop keybinding and the cph_stress_view context never point at a
    detached view.
    """

    def on_close(self, view):
        sess = _sessions.pop(view.id(), None)
        if sess is None:
            return
        unregister_stress_view(view.id())
        if sess['running'] or sess.get('minimizing'):
            sess['stop_requested'] = True
            work = sess.get('minimizer_session') or {}
            for proc in (sess.get('current_proc'), work.get('current_proc')):
                if proc is not None:
                    killer = threading.Thread(target=_kill_tree, args=(proc,))
                    killer.daemon = True
                    killer.start()


def plugin_unloaded():
    """Release every stress run this package owns before the host goes away.

    Sublime calls the hook in each module of the package, which is why this one
    has to live here: `_sessions` cannot be reached from plugin_init, because
    root-level modules must not import each other (see core/cph_state.py). The
    worker thread is a daemon, so nothing else would ever kill the round in
    flight or remove the scratch directory it compiles into - and on Windows
    that orphan keeps its own .exe open, which is the "cannot open output file:
    Permission denied" the next compile reports with no clue where it came from.
    """
    for view_id in list(_sessions.keys()):
        sess = _sessions.pop(view_id, None)
        if sess is None:
            continue
        try:
            unregister_stress_view(view_id)
        except Exception:
            pass
        sess['stop_requested'] = True
        try:
            proc = sess.get('current_proc')
            if proc is not None:
                _kill_tree(proc)
        except Exception as e:
            print('[Algorithm Competition Assistant] stress process survived the unload: %s' % e)
        for key in sess.get('live_keys') or ():
            unregister_live(key)
        for root in (sess.get('build_root'), sess.get('checker_workdir')):
            if not root:
                continue
            # Remove it here too: Sublime calls the per-module plugin_unloaded
            # hooks in an unspecified order, and plugin_init's clean_temp_dirs()
            # only knows what is still registered. An unregister that runs first
            # left the directory behind forever (the sweep only reclaims entries
            # older than 24h).
            try:
                shutil.rmtree(root, ignore_errors=True)
            except Exception:
                pass
            unregister_temp_dir(root)
