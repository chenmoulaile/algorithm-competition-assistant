"""Guard: the plugin host is Python 3.8 (builds 4050-4204) or 3.14 (4205+).

The package ships `.python-version` = `3.8`, which is what Sublime Text reads
to pick the plugin host:

  * builds 4050-4204  -> the Python 3.8 host
  * builds 4205+      -> the Python 3.14 host (3.8 was removed from the binary;
                         `3.8` in this file is the documented backwards
                         compatible spelling that selects 3.14 there)

So the code must run on BOTH ends of that range. This guard fails when the
codebase starts using syntax or stdlib APIs that only exist in a newer Python
than 3.8, and when it imports something a newer host has already removed. It
is what allowed `Popen(encoding=...)` (3.6+) to ship and break every single run
back when the host was 3.3 - see v1.4.1 in RELEASE_NOTES_CN.md.

    python tests/check_py38.py

Syntax is checked twice: ``ast.parse(..., feature_version=(3, 8))`` rejects
grammar newer than Python 3.8, and a real ``compile(src, path, 'exec')`` runs
CPython's symbol-table checks (plain ast.parse misses errors such as ``return``
outside a function, which then fail at import time in the editor).
"""

import ast
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# attribute -> minimum Python version. Anything listed here does not exist in
# the 3.8 host and must not be used.
UNSUPPORTED_ATTRS = {
    'str.removeprefix': '3.9',
    'str.removesuffix': '3.9',
    'math.lcm': '3.9',
    'math.nextafter': '3.9',
    'functools.cache': '3.9',
    'random.randbytes': '3.9',
    'ast.unparse': '3.9',
    'itertools.pairwise': '3.10',
    'itertools.batched': '3.12',
    'statistics.correlation': '3.10',
    'dataclasses.KW_ONLY': '3.10',
    'enum.StrEnum': '3.11',
    'enum.ReprEnum': '3.11',
    'typing.Self': '3.11',
    'typing.TypeIs': '3.13',
    'typing.override': '3.12',
    'asyncio.TaskGroup': '3.11',
    'datetime.UTC': '3.11',
    'contextlib.chdir': '3.11',
    'hashlib.file_digest': '3.11',
    'os.process_cpu_count': '3.13',
    'pathlib.Path.walk': '3.12',
    'os.path.isjunction': '3.12',
    'copy.replace': '3.13',
    'warnings.deprecated': '3.13',
    'inspect.getargspec': 'removed in 3.11',
    'time.clock': 'removed in 3.8',
    'locale.getdefaultlocale': 'removed in 3.15',
    'unittest.makeSuite': 'removed in 3.13',
}

# keyword arguments that did not exist before 3.9/3.10
UNSUPPORTED_CALL_KWARGS = {
    'zip': {'strict'},
    'Popen': set(),
    'run': set(),
}

# modules the 3.14 host no longer ships (removed anywhere between 3.9 and 3.14)
REMOVED_MODULES = {
    'aifc', 'asynchat', 'asyncore', 'audioop', 'cgi', 'cgitb', 'chunk',
    'crypt', 'distutils', 'dummy_threading', 'formatter', 'imghdr', 'imp',
    'lib2to3', 'macpath', 'nis', 'nntplib', 'os2emxpath', 'parser', 'pipes',
    'smtpd', 'sndhdr', 'sunau', 'symbol', 'telnetlib', 'uu', 'xdrlib',
}

# `collections.Iterable` and friends: the aliases were removed in 3.10.
REMOVED_COLLECTIONS_ALIASES = {
    'Iterable', 'Mapping', 'MutableMapping', 'Sequence', 'MutableSequence',
    'Set', 'MutableSet', 'Callable', 'Hashable', 'Sized', 'Container',
    'Iterator', 'Generator', 'Coroutine', 'Reversible', 'Collection',
}

SKIP_DIRS = {'.git', '__pycache__', '.workbuddy', 'tests', 'promo', 'dist',
             '.box-agent', '.box-agent-scratch', '.v2c', '.zcode'}

BUILTIN_GENERICS = {'list', 'dict', 'set', 'frozenset', 'tuple', 'type'}


def iter_py_files():
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for f in files:
            if f.endswith('.py'):
                yield os.path.join(base, f)


def rel(path):
    return os.path.relpath(path, ROOT).replace(os.sep, '/')


def _imported_names(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name.split('.')[0], node.lineno
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative import: this package, not the stdlib
                continue
            if node.module:
                yield node.module.split('.')[0], node.lineno


def main():
    problems = []
    files = 0
    for path in iter_py_files():
        files += 1
        try:
            with open(path, 'r', encoding='utf-8') as f:
                src = f.read()
        except Exception as e:
            problems.append('%s: unreadable (%s)' % (rel(path), e))
            continue
        try:
            # Parse with the 3.8 grammar so post-3.8 syntax fails even when CI
            # executes this guard on a newer interpreter.
            try:
                tree = ast.parse(src, filename=path, feature_version=(3, 8))
            except TypeError:
                tree = ast.parse(src, filename=path)
            # ast.parse alone skips symtable checks (allows `return` outside a
            # function); compile('exec') enforces them without running code.
            compile(src, path, 'exec')
        except SyntaxError as e:
            problems.append('%s:%s: syntax error (%s)' % (rel(path), e.lineno, e.msg))
            continue
        except (ValueError, TypeError) as e:
            problems.append('%s: compile error (%s)' % (rel(path), e))
            continue

        for name, lineno in _imported_names(tree):
            if name in REMOVED_MODULES:
                problems.append('%s:%d imports %s, which the 3.14 plugin host '
                                'no longer ships' % (rel(path), lineno, name))

        for node in ast.walk(tree):
            if isinstance(node, getattr(ast, 'Match', ())):
                problems.append('%s:%d uses match/case (3.10+)'
                                % (rel(path), node.lineno))
            if isinstance(node, getattr(ast, 'TryStar', ())):
                problems.append('%s:%d uses except* (3.11+)'
                                % (rel(path), node.lineno))
            if isinstance(node, getattr(ast, 'TypeAlias', ())):
                problems.append('%s:%d uses a type alias statement (3.12+)'
                                % (rel(path), node.lineno))
            if isinstance(node, ast.Attribute) and node.attr in REMOVED_COLLECTIONS_ALIASES \
                    and isinstance(node.value, ast.Name) and node.value.id == 'collections':
                problems.append('%s:%d uses collections.%s, removed in 3.10 '
                                '(import from collections.abc)'
                                % (rel(path), node.lineno, node.attr))
            if isinstance(node, ast.Call):
                fn = node.func
                if isinstance(fn, ast.Attribute):
                    full = '%s.%s' % (getattr(fn.value, 'id', ''), fn.attr)
                    version = UNSUPPORTED_ATTRS.get(full)
                    if version:
                        problems.append('%s:%d uses %s (%s)'
                                        % (rel(path), node.lineno, full, version))
                    name = fn.attr
                elif isinstance(fn, ast.Name):
                    name = fn.id
                else:
                    name = None
                bad = UNSUPPORTED_CALL_KWARGS.get(name)
                if bad:
                    for kw in node.keywords:
                        if kw.arg in bad:
                            problems.append('%s:%d %s(%s=) needs a newer Python'
                                            % (rel(path), node.lineno, name, kw.arg))

        # `list[int]` / `dict[str, int]` in an annotation needs 3.9+.
        for node in ast.walk(tree):
            annotation = None
            if isinstance(node, ast.AnnAssign):
                annotation = node.annotation
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                annotation = getattr(node, 'returns', None)
            if annotation is None:
                continue
            for sub in ast.walk(annotation):
                if isinstance(sub, ast.Subscript) and isinstance(sub.value, ast.Name) \
                        and sub.value.id in BUILTIN_GENERICS:
                    problems.append('%s:%d annotates with %s[...] (3.9+)'
                                    % (rel(path), sub.lineno, sub.value.id))

        # text-mode reads via open() are fine; forbidden are the subprocess ones
        for m in re.finditer(r'universal_newlines\s*=\s*True', src):
            problems.append('%s: universal_newlines uses the locale encoding '
                            '(decode/encode UTF-8 explicitly instead)'
                            % rel(path))

    if problems:
        print('Python 3.8/3.14 plugin host guard: %d problem(s)' % len(problems))
        for p in problems:
            print('  - %s' % p)
        return 1
    print('Python 3.8/3.14 plugin host guard: %d files clean' % files)
    return 0


if __name__ == '__main__':
    sys.exit(main())
