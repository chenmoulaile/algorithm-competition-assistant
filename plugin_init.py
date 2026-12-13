"""Algorithm Competition Assistant plugin initialization entrypoint."""
import os

import sublime

# Kept in sync with messages.json by tests/check_messages.py.
VERSION = '5.1.0'

#: plugin_unloaded() runs before Sublime drops the module, but the
#: deferred _init() below can still be queued on the main thread when a
#: package reload happens that early. Without this flag it would run on a
#: package that no longer exists and register a settings callback nobody
#: ever clears.
_unloading = False


def plugin_loaded():
    """Called when the package loads."""
    global _unloading
    _unloading = False
    try:
        # Say which build this host actually loaded. Sublime does not hot
        # reload the package's .py files, so a run can easily be judged by
        # code from an earlier install - and the only symptom is a verdict
        # that "does not match the source on disk". Printing the version at
        # startup (visible in the console with View > Show Console) plus the
        # plugin host's StartTime answers that question immediately.
        print('[Algorithm Competition Assistant] %s loaded (pid %s)' % (VERSION, os.getpid()))
        # Defer language and settings initialization
        sublime.set_timeout(_init, 100)
    except Exception as e:
        print('[Algorithm Competition Assistant] Error in plugin_loaded: %s' % str(e))


def plugin_unloaded():
    global _unloading
    _unloading = True
    print('[Algorithm Competition Assistant] plugin unloaded')
    try:
        # The callback registered in _init() closes over this module. Leaving
        # it in the settings object kept the old module alive across a reload
        # and made a language switch update the module that is no longer
        # loaded.
        sublime.load_settings(
            'Algorithm Competition Assistant.sublime-settings').clear_on_change(
                'cph_language')
    except Exception:
        pass
    try:
        # Drop cached HTML/CSS so an updated package is picked up, and stop
        # any listener so the port is released.
        from .core.cph_resources import clear_cache
        clear_cache()
    except Exception:
        pass
    # Sublime does not wait for this plugin's threads or its child processes.
    # An unload - an upgrade, a .py edit on a folder install, Package Control
    # touching the package - used to leave the program in flight and the g++ it
    # spawned running. On Windows that orphan keeps its own .exe open, and the
    # next compile reports "cannot open output file: Permission denied" without
    # a word about the process still holding the file.
    try:
        from .core import cph_state
        killed, pruned, errors = cph_state.kill_all_live()
        removed = cph_state.clean_temp_dirs()
        if killed or removed or errors:
            print('[Algorithm Competition Assistant] unload cleanup: %d child '
                  'process(es) killed, %d scratch dir(s) removed, %d could not '
                  'be reaped' % (killed, removed, errors))
    except Exception as e:
        print('[Algorithm Competition Assistant] unload cleanup failed: %s' % e)
    # Close the scratch run panels, per-test detail tabs and edit tabs, and
    # put the window layout back (single column, sidebar visible). On quit
    # Sublime otherwise restores those tabs next launch pointing at a dead
    # process; on a package reload they show output from an old build.
    try:
        from .core.cph_views import cleanup_on_exit
        cleanup_on_exit()
    except Exception as e:
        print('[Algorithm Competition Assistant] view cleanup failed: %s' % e)


def _init():
    if _unloading:
        return
    try:
        # Record which build this host loaded so the doctor can name it: root
        # level modules may not import each other under Package Control's
        # rules, so VERSION reaches them through core.cph_state.
        from .core.cph_state import set_plugin_version
        set_plugin_version(VERSION)
    except Exception:
        pass

    try:
        from .core.cph_resources import clear_cache
        clear_cache()
    except Exception:
        pass

    try:
        from .core.cph_i18n import (set_lang, set_message_language, LANG_ZH,
                                    LANG_EN)
        # Load language from platform settings file
        settings_file = 'Algorithm Competition Assistant.sublime-settings'
        settings = sublime.load_settings(settings_file)
        lang = settings.get('language', 'zh')
        if lang in (LANG_ZH, LANG_EN):
            set_lang(lang)
        # The [Message] block has its own language preference (message_language
        # = "zh" keeps the plugin's verdict notes Chinese under an English UI).
        set_message_language(settings.get('message_language', 'auto'))

        # Apply a language change made in the settings file without a restart
        def _on_settings_change():
            try:
                new_lang = settings.get('language', 'zh')
                if new_lang in (LANG_ZH, LANG_EN):
                    set_lang(new_lang)
                set_message_language(settings.get('message_language', 'auto'))
            except Exception:
                pass

        settings.add_on_change('cph_language', _on_settings_change)
        print('[Algorithm Competition Assistant] plugin loaded, language: %s' % lang)
    except Exception as e:
        print('[Algorithm Competition Assistant] Error setting up language: %s' % str(e))

    try:
        from .core.cph_settings import try_load_settings
        try_load_settings()
    except Exception as e:
        print('[Algorithm Competition Assistant] Error loading settings: %s' % str(e))

    try:
        # Scratch directories left by a run that never finished - a crash, a
        # machine that lost power, a taskkill from outside - otherwise stay in
        # the temp root forever and nobody looks there. Deferred, and only
        # stale ones are touched: a second Sublime window may be compiling into
        # a fresh directory right now.
        from .core import cph_state
        sublime.set_timeout_async(
            lambda: cph_state.sweep_stale_temp_dirs(cph_state.SCRATCH_PREFIXES),
            8000)
    except Exception as e:
        print('[Algorithm Competition Assistant] scratch sweep not scheduled: %s' % e)

    try:
        # Say which install is actually running. Package Control has emptied
        # the folder install under a running user before, and the only symptom
        # was "my changes do nothing" - no error, because nothing was wrong
        # with the code that was loaded, it was just not their code.
        from .core.cph_install import describe_installs
        from .core.cph_settings import package_name
        from .core.cph_i18n import t
        lines = describe_installs(sublime.packages_path(), package_name,
                                  os.path.dirname(os.path.abspath(__file__)),
                                  VERSION)
        for line in lines:
            print('[Algorithm Competition Assistant] ' + line)
        if lines:
            sublime.status_message('%s: %s' % (package_name, t('install_check_warn')))
    except Exception as e:
        print('[Algorithm Competition Assistant] install check failed: %s' % str(e))
