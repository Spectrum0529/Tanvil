"""Local MCP workspace boundary. As in staging, parents must remain private and stable."""
from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import struct
from threading import local
import time


_SHA = re.compile(r"[a-f0-9]{64}")
_LIST_LIMIT = 128
_UNSET = object()


def _path(value):
    if not isinstance(value, (str, os.PathLike)):
        raise ValueError("expected a local path")
    text = os.fspath(value)
    windows = PureWindowsPath(text)
    path = Path(text)
    parts = windows.parts[1:] if windows.anchor else windows.parts
    if (not text or windows.drive.startswith("\\\\") or windows.anchor and not path.is_absolute()
            or any(part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
                   or part.partition(".")[0].rstrip().upper() == "CLOCK$"
                   or re.search(r'[<>:"|?*\x00-\x1f]', part) for part in parts)):
        raise ValueError("ambiguous, reserved or non-local path")
    return path


def _entry(path, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        raise ValueError("symbolic links and reparse points are forbidden")
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("expected a directory")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("expected a regular file without hard links")
    return info


def _inspect(path, *, directory=False):
    """lstat from the anchor down, including dangling links and NTFS junctions."""
    for part in reversed(path.parents):
        if _entry(part, True) is None:
            return None
    return _entry(path, directory)


@contextmanager
def _workspace_lock(root, *, create=False, read=False, timeout=60.):
    """One reentrant writer per physical local directory, without touching read-only workspaces."""
    info = _inspect(root, directory=True)
    if info is None and create:
        root.mkdir(parents=True, exist_ok=True)
        info = _inspect(root, directory=True)
    if info is None:
        if create:
            raise ValueError("workspace disappeared")
        yield False
        return
    with _exclusive(root, (info.st_dev, info.st_ino), timeout, read):
        if not os.path.samestat(info, root.lstat()):
            raise ValueError("workspace changed while acquiring lock")
        yield True


_owned = local()

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel.CreateFileW.argtypes = (wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,wintypes.LPVOID,
                                    wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE)
    _kernel.CreateFileW.restype = wintypes.HANDLE
    _kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel.GetFileInformationByHandle.argtypes = (wintypes.HANDLE,wintypes.LPVOID)
    _kernel.GetFileInformationByHandleEx.argtypes = (wintypes.HANDLE,ctypes.c_int,wintypes.LPVOID,wintypes.DWORD)

    _kernel.CreateMutexExW.argtypes = (wintypes.LPVOID,wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD)
    _kernel.CreateMutexExW.restype = wintypes.HANDLE

    class _FileIdInfo(ctypes.Structure):
        _fields_ = (("volume",ctypes.c_uint64),("file_id",ctypes.c_ubyte*16))

    class _ByHandleInfo(ctypes.Structure):
        _fields_ = (("attributes",wintypes.DWORD),("times",wintypes.FILETIME*3),("volume",wintypes.DWORD),
                    ("size",wintypes.DWORD*2),("links",wintypes.DWORD),("high",wintypes.DWORD),("low",wintypes.DWORD))

    def _directory_keys(directory):
        # Keep the full file ID where available. Every writer also needs the shared 64-bit key.
        info = _FileIdInfo()
        if _kernel.GetFileInformationByHandleEx(directory,18,ctypes.byref(info),ctypes.sizeof(info)):
            yield bytes(info).hex()
        else:
            error = ctypes.get_last_error()
            if error not in (1,50,87):
                raise ctypes.WinError(error)
        basic = _ByHandleInfo()
        if not _kernel.GetFileInformationByHandle(directory,ctypes.byref(basic)):
            raise ctypes.WinError(ctypes.get_last_error())
        yield f"64-{basic.volume:08x}{basic.high:08x}{basic.low:08x}"

    def _try_lock(root, read):
        # A directory opened for listing denies concurrent add-file handles.
        # A writer must share writes for atomic renames *within* the directory.
        directory = _kernel.CreateFileW(str(root),1 if read else 2,1 if read else 3,None,3,0x02200000,None)
        if directory == wintypes.HANDLE(-1).value:
            error = ctypes.get_last_error()
            if error!=32:
                raise ctypes.WinError(error)
            return None
        handles = [directory]
        if read:
            return handles
        try:
            for name in _directory_keys(directory):
                ctypes.set_last_error(0)
                token = _kernel.CreateMutexExW(None, "Global\\Tanvil-"+name,0,0x100000)
                error = ctypes.get_last_error()
                if not token:
                    raise ctypes.WinError(error, "cannot open the global Tanvil workspace mutex")
                handles.append(token)
                if error==183:  # ERROR_ALREADY_EXISTS
                    break
            else:
                return handles
        except BaseException:
            _close_lock(handles)
            raise
        _close_lock(handles)

    def _close_lock(handles):
        for handle in reversed(handles):
            _kernel.CloseHandle(handle)
else:
    import fcntl

    def _try_lock(root, read):
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, (fcntl.LOCK_SH if read else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            os.close(fd)
        except BaseException:
            os.close(fd)
            raise

    _close_lock = os.close


@contextmanager
def _exclusive(root, key, timeout, read=False):
    held = _owned.__dict__.setdefault(os.getpid(), {})
    if key in held:
        if held[key] and not read:
            raise ValueError("cannot promote a workspace read lock")
        yield
        return
    deadline = time.monotonic()+timeout
    while (handle := _try_lock(root, read)) is None:
        if time.monotonic()>=deadline:
            raise TimeoutError("workspace writer busy")
        time.sleep(.02)
    try:
        held[key] = read
        yield
    finally:
        held.pop(key,None)
        _close_lock(handle)


_SUFFIXES = ("", "-wal", "-shm", "-journal")
_CATALOG_FILES = frozenset("catalog.sqlite3"+suffix for suffix in _SUFFIXES)
_MEMORY_FILES = frozenset("memory.sqlite3"+suffix for suffix in _SUFFIXES)


def _has_store(root,names=_CATALOG_FILES | _MEMORY_FILES):
    """Check live names in one bounded directory read, including dangling links."""
    try:
        with os.scandir(root) as entries:
            for i,entry in enumerate(entries):
                if entry.name.lower() in names:
                    return True
                if i>=63 or not entry.name.isascii():
                    break
            else:
                return False
    except OSError:
        pass
    # Let the filesystem resolve aliases and casing. Propagate access errors.
    for name in names:
        try:
            (root/name).lstat()
            return True
        except FileNotFoundError:
            pass
    return False


def _formula_snapshot(root):
    # Avoid locking or creating a directory for a workspace without custom formulas.
    try:
        (root / "formulas.json").lstat()
    except FileNotFoundError:
        return ()
    from .formulas import _read, _validate
    with _workspace_lock(root, read=True):
        return _validate(_read(root))


def _memory_stamp(root):
    # Only observe names here. _snapshot inspects the full path before opening.
    def identity(path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino, info.st_nlink, info.st_size, info.st_mtime_ns

    return tuple(identity(root / ("memory.sqlite3" + suffix)) for suffix in _SUFFIXES)


def check_memory(root,index=None):
    if _has_store(root,_MEMORY_FILES):
        from ._memory_db import read_db
        with read_db(Workspace(root)) as db:
            if index is not None and db is not None:
                index.memory(db)


def _wal_header(catalog, wal):
    """Validate SQLite WAL framing before SQLite can silently ignore an invalid log."""
    with catalog.open("rb") as stream:
        stream.seek(16)
        page_size = int.from_bytes(stream.read(2), "big")
    if page_size == 1:  # The database header encodes 65536 in a two-byte field.
        page_size = 65536
    with wal.open("rb") as stream:
        header = stream.read(32)
    if len(header) != 32:
        raise ValueError("incomplete workspace WAL header")
    magic, version, size = struct.unpack_from(">III", header)
    if (magic not in (0x377F0682, 0x377F0683) or version != 3007000 or size != page_size
            or not 512 <= size <= 65536 or size & (size - 1)
            or (wal.stat().st_size - 32) % (24 + size)):
        raise ValueError("invalid workspace WAL format or frame length")
    # SQLite file format §4.2. Only the input words depend on the magic's low bit.
    a = b = 0
    for x, y in struct.iter_unpack(">II" if magic & 1 else "<II", header[:24]):
        a = (a + x + b) & 0xFFFFFFFF
        b = (b + y + a) & 0xFFFFFFFF
    if (a, b) != struct.unpack_from(">II", header, 24):
        raise ValueError("invalid workspace WAL header checksum")
    return size, header[16:24]


def _has_commit(wal, page_size, salt):
    # A restarted log can retain old frames. Only a current-salt commit is evidence
    # of a lost transaction when SQLite reports zero recoverable frames.
    with wal.open("rb") as stream:
        stream.seek(32)
        while frame := stream.read(24):
            if frame[8:16] == salt and int.from_bytes(frame[4:8], "big"):
                return True
            stream.seek(page_size, os.SEEK_CUR)
    return False


@contextmanager
def _snapshot(root, filename="catalog.sqlite3"):
    if filename not in ("catalog.sqlite3", "memory.sqlite3"):
        raise ValueError("unexpected workspace database")
    if filename == "memory.sqlite3":
        # read_db already holds a read lock until the private copy is stable.
        with _database(root, filename) as uri:
            yield uri
        return
    with _workspace_lock(root,read=True) as present:
        if not present:
            yield None
        else:
            with _database(root, filename) as uri:
                yield uri


@contextmanager
def _database(root, filename):
    catalog = root / filename
    wal = root / (filename + "-wal")
    # _workspace_lock checked every ancestor once. These four paths are direct children.
    main, frames = _entry(catalog), _entry(wal)
    shm = _entry(root / (filename + "-shm"))
    journal = _entry(root / (filename + "-journal"))
    if journal or (not main and (frames or shm)) or (main and not main.st_size):
        raise ValueError("incomplete or corrupt workspace catalog")
    if not main:
        yield None
        return
    has_wal = frames and frames.st_size
    if not has_wal and filename != "memory.sqlite3":
        yield catalog.as_uri() + "?mode=ro&immutable=1"
        return
    # Memory can be checkpointed after the WAL stat. Read it on a private
    # copy even without frames. Never let SQLite modify a live WAL or SHM.
    import shutil
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / catalog.name
        shutil.copyfile(catalog, copy)
        if has_wal:
            import sqlite3
            log = Path(tmp) / wal.name
            shutil.copyfile(wal, log)
            page_size, salt = _wal_header(copy, log)
            with closing(sqlite3.connect(copy)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 32 << 20)
                db.execute("PRAGMA foreign_keys=ON")
                busy, count, done = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                if busy or count < 0 or done != count:
                    raise ValueError("incomplete or corrupt workspace WAL")
                if count == 0 and _has_commit(log, page_size, salt):
                    raise ValueError("unreadable committed workspace WAL frame")
        yield copy.as_uri() + "?mode=ro&immutable=1"


def _summarize(db, *, visit=None, limit=_LIST_LIMIT, sources=None, selections=None):
    from .session import _current_table, _decode, _has_screens, _origins

    result = dict(datasets=[], datasets_total=0, truncated=False,
                  research_trials=dict(count=0, eval_count=0, compressed=0, by_scope={}))
    if db is None:
        return result
    def dataset(digest, market, mode, synthetic):
        result["datasets_total"] += 1
        if sources is not None:
            sources.add(digest,market,mode,synthetic)
        if limit is None or len(result["datasets"]) < limit:
            result["datasets"].append(dict(sha256=digest, dataset_sha256=market, price_mode=mode))
        else:
            result["truncated"] = True
    has_trials = _current_table(db,dataset=dataset,link=sources.link if sources is not None else None)
    if db.execute("PRAGMA integrity_check(1)").fetchone()[0] != "ok":
        raise ValueError("corrupt workspace catalog")
    if has_trials:
        trials = result["research_trials"]
        scopes = trials["by_scope"]
        # Validate one record at a time, including SQL/JSON identity and payload.
        for record in db.execute("SELECT * FROM research_trials NOT INDEXED"):
            row = _decode(record)
            if (type(row["reset_day"]) is not int or not 0 <= row["reset_day"] <= row["start_day"]
                    or not _SHA.fullmatch(row["calendar_sha256"])):
                raise ValueError("corrupt research calendar or reset day")
            trials["count"] += 1
            trials["eval_count"] += row["eval_count"]
            trials["compressed"] += int("return_blocks" in row)
            scopes[row["scope"]] = scopes.get(row["scope"], 0) + 1
            if sources is not None and row.get("ancestors"):
                sources.link(row["dataset_sha256"],_origins([row]))
            if visit is not None:
                visit(row)
    if _has_screens(db):
        from ._screens import headers
        count = 0
        for screen in headers(db):
            count += 1
            if sources is not None and screen.get("ancestors"):
                sources.link(screen["dataset_sha256"],_origins([screen]))
        result["research_screens"] = count
    if has_trials:
        from ._decisions import exists, inventory
        if exists(db):
            result["research_selections"] = inventory(db,selections)
    return result


def _registered_file(root,digest):
    source = root / (digest + ".parquet")
    if not _inspect(source):
        raise ValueError("missing workspace Parquet file")
    return source


class _Sources:
    """One snapshot of declarations and parent links, shared by dataset identity."""
    def __init__(self,root,*,catalog_only=False):
        self.root, self.files, self._cache, self.links = root, {}, {}, {}
        self._axes = {}
        self._spans = {}
        self.sealed = {}
        self.trials = {}
        self.catalog_only, self.marked, self.raw = catalog_only,set(),set()

    def memory(self,db):
        from ._memory_db import lineage_links
        for key,parents in lineage_links(db):
            self.link(key,parents)
        if not self.catalog_only:
            for key,mode,end in db.execute(
                    "SELECT dataset_sha256,price_mode,MAX(end_day) FROM holdout_locks "
                    "WHERE status IN ('active','consumed') GROUP BY dataset_sha256,price_mode"):
                self.sealed[key,mode] = end

    def add(self,digest,key,mode,synthetic):
        self.files.setdefault(key,[]).append((digest,mode))
        if synthetic:
            self.marked.add(key)

    def link(self,key,parents):
        if parents:
            self.links.setdefault(key,{}).update(dict.fromkeys(parents))

    def active_parents(self,key,parents):
        """Reconcile the same live MCP identity before persistence and registration."""
        if key not in self.active:
            return parents
        previous = self.active[key][0]._parents
        if parents == previous:
            return previous
        old,new = dict(previous),dict(parents)
        if not (old.keys() <= new.keys() or new.keys() <= old.keys()):
            raise ValueError("conflicting origins for the same market")
        # An unknown shift can become precise. Two different precise shifts
        # must fail here, before the workspace publishes a new artifact.
        from .session import _origins
        return _origins([dict(ancestors=parents)],previous)

    def check_pending(self,updates,*,saving=False):
        if saving:
            # Saved links are durable. A combined warning cannot identify which input was marked.
            for key,(_,marked,raw) in list(updates.items()):
                if not (marked or raw):
                    del updates[key]
        if updates and len(self.links.keys() | self.raw | self.marked | updates.keys())>4096:
            raise ValueError("too many transient inputs; persist the inputs or start a new session")

    def _read(self,key):
        if self.catalog_only:
            return (),key in self.marked,False
        if key not in self.files:
            return (),False,False
        if key not in self._cache:
            from .data import DataLimits, _lineage
            from .staging import footer_size
            parents = []
            synthetic = raw = False
            for digest,mode in self.files[key]:
                aux = {}
                footer_size(_registered_file(self.root,digest),limits=DataLimits(max_cols=4096),auxiliary=aux)
                synthetic |= b"tanvil.synthetic" in aux
                raw |= aux.get(b"tanvil.price_mode")==b"raw"
                if b"tanvil.lineage" in aux:
                    chain = _lineage(aux,mode)
                    if next(iter(chain))!=key:
                        raise ValueError("mismatched overlay lineage")
                    parents.extend(chain.items())
                    if b"tanvil.coverage" in aux:
                        self._spans.setdefault(key,[]).append((aux[b"tanvil.coverage"],tuple(chain.items())[1:]))
            if synthetic!=(key in self.marked):
                raise ValueError("inconsistent registered synthetic declaration")
            self._cache[key] = parents,synthetic,raw
        return self._cache[key]

    def resolve(self,key,parents=(),*,catalog=None,mode=None,read_trial=None,transient=None,derived=False):
        # A trial-only catalog may contain no lineage at all. Check for
        # recorded parents before loading the holdout graph.
        def records(k):
            # Entries are complete for one identity in this read transaction.
            if (k,mode) in self.trials:
                return self.trials[k,mode]
            from .session import _trial_parents
            return _trial_parents(catalog,k,mode,read_trial if k==key else None)
        bare = transient is None and not self.files and not parents and key not in self.links
        if bare:
            parents = records(key) if catalog is not None else ()
            if not parents:
                return (),False,False
        from ._holdout import _resolve
        def expand(k):
            # A new derivation can inherit from its inputs, never cite the
            # previous output as evidence of how this one was constructed.
            if derived and k==key:
                return
            yield from self._read(k)[0]
            yield from self.links.get(k,())
            if transient is not None:
                yield from transient.links.get(k,())
            if catalog is not None and not (bare and k==key):
                yield from records(k)
        offsets = _resolve(key,parents,expand)
        synthetic = any(self._read(k)[1] for k in offsets)
        raw = any(self._read(k)[2] for k in offsets)
        if transient is not None:
            synthetic |= not transient.marked.isdisjoint(offsets)
            raw |= not transient.raw.isdisjoint(offsets)
        del offsets[key]
        return tuple(offsets.items()),synthetic,raw

    def calendar(self,key,mode,budget,limits):
        """Read the registered axis under the same file, byte and working set limits."""
        from copy import copy
        from .data import DataError, _limit
        from .staging import MAX_FILES, LIMIT
        digest, _ = self.files[key][-1]
        if (budget.files >= _limit(limits,"max_files",MAX_FILES)
                or budget.raw_bytes+_registered_file(self.root,digest).stat().st_size>_limit(limits,"input_bytes",LIMIT)):
            raise DataError("SOURCE_LIMIT","combined snapshot input limit exceeded")
        check = copy(budget)
        check.index = check.workspace = check.companion = check.transient = check.observed = None
        days = Workspace(self.root)._registered(key,mode,index=self,budget=check,limits=limits).dates
        budget.remaining,budget.files = check.remaining,check.files
        budget.raw_bytes,budget.expanded_bytes = check.raw_bytes,check.expanded_bytes
        return days

    def portable(self,market,budget,limits,*,local=False,catalog=None,derived=False,read_trial=None):
        """Do not export an inferred offset past the end of its short source."""
        # Even a snapshot that declares parents can learn more in this
        # workspace. Resolve the complete chain before any further export.
        data = getattr(market,"data",market)
        parents = self._declarations(market,catalog,read_trial,derived=derived)
        if not parents:
            return data
        from ._calendar import portable
        return portable(self,data,parents,budget,limits,catalog,local)

    def _declarations(self,market,catalog,read_trial=None,*,derived=False):
        from .data import DataError
        data = getattr(market,"data",market)
        parents,synthetic,raw = self.resolve(data.dataset_sha256,market._parents,
                                            catalog=catalog,mode=data.price_mode,read_trial=read_trial,derived=derived)
        if synthetic and "synthetic_market" not in data.warnings:
            raise DataError("INVALID_POLICY","cannot drop a registered synthetic declaration; reload the market")
        if raw and not data._declared_raw:
            raise DataError("INVALID_POLICY","cannot drop a registered price_mode declaration; reload the market")
        return parents

    def check(self,market,catalog=None,read_trial=None,*,budget=None,limits=None):
        if budget is None and not self.files and not self.sealed:
            catalog = None
        parents = self._declarations(market,catalog,read_trial)
        if not parents:
            return ()
        from ._calendar import check_calendar, _portable_offsets
        pending,_ = check_calendar(self,getattr(market,"data",market),parents,budget,limits,catalog=catalog)
        return _portable_offsets(parents,pending) if pending else parents


def disclose(root, db, items):
    """Project later declarations on copies, using only the catalog and memory snapshot."""
    from .session import _current_table
    from .report import provenance
    if db is None or not items:
        return
    index = _Sources(root,catalog_only=True)
    _current_table(db,dataset=index.add,link=index.link)
    if not index.marked:
        return
    check_memory(root,index)
    synthetic = {}
    for row in items:
        key = row["dataset_sha256"]
        if key not in synthetic:
            synthetic[key] = index.resolve(key,catalog=db,mode=row["price_mode"])[1]
        if synthetic[key] and "synthetic_market" not in row["warnings"]:
            if "screen_id" in row or "selection_id" in row:
                row["warnings"].append("synthetic_market")
            else:
                row.update(provenance([row],market_warnings=("synthetic_market",)))
            row["late_synthetic"] = True


class Workspace:
    def __init__(self, root, allow_read=()):
        self.root = _path(root).absolute()
        self._roots = (self.root, *(_path(folder).absolute() for folder in allow_read))
        for folder in self._roots:
            _inspect(folder, directory=True)

    def _catalog(self, *, limit=_LIST_LIMIT, visit=None, sources=None, selections=None):
        from .session import _catalog
        with _catalog(self.root, overview=True, memory_checked=True) as db:
            return _summarize(db, limit=limit, visit=visit, sources=sources, selections=selections)

    def _datasets(self, *, visit=None, limit=None):
        return self._catalog(visit=visit, limit=limit)["datasets"]

    def _inventory(self,visit=None,*,selections=None):
        index = _Sources(self.root)
        check_memory(self.root,index)
        datasets = self._catalog(visit=visit, limit=None, sources=index,selections=selections)["datasets"]
        return datasets,index

    def check(self,market=None):
        if market is None:
            self.info()
            return
        from .session import _catalog
        with _catalog(self.root,overview=True,bound=market) as db:
            _summarize(db,limit=0)

    def info(self):
        check_memory(self.root)
        return self._catalog()

    def _dataset(self, dataset_sha256, price_mode=_UNSET, index=None, budget=None):
        if not isinstance(dataset_sha256, str) or not _SHA.fullmatch(dataset_sha256.lower()):
            raise ValueError("expected a SHA-256 digest")
        wanted = dataset_sha256.lower()
        if index is None:
            _,index = self._inventory()
        if wanted not in index.files:
            raise ValueError("unknown dataset_sha256")
        digest, mode = index.files[wanted][-1]
        if price_mode is not _UNSET and price_mode != mode:
            raise ValueError("price_mode conflicts with the catalog dataset")
        source = _registered_file(self.root,digest)
        with source.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError("workspace Parquet SHA-256 mismatch")
        if budget is not None:
            budget.parents,budget.synthetic,budget.declared_raw = index.resolve(wanted)
        return source, mode, wanted

    def _registered(self, dataset_sha256, price_mode=_UNSET, *, index=None, budget=None, limits=None, transient=None):
        from .data import _Budget
        from ._panels import _load
        budget = budget or _Budget(limits)
        source, mode, wanted = self._dataset(dataset_sha256, price_mode, index,budget)
        market = _load(source,budget,price_mode=mode,limits=limits,synthetic=budget.synthetic,
                       transient=transient)
        if market.dataset_sha256 != wanted:
            raise ValueError("workspace dataset_sha256 mismatch")
        return market

    def _input(self, path):
        source = self.root / _path(path)
        for root in self._roots:
            if source.is_relative_to(root):
                # Rebase on the configured spelling even on case-sensitive NTFS.
                source = root / source.relative_to(root)
                break
        else:
            raise ValueError("source outside workspace and allowed read roots")
        return source

    def _before_save(self):
        self.check()
        # storage.save may open an existing content-addressed destination.
        if self.root.exists():
            with os.scandir(self.root) as entries:
                for entry in entries:
                    if re.fullmatch(r"[0-9a-f]{64}\.parquet", entry.name.lower()):
                        _inspect(Path(entry.path))

    def sync(self, source, *, dataset_sha256, on_overlap="error", dedup="error", limits=None):
        from ._sync import reconcile
        return reconcile(self, self._input(source), dataset_sha256, on_overlap, dedup, limits=limits)

    def _file_options(self, symbol_map=_UNSET, unmapped_symbol=_UNSET, **options):
        if symbol_map is _UNSET:
            if unmapped_symbol is not _UNSET:
                raise ValueError("unmapped_symbol requires symbol_map")
            return options
        from ._holdout import check_path
        source = self._input(symbol_map)
        check_path(self,source)
        options["symbol_map"] = source
        if unmapped_symbol is not _UNSET:
            options["unmapped_symbol"] = unmapped_symbol
        return options

    def load(self, path=None, dataset_sha256=None, price_mode=_UNSET, dedup=_UNSET, persist=_UNSET, *,
             symbol_map=_UNSET, unmapped_symbol=_UNSET,
             limits=None, compact_static_features=_UNSET, synthetic=_UNSET, max_panel_cells=None, max_import_mb=None,
             max_input_mb=None, max_files=None, option_manifest=None, option_quotes=None, _transient=None):
        from .data import _Budget, _input_limits
        from ._panels import _load

        known, observed = _transient or (None,None)
        policy = _input_limits(max_panel_cells, max_import_mb, max_input_mb, max_files)
        if policy is not None:
            if limits is not None:
                raise ValueError("specify limits or individual limits only")
            limits = policy

        adding = option_manifest is not None or option_quotes is not None
        if adding:
            from ._holdout import check_path
            if option_manifest is None or option_quotes is None:
                raise ValueError("provide option_manifest and option_quotes together")
            for item in (option_manifest,option_quotes):
                check_path(self,item)
        budget = _Budget(limits,observed=observed)
        if (path is None) == (dataset_sha256 is None):
            raise ValueError("specify exactly one of path or dataset_sha256")
        if dataset_sha256 is not None:
            if symbol_map is not _UNSET or unmapped_symbol is not _UNSET:
                raise ValueError("symbol mapping is only valid for path imports")
            if synthetic is not _UNSET:
                raise ValueError("synthetic is only valid for path imports")
            if compact_static_features is not _UNSET:
                raise ValueError("compact_static_features is only valid for path imports")
            if dedup is not _UNSET or not adding and persist is not _UNSET:
                raise ValueError("dedup and persist are only valid for path imports")
            _,index = self._inventory()
            market = self._registered(dataset_sha256, price_mode, index=index,budget=budget, limits=limits,transient=known)
            market = index.portable(market,budget,limits,local=True)
        else:
            price_mode = "raw" if price_mode is _UNSET else price_mode
            dedup = "error" if dedup is _UNSET else dedup
            source = self._input(path)
            budget.workspace = self.root
            if persist is _UNSET or persist:
                self._before_save()
            compact = False if compact_static_features is _UNSET else compact_static_features
            market = _load(source,budget,price_mode=price_mode,dedup=dedup,limits=limits,
                           workspace=self.root if not adding and (persist is _UNSET or persist) else None,
                           compact_static_features=compact, synthetic=False if synthetic is _UNSET else synthetic,
                           transient=known, **self._file_options(symbol_map,unmapped_symbol))
            if adding or persist is False:
                from .session import _catalog
                with _catalog(self.root,bound=market,budget=budget,limits=limits):
                    pass
        if adding:
            from ._option_io import remaining
            from .options import with_options
            from .sdk import prepare_market
            prepare_market(market,cache_bytes=0)._guard(self.root)
            cap = remaining(limits,budget)
            target = self.root if persist is _UNSET or persist else None
            budget.observe(market.dataset_sha256,market._parents,"synthetic_market" in market.warnings,market._declared_raw)
            combined = with_options(market,self._input(option_manifest),self._input(option_quotes),limits=cap)
            return budget.derived(combined,cap,target)
        return market

    def diagnostic_path(self, name):
        return self._output(name, "diagnostic", ".json")

    def order_path(self, name):
        return self._output(name, "order", ".json")

    def report_path(self, name):
        return self._output(name, "report", ".html")

    def _output(self, name, kind, suffix):
        relative = _path(name)
        if relative.anchor or relative.suffix.lower() != suffix or not os.fspath(name).lower().endswith(suffix):
            raise ValueError(f"expected a relative {suffix} {kind} name")
        target = self.root / (kind+"s") / relative
        _inspect(target)
        return target
