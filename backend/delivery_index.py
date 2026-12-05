"""Incremental delivery-history index; archive I/O never runs in HTTP workers.

Two roles. The writer (`start()`) scans the daily .jsonl files and keeps
index.json; it runs in the scan worker process (backend/scan_worker.py), or on
a thread in the server when the worker is off. The reader (`follow()`) is the
server's side when the worker writes: it parses index.json again only when the
file changes, and keeps the records the server itself appended until the
writer has them on file.
"""
import collections
import hashlib
import json
import os
import threading
import time
from pathlib import Path

from .cache import LruCache, cached_json


class DeliveryIndex:
    def __init__(self, root):
        self.root = Path(root)
        self.lock = threading.Lock()
        self.records = {}
        self.offsets = {}
        self.ready = False
        # True while records or offsets hold anything index.json does not.
        # The run loop used to checkpoint every 5 s whether or not anything had
        # changed: a 4.8 MB rewrite every pass, about 80 GB a day, for an index
        # whose source files are appended a few times a day. The indexing
        # thread was inside checkpoint() in 56 of 158 stall dumps.
        self.dirty = False
        self.stop = threading.Event()
        self.cache = self.root / 'index.json'
        self.thread = threading.Thread(target=self.run, daemon=True, name='delivery-index')
        # Writer: whether index.json says a full pass has finished.
        self.file_complete = False
        # Reader: the parse the records were built from, and what this process
        # appended since (re-applied after each reload until the file has it).
        self.following = False
        self._parsed = None
        self._parse_pool = LruCache(maxsize=1)
        self._local = collections.deque(maxlen=512)

    def start(self):
        self.thread.start()

    def follow(self):
        """Serve get() from index.json as another process writes it."""
        self.following = True

    def _refresh(self):
        """Reader: rebuild from index.json if it changed since the last read."""
        data = cached_json(self.cache, None, cache=self._parse_pool, copy=False)
        if data is self._parsed:
            return
        self._parsed = data
        records = {}
        complete = False
        if isinstance(data, dict) and data.get('version') == 1:
            complete = bool(data.get('complete'))
            # The parse is shared and never changed: entries are rebuilt, the
            # records inside them are only referenced.
            for sid, entry in (data.get('records') or {}).items():
                records[sid] = {'static': entry.get('static') or {},
                                'probes': dict(entry.get('probes') or {})}
        with self.lock:
            # This process's own records go into the new dict before it is
            # swapped in, so no get() sees them missing in between; and under
            # the same lock add() appends to _local, so none falls between
            # this snapshot and the swap.
            for record in self._local:
                self._merge(records, record)
            self.records = records
            self.ready = complete

    @staticmethod
    def _merge(records, record):
        """Put one record into `records`; True when that changed it."""
        sid = record.get('session_id')
        entry = records.setdefault(sid, {'static': {}, 'probes': {}})
        if record.get('method') == 'static_inference':
            if record.get('ts', 0) >= entry['static'].get('ts', 0) and entry['static'] != record:
                entry['static'] = record
                return True
        elif record.get('method') == 'probe_echo':
            key = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
            if key not in entry['probes']:
                entry['probes'][key] = record
                return True
        return False

    def add(self, record, remember=True):
        if not isinstance(record.get('session_id'), str):
            return
        with self.lock:
            if self.following and remember:
                self._local.append(record)
            if self._merge(self.records, record):
                self.dirty = True

    def get(self, sid):
        if self.following:
            self._refresh()
        with self.lock:
            entry = self.records.get(sid, {})
            return (dict(entry.get('static', {})),
                    list(entry.get('probes', {}).values()), self.ready)

    def load(self):
        try:
            data = json.loads(self.cache.read_text())
            if data.get('version') != 1:
                return
            for entry in data['records'].values():
                self.add(entry['static'])
                for probe in entry['probes'].values():
                    self.add(probe)
            self.offsets = data['offsets']
            self.file_complete = bool(data.get('complete'))
            with self.lock:
                self.dirty = False  # what was just read is what the file holds
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.offsets = {}

    def checkpoint(self, force=False):
        """Write index.json if anything changed since the last write.

        Returns True when the file was written.
        """
        # Records and offsets are serialized together, so a resumed reader
        # cannot skip archive records absent from its saved index.
        with self.lock:
            if not (self.dirty or force):
                return False
            # A restarted writer is not ready until its first pass ends, but
            # the file it loaded already held a full pass: the checkpoints of
            # that pass must not tell the reader the index is incomplete.
            complete = self.ready or self.file_complete
            body = json.dumps({'version': 1, 'records': self.records, 'offsets': self.offsets,
                               'complete': complete})
            # Cleared with the snapshot rather than after the write, so a
            # record added while the file is being written leaves it set for
            # the next pass. A failed write sets it again below.
            self.dirty = False
        temp = self.cache.with_name(f'.index-{os.getpid()}-{id(self)}.tmp')
        try:
            temp.write_text(body)
            temp.replace(self.cache)
        except BaseException:
            self.dirty = True
            raise
        finally:
            temp.unlink(missing_ok=True)
        self.file_complete = complete
        return True

    def scan_file(self, path):
        st = path.stat()
        inode, offset = self.offsets.get(path.name, [st.st_ino, 0])
        if inode != st.st_ino or offset > st.st_size:
            offset = 0
        if offset == st.st_size:
            return
        last_checkpoint = time.monotonic()
        budget = 0
        with path.open('rb') as stream:
            stream.seek(offset)
            while not self.stop.is_set():
                start = stream.tell()
                line = stream.readline(1024 * 1024)
                if not line:
                    break
                if not line.endswith(b'\n'):
                    # A writer may still be appending this final line. Leave
                    # the checkpoint before it so the next pass retries it.
                    break
                try:
                    record = json.loads(line)
                    if isinstance(record, dict):
                        self.add(record)
                except (ValueError, UnicodeError):
                    pass
                self.offsets[path.name] = [st.st_ino, stream.tell()]
                self.dirty = True
                budget += len(line)
                if budget >= 256 * 1024:
                    budget = 0
                    if self.stop.wait(0.02):
                        break  # yield CPU and disk time to interactive requests
                    if time.monotonic() - last_checkpoint >= 5:
                        self.checkpoint()
                        last_checkpoint = time.monotonic()

    def run(self):
        self.load()
        while not self.stop.is_set():
            try:
                # Current records arrive first while older history is imported.
                for path in sorted(self.root.glob('*.jsonl'), reverse=True):
                    self.scan_file(path)
                    if self.stop.is_set():
                        return
                with self.lock:
                    self.ready = True
                    # A reader learns that the pass finished from the file.
                    if not self.file_complete:
                        self.dirty = True
                self.checkpoint()
            except OSError:
                pass  # retry transient filesystem errors without killing indexing
            self.stop.wait(5)
