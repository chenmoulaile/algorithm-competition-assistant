"""Algorithm Competition Assistant - optional precompiled header for C++ builds.

docs/REFACTOR_SPEC.md sec 3 / 8.4: a <bits/stdc++.h> + -O2 compile measured
~3.06 s here; with a precompiled header (PCH) the same compile is ~1.35 s
(2.3x) after a one-off ~6.5 s PCH build. The biggest remaining fixed cost of
every Run is the compile, so this is offered as an opt-in switch:

    "pch_enabled": false   (default; set true in the User settings)

The PCH lives under the system temp dir (or CPH_PCH_DIR for tests) and is
keyed by the compiler token plus every flag that affects code generation
(-std, -O, -D, -I ...). A different flag set builds its own PCH, so a stale
one can never be used; any build failure simply degrades to a normal compile.

This module is pure standard library (plus .cph_proc for the spawn); it does
not import Modules.
"""

import hashlib
import os
import re
import tempfile
import threading

from . import cph_proc

_TOKEN = re.compile(r'"[^"]*"|\'[^\']*\'|\S+')
_CPP_EXT = ('.cpp', '.cc', '.cxx', '.c++', '.cp')
_compile_lock = threading.Lock()


def _tokens(cmd):
    return _TOKEN.findall(cmd or '')


def _unquote(tok):
    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
        return tok[1:-1]
    return tok


def pch_dir():
    override = os.environ.get('CPH_PCH_DIR')
    if override:
        return override
    return os.path.join(tempfile.gettempdir(), 'cph-pch')


def is_cpp(source_file):
    return bool(source_file) and os.path.splitext(source_file)[1].lower() in _CPP_EXT


def _compiler_of(tokens):
    if not tokens:
        return None
    compiler = _unquote(tokens[0])
    base = os.path.basename(compiler).lower()
    if any(k in base for k in ('g++', 'clang++', 'c++')):
        return compiler
    return None


def _flag_groups(tokens):
    """Flags of a compile command that affect code generation, in order.

    Drops -o/its value, source files and the -x language selector; keeps
    -std, -O, -D/-U, -I pairs, -march, -f, -g ... as written.
    """
    flags = []
    i = 1
    n = len(tokens)
    while i < n:
        t = tokens[i]
        if t in ('-o', '-MF', '-MT', '-MQ'):
            i += 2
            continue
        if t in ('-include', '-include-pch', '-imacros', '-x'):
            i += 2
            continue
        if t.startswith('-o') and len(t) > 2 and not t.startswith('-O'):
            i += 1
            continue
        if t in ('-I', '-isystem', '-iquote', '-idirafter', '-D', '-U'):
            flags.append(t)
            if i + 1 < n:
                flags.append(tokens[i + 1])
            i += 2
            continue
        if t.startswith('-'):
            flags.append(t)
            i += 1
            continue
        # a bare token: source file, extra source or argument - not a flag
        i += 1
    return flags


def pch_paths(cmd):
    """(compiler, flags, header, gch) for a C++ compile command, or None."""
    tokens = _tokens(cmd)
    compiler = _compiler_of(tokens)
    if not compiler:
        return None
    flags = _flag_groups(tokens)
    src = compiler + '\0' + ' '.join(flags)
    key = hashlib.md5(src.encode('utf-8', 'replace')).hexdigest()[:12]
    folder = pch_dir()
    hdr = os.path.join(folder, 'cph_pch_%s.h' % key)
    return compiler, flags, hdr, hdr + '.gch'


def build_pch(compiler, flags, hdr, gch, timeout=300):
    """Build the PCH atomically; returns (ok, message). Never raises."""
    try:
        folder = os.path.dirname(hdr)
        if folder and not os.path.isdir(folder):
            os.makedirs(folder)
    except Exception as e:
        return False, str(e)
    header_text = '#include <bits/stdc++.h>\n'
    try:
        with open(hdr, 'r', encoding='utf-8') as f:
            have = f.read()
    except Exception:
        have = None
    try:
        if have != header_text:
            with open(hdr, 'w', encoding='utf-8', newline='') as f:
                f.write(header_text)
        tmp_gch = '%s.tmp-%d' % (gch, os.getpid())
        cmd = [compiler, '-x', 'c++-header', hdr] + list(flags) + ['-o', tmp_gch]
        proc = cph_proc.popen(cmd, stdout=cph_proc.subprocess.PIPE,
                              stderr=cph_proc.subprocess.STDOUT,
                              stdin=cph_proc.subprocess.DEVNULL)
        try:
            out = proc.communicate(timeout=timeout)[0]
        except cph_proc.subprocess.TimeoutExpired:
            cph_proc.kill_tree(proc)
            return False, 'PCH build timed out after %ss' % timeout
        if proc.returncode != 0:
            text = (out or b'').decode('utf-8', 'replace') if isinstance(out, bytes) else (out or '')
            try:
                if os.path.exists(tmp_gch):
                    os.remove(tmp_gch)
            except Exception:
                pass
            return False, text[-500:]
        os.replace(tmp_gch, gch)
        return True, ''
    except Exception as e:
        return False, str(e)


def enabled():
    try:
        from .cph_settings import get_settings
        return bool(get_settings().get('pch_enabled', False))
    except Exception:
        return False


def augment(cmd, source_file=None):
    """Enablement + insertion point for ProcessManager._popen_compile().

    When pch_enabled is on and this is a C++ compile with a known compiler
    token, make sure the PCH exists (build it once) and return the command
    with `-include <header>` appended; otherwise return `cmd` unchanged.
    Never raises.
    """
    try:
        if not cmd or not enabled() or not is_cpp(source_file):
            return cmd
        info = pch_paths(cmd)
        if not info:
            return cmd
        compiler, flags, hdr, gch = info
        if not os.path.isfile(gch):
            with _compile_lock:
                if not os.path.isfile(gch):
                    ok, msg = build_pch(compiler, flags, hdr, gch)
                    if not ok:
                        print('[Algorithm Competition Assistant] PCH build failed, '
                              'falling back to a normal compile: %s' % msg)
                        return cmd
        return cmd + ' -include "%s"' % hdr
    except Exception as e:
        print('[Algorithm Competition Assistant] PCH skipped: %s' % e)
        return cmd
