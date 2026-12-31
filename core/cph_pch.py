"""Algorithm Competition Assistant - optional precompiled header for C++.

docs/REFACTOR_SPEC.md sec 3 / 8.4: with pch_enabled (default off) C++ compiles
prebuild an umbrella header once and then pass ``-include "<header>"``.

Cross-platform support:
* GCC (g++, including MSYS2/MinGW) uses ``-include <hdr>`` with ``<hdr>.gch``;
  Clang (clang++, or Apple's clang behind ``g++`` on macOS) uses explicit
  ``-include-pch <hdr>.pch`` (Clang does not load .pch via plain -include).
* ``<bits/stdc++.h>`` is a libstdc++ extension: libc++ (macOS default) does not
  ship it. We probe once whether the compiler can preprocess it; when it cannot,
  the PCH and benchmark source use a portable set of standard C++ headers.

The PCH lives under CPH_PCH_DIR (tests) or <temp>/cph-pch and is keyed by compiler
token plus code-generation flags. Any build failure degrades to a normal compile.
Pure standard library + .cph_proc, Python 3.8 compatible.
"""

import hashlib
import os
import re
import subprocess
import tempfile
import threading

from . import cph_proc

_TOKEN = re.compile(r'"[^"]*"|\'[^\']*\'|\S+')
_CPP_EXT = ('.cpp', '.cc', '.cxx', '.c++', '.cp')
_compile_lock = threading.Lock()

_BITS_TEXT = '#include <bits/stdc++.h>\n'
_PORTABLE_NAMES = (
    'algorithm', 'array', 'bitset', 'cassert', 'cctype', 'cfloat', 'climits',
    'cmath', 'cstdio', 'cstdlib', 'cstring', 'ctime', 'deque', 'functional',
    'iomanip', 'iostream', 'iterator', 'limits', 'list', 'map', 'memory',
    'numeric', 'queue', 'set', 'sstream', 'stack', 'string', 'tuple',
    'type_traits', 'unordered_map', 'unordered_set', 'utility', 'vector',
)
PORTABLE_HEADER_TEXT = ''.join('#include <%s>\n' % name for name in _PORTABLE_NAMES)

# Caches are process-local and guarded; compiler probes run once per compiler.
_CACHE_LOCK = threading.RLock()
_KIND_CACHE = {}
_HEADER_CACHE = {}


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


def _compiler_kind(compiler, flags=None):
    """'clang' or 'gcc', detected from --version (macOS g++ is Apple Clang)."""
    key = str(compiler)
    with _CACHE_LOCK:
        cached = _KIND_CACHE.get(key)
    if cached is not None:
        return cached
    banner = ''
    try:
        proc = cph_proc.popen([compiler, '--version'],
                              stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT)
        out = proc.communicate(timeout=15)[0] or b''
        banner = out.decode('utf-8', 'replace') if isinstance(out, bytes) else str(out)
    except Exception:
        banner = ''
    low = banner.lower()
    base = os.path.basename(key).lower()
    if 'clang' in low:
        kind = 'clang'
    elif 'gcc' in low or 'g++' in low or 'gnu' in low:
        kind = 'gcc'
    else:
        kind = 'clang' if 'clang' in base else 'gcc'
    with _CACHE_LOCK:
        _KIND_CACHE[key] = kind
    return kind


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
        if t in ('-o', '-MF', '-MT', '-MQ', '-include', '-include-pch', '-imacros', '-x'):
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
        i += 1
    return flags


def _std_flags(flags):
    return [f for f in flags if f.startswith('-std=')]


def header_text_for(compiler, flags=None):
    """Umbrella header text supported by this compiler (probed once, cached)."""
    flags = list(flags or [])
    key = (str(compiler), tuple(_std_flags(flags)))
    with _CACHE_LOCK:
        cached = _HEADER_CACHE.get(key)
    if cached is not None:
        return cached
    text = PORTABLE_HEADER_TEXT
    try:
        args = [compiler, '-x', 'c++', '-E', '-'] + _std_flags(flags)
        proc = cph_proc.popen(args, stdin=subprocess.PIPE,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        proc.communicate(input=_BITS_TEXT.encode('utf-8'), timeout=30)
        if proc.returncode == 0:
            text = _BITS_TEXT
    except Exception:
        text = PORTABLE_HEADER_TEXT
    with _CACHE_LOCK:
        _HEADER_CACHE[key] = text
    return text


def benchmark_source(compiler, flags=None):
    """Source text that includes the same umbrella headers as the PCH."""
    return header_text_for(compiler, flags) + 'int main() { return 0; }\n'


def pch_paths(cmd):
    """(compiler, flags, header, prebuilt_file) for a C++ compile command, or None."""
    tokens = _tokens(cmd)
    compiler = _compiler_of(tokens)
    if not compiler:
        return None
    flags = _flag_groups(tokens)
    ext = '.pch' if _compiler_kind(compiler, flags) == 'clang' else '.gch'
    key_src = compiler + '\0' + ' '.join(flags)
    key = hashlib.md5(key_src.encode('utf-8', 'replace')).hexdigest()[:12]
    folder = pch_dir()
    hdr = os.path.join(folder, 'cph_pch_%s.h' % key)
    return compiler, flags, hdr, hdr + ext


def include_flag(compiler, hdr, pch_file):
    """Driver flag that actually loads pch_file (verified on GCC and Clang)."""
    if _compiler_kind(compiler) == 'clang':
        return '-include-pch "%s"' % pch_file
    return '-include "%s"' % hdr


def _run_pch_build(compiler, flags, hdr, tmp_out, final_pch, header_text, timeout):
    try:
        with open(hdr, 'r', encoding='utf-8') as handle:
            have = handle.read()
    except Exception:
        have = None
    try:
        if have != header_text:
            tmp_h = '%s.tmp-%d.h' % (os.path.splitext(hdr)[0], os.getpid())
            try:
                with open(tmp_h, 'w', encoding='utf-8', newline='') as handle:
                    handle.write(header_text)
                os.replace(tmp_h, hdr)
            finally:
                if os.path.exists(tmp_h):
                    try:
                        os.remove(tmp_h)
                    except Exception:
                        pass
        cmd = [compiler, '-x', 'c++-header', hdr] + list(flags) + ['-o', tmp_out]
        proc = cph_proc.popen(cmd, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE,
                              stdin=subprocess.DEVNULL)
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            cph_proc.kill_tree(proc)
            return False, 'PCH build timed out after %ss' % timeout
        if proc.returncode != 0:
            raw = (out or b'') + b'\n' + (err or b'')
            text = raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else str(raw)
            return False, text[-500:]
        os.replace(tmp_out, final_pch)
        return True, ''
    except Exception as e:
        return False, str(e)


def build_pch(compiler, flags, hdr, gch, timeout=300):
    """Build the PCH atomically to `gch` (.gch for GCC, .pch for Clang)."""
    folder = os.path.dirname(hdr)
    tmp_out = '%s.build-%d.tmp' % (gch, os.getpid())
    try:
        if folder and not os.path.isdir(folder):
            os.makedirs(folder)
    except Exception as e:
        return False, str(e)
    try:
        text = header_text_for(compiler, flags)
        ok, msg = _run_pch_build(compiler, flags, hdr, tmp_out, gch, text, timeout)
        if not ok and text != PORTABLE_HEADER_TEXT:
            ok, msg = _run_pch_build(compiler, flags, hdr, tmp_out, gch,
                                     PORTABLE_HEADER_TEXT, timeout)
        if not ok:
            return False, msg
        return True, ''
    except Exception as e:
        return False, str(e)
    finally:
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except Exception:
                pass


def enabled():
    try:
        from .cph_settings import get_settings
        return bool(get_settings().get('pch_enabled', False))
    except Exception:
        return False


def augment(cmd, source_file=None):
    """Enablement + insertion point for ProcessManager._popen_compile().

    When pch_enabled is on and this is a C++ compile with a known compiler
    token, ensure the PCH exists (build once) and append `-include <header>`.
    Any failure returns `cmd` unchanged. Never raises.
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
        return cmd + ' ' + include_flag(compiler, hdr, gch)
    except Exception as e:
        print('[Algorithm Competition Assistant] PCH skipped: %s' % e)
        return cmd
