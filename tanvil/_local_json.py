"""Bounded local interchange with strict JSON and checked atomic publication."""
from contextlib import contextmanager, ExitStack
import json
import math
import os
from pathlib import Path
from shutil import copyfileobj
import stat
from tempfile import NamedTemporaryFile

from ._workspace import _inspect, _path


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate field")
    return fields


def _finite(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("expected finite JSON numbers")
    return value


def decode_json(text):
    try:
        item = json.loads(text, parse_constant=_finite, parse_float=_finite, object_pairs_hook=_unique)
        # Escaped UTF-16 code units can survive successful UTF-8 decoding.
        json.dumps(item, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        return item
    except RecursionError as exc:
        raise ValueError("JSON is too deeply nested") from exc


def read_json(path, limit):
    target = _path(path).absolute()
    try:
        info = _inspect(target)
        if not info or info.st_size > limit:
            raise ValueError("missing or oversized JSON file")
        with target.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(info, opened) or opened.st_nlink != 1 or not stat.S_ISREG(opened.st_mode):
                raise ValueError("JSON file changed while opening")
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("oversized JSON file")
        return decode_json(raw.decode("utf-8"))
    except OSError as exc:
        raise ValueError("unreadable JSON file") from exc


def encode_json(item):
    try:
        return json.dumps(item, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (RecursionError, TypeError) as exc:
        raise ValueError("invalid JSON data") from exc


def write_json(path, item, *, limit=None):
    target = _path(path).absolute()
    _inspect(target)
    raw = encode_json(item)
    if limit is not None and len(raw) > limit:
        raise ValueError("oversized JSON file")
    return _atomic_write(target, raw)


def _atomic_write(target, raw):
    with _staged(target,raw) as temp:
        os.replace(temp,target)
    return target


@contextmanager
def _staged(target,raw):
    _inspect(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    _inspect(target)
    temp = None
    try:
        with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            temp = Path(stream.name)
            stream.write(raw)
        _inspect(target)
        yield temp
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _unchanged(path, previous):
    current = _inspect(path)
    if current is None or previous is None:
        return current is previous
    return (os.path.samestat(current,previous) and current.st_size==previous.st_size
            and current.st_mtime_ns==previous.st_mtime_ns)


def _write_pair(first, second):
    """Stage both files under the workspace lock and recover a failed second replace."""
    target, raw = first
    path, body = second
    with _staged(target,raw) as new, _staged(path,body) as last, ExitStack() as discard:
        backup = None
        previous, report = _inspect(target), _inspect(path)
        if previous:
            with target.open("rb") as src, NamedTemporaryFile(dir=target.parent,delete=False) as dst:
                backup = Path(dst.name)
                discard.callback(backup.unlink,missing_ok=True)
                if not os.path.samestat(previous,os.fstat(src.fileno())):
                    raise ValueError("diagnostic changed before publication")
                copyfileobj(src,dst)
            os.utime(backup,ns=(previous.st_atime_ns,previous.st_mtime_ns))
        identity = _inspect(new)
        if not _unchanged(target,previous) or not _unchanged(path,report):
            raise ValueError("output changed before publication")
        os.replace(new,target)
        try:
            if not _unchanged(path,report):
                raise ValueError("report changed during publication")
            os.replace(last,path)
        except BaseException:
            # Never remove another writer's replacement. Leave the private backup on conflict.
            discard.pop_all()
            if not _unchanged(target,identity) or target.read_bytes()!=raw:
                note = f", prior copy in {backup.name}" if backup else ""
                raise RuntimeError("diagnostic changed during rollback"+note)
            if backup is None:
                target.unlink()
            else:
                _inspect(backup)
                os.replace(backup,target)
            raise
