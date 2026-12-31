"""Algorithm Competition Assistant - UTF-8 store & atomic file primitives.

Single home for reading user/test/sidecar text files and writing them:
* reads are strict UTF-8 and tolerate a leading UTF-8 BOM (Notepad default);
* writes are UTF-8 WITHOUT BOM and atomically replaced from a unique temp file
  in the same directory, serialized by a re-entrant lock;
* corrupt sidecars can be preserved as a uniquely named backup.

No Sublime imports at module load so cph_stats-style callers and tests can use
it directly. Python 3.8 compatible.
"""

import json
import os
import shutil
import tempfile
import threading
import time

_LOCK = threading.RLock()


def decode_utf8(raw):
    """Decode bytes as strict UTF-8, stripping one leading BOM."""
    if isinstance(raw, bytes):
        if raw.startswith(b'\xef\xbb\xbf'):
            raw = raw[3:]
        return raw.decode('utf-8')
    text = '' if raw is None else str(raw)
    if text.startswith(u'\ufeff'):
        text = text[1:]
    return text


def read_text(path):
    """Read UTF-8 text (BOM tolerated, CRLF normalized by caller if needed)."""
    with open(path, 'rb') as handle:
        raw = handle.read()
    return decode_utf8(raw).replace('\r\n', '\n').replace('\r', '\n')


def read_json(path, default=None):
    """Read BOM-tolerant UTF-8 JSON; empty file returns ``default``."""
    text = read_text(path).strip()
    if not text:
        return default
    return json.loads(text)


def atomic_write_bytes(path, data, prefix='.cph-store-'):
    """Atomically write raw bytes to path; returns True on success."""
    if not path:
        return False
    folder = os.path.dirname(path) or '.'
    tmp = None
    with _LOCK:
        try:
            if folder != '.' and not os.path.isdir(folder):
                os.makedirs(folder)
        except Exception:
            pass
        fd = None
        try:
            fd, tmp = tempfile.mkstemp(prefix=prefix, suffix='.tmp', dir=folder)
            with os.fdopen(fd, 'wb') as handle:
                fd = None
                handle.write(data)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except Exception:
                    pass
            os.replace(tmp, path)
            tmp = None
            return True
        except Exception:
            return False
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass
            if tmp is not None:
                try:
                    os.remove(tmp)
                except Exception:
                    pass


def atomic_write_text(path, text, prefix='.cph-store-'):
    """Atomically write text as UTF-8 without BOM."""
    payload = ('' if text is None else text).encode('utf-8')
    return atomic_write_bytes(path, payload, prefix=prefix)


def atomic_write_json(path, value, encode=None, pretty=False):
    """Serialize (sublime.encode_value when given, else json.dumps) and write."""
    if encode is not None:
        text = encode(value, pretty)
    else:
        text = json.dumps(value, ensure_ascii=False, indent=2 if pretty else None)
    return atomic_write_text(path, text, prefix='.cph-json-')


def preserve_corrupt(path, tag='corrupt'):
    """Move an unreadable file aside to a unique backup name; return backup path."""
    stamp = time.strftime('%Y%m%d-%H%M%S')
    backup = '%s.%s-%s.bak' % (path, tag, stamp)
    n = 1
    while os.path.exists(backup):
        n += 1
        backup = '%s.%s-%s-%d.bak' % (path, tag, stamp, n)
    try:
        if os.path.exists(path):
            os.replace(path, backup)
        return backup
    except Exception:
        try:
            if os.path.exists(path):
                shutil.copy2(path, backup)
                return backup
        except Exception:
            pass
        return ''
