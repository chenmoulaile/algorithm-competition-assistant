"""Thread-safe containers for module-level registries (docs/REFACTOR_SPEC.md sec 5.3).

A few globals are touched from the UI thread, worker threads and
plugin_unloaded at once: the compile cache, the checker compile caches, the
stress sessions map, the settings sidecar maps and the live-process tables.
They are plain dicts/sets whose call sites are spread over the module;
subclassing with a re-entrant lock keeps every call site unchanged while
making each access atomic. Iteration returns a snapshot so a concurrent
writer cannot raise "dictionary changed size during iteration".
"""

import threading
from contextlib import contextmanager


class LockedDict(dict):
    """dict with a re-entrant lock around every operation."""

    @contextmanager
    def transaction(self):
        """Hold the lock across a compound read-modify-write sequence."""
        with self._lock:
            yield self

    def __init__(self, *args, **kwargs):
        dict.__init__(self, *args, **kwargs)
        self._lock = threading.RLock()

    def __getitem__(self, key):
        with self._lock:
            return dict.__getitem__(self, key)

    def __setitem__(self, key, value):
        with self._lock:
            return dict.__setitem__(self, key, value)

    def __delitem__(self, key):
        with self._lock:
            return dict.__delitem__(self, key)

    def __contains__(self, key):
        with self._lock:
            return dict.__contains__(self, key)

    def __len__(self):
        with self._lock:
            return dict.__len__(self)

    def __iter__(self):
        with self._lock:
            return iter(list(dict.keys(self)))

    def get(self, key, default=None):
        with self._lock:
            return dict.get(self, key, default)

    def pop(self, key, *default):
        with self._lock:
            return dict.pop(self, key, *default)

    def setdefault(self, key, default=None):
        with self._lock:
            return dict.setdefault(self, key, default)

    def popitem(self):
        with self._lock:
            return dict.popitem(self)

    def clear(self):
        with self._lock:
            dict.clear(self)

    def update(self, *args, **kwargs):
        with self._lock:
            dict.update(self, *args, **kwargs)

    def keys(self):
        with self._lock:
            return list(dict.keys(self))

    def values(self):
        with self._lock:
            return list(dict.values(self))

    def items(self):
        with self._lock:
            return list(dict.items(self))

    def copy(self):
        with self._lock:
            return dict(self)

    def __repr__(self):
        with self._lock:
            return repr(dict(self))


class LockedSet(set):
    """set with a re-entrant lock around every operation."""

    @contextmanager
    def transaction(self):
        with self._lock:
            yield self

    def __init__(self, iterable=()):
        set.__init__(self, iterable)
        self._lock = threading.RLock()

    def __contains__(self, item):
        with self._lock:
            return set.__contains__(self, item)

    def __len__(self):
        with self._lock:
            return set.__len__(self)

    def __iter__(self):
        with self._lock:
            return iter(list(set.__iter__(self)))

    def add(self, item):
        with self._lock:
            return set.add(self, item)

    def discard(self, item):
        with self._lock:
            return set.discard(self, item)

    def remove(self, item):
        with self._lock:
            return set.remove(self, item)

    def pop(self):
        with self._lock:
            return set.pop(self)

    def clear(self):
        with self._lock:
            set.clear(self)

    def copy(self):
        with self._lock:
            return set(self)
