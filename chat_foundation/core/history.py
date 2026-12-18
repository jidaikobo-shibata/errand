"""Private, atomic local conversation snapshots; no product or GUI dependencies."""
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
import json
import fcntl
import os
from pathlib import Path
import re
import stat
import threading
import time
from uuid import uuid4

MAX_BYTES = 8 * 1024 * 1024
ID = re.compile(r'[a-f0-9]{32}\Z')


def new_record(assistant='AI'):
    return dict(version=1, id=uuid4().hex, title='新しいお願い', assistant=assistant,
                updated=time.time(), pinned=False, messages=[], draft='', attachments=[],
                model='', effort=None, state='draft', summary=None)


def validate_record(value):
    """Explicit fields only: never persist transport messages, credentials or approvals."""
    if (not isinstance(value, dict) or type(value.get('version')) is not int
            or value.get('version') != 1 or not isinstance(value.get('id'), str)
            or not ID.fullmatch(value['id'])):
        raise ValueError('会話の保存形式が正しくありません。')
    result = new_record()
    for name in result:
        if name in value:
            result[name] = deepcopy(value[name])
    for name in ('title', 'assistant', 'draft', 'model', 'state'):
        if not isinstance(result[name], str):
            raise ValueError('会話の文字列が正しくありません。')
    if (not isinstance(result['updated'], (float, int)) or isinstance(result['updated'], bool)
            or not 0 < result['updated'] < 253402300800 or not isinstance(result['pinned'], bool)
            or result['effort'] is not None and not isinstance(result['effort'], str)
            or result['summary'] is not None and not isinstance(result['summary'], str)):
        raise ValueError('会話の情報が正しくありません。')
    if not isinstance(result['attachments'], list) or any(not isinstance(p, str) for p in result['attachments']):
        raise ValueError('添付の情報が正しくありません。')
    if not isinstance(result['messages'], list):
        raise ValueError('発言の情報が正しくありません。')
    messages = []
    for msg in result['messages']:
        if (not isinstance(msg, dict) or any(not isinstance(msg.get(k), str) for k in ('heading', 'text'))
                or not isinstance(msg.get('markdown'), bool)):
            raise ValueError('発言の形式が正しくありません。')
        clean = {k: msg[k] for k in ('heading', 'text', 'markdown')}
        clean['timing'] = msg.get('timing', '') if isinstance(msg.get('timing', ''), str) else ''
        clean['timing_detail'] = msg.get('timing_detail', '') if isinstance(msg.get('timing_detail', ''), str) else ''
        messages.append(clean)
    result['messages'] = messages
    return result


class HistoryListing(list):
    """List-compatible result with a sanitized count of rejected records."""
    def __init__(self, records=(), *, unreadable_count=0):
        super().__init__(records)
        self.unreadable_count = unreadable_count


class HistoryStore:
    """Ordered private snapshots, lightweight metadata and bounded pending bodies.

    Only the worker owns the metadata cache. File signatures invalidate it after
    external edits; no new on-disk format or migration is required. A None path
    is a completely isolated in-memory store for tests.
    """
    META_FIELDS = ('version', 'id', 'title', 'assistant', 'updated', 'pinned', 'state')

    def __init__(self, path=None):
        self.path = Path(path) if path is not None else None
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='conversation-history')
        self._memory = {}
        self._active = {}
        self._lock = threading.Lock()
        self._fd = None
        self._metadata = None
        self._unreadable_count = 0
        self._signatures = {}
        self._writes = {}
        self._prune_entry = None
        self._closed = False

    def activate(self, identifier):
        with self._lock:
            self._active[identifier] = self._active.get(identifier, 0) + 1

    def deactivate(self, identifier):
        # Release only when earlier saves have completed. A queued older cleanup
        # must not expire this record while its final snapshot is still pending.
        with self._lock:
            if self._prune_entry is not None:
                self._prune_entry[0].append(identifier)
                return self._prune_entry[1]
            self._writes.clear()
            entry = [[identifier], None]
            self._prune_entry = entry
            entry[1] = self._pool.submit(self._release_and_prune, entry)
            return entry[1]

    def _release_and_prune(self, entry):
        with self._lock:
            if self._prune_entry is entry:
                self._prune_entry = None
            for identifier in entry[0]:
                count = self._active.get(identifier, 0)
                if count > 1:
                    self._active[identifier] = count - 1
                else:
                    self._active.pop(identifier, None)
        return self._prune()

    def _directory(self):
        if self._fd is None:
            self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                os.close(fd)
                raise OSError('会話の保存先には本人だけがアクセスできる必要があります。')
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                for name in os.listdir(fd):
                    if re.fullmatch(r'\.[a-f0-9]{32}\.tmp', name):
                        os.unlink(name, dir_fd=fd)
            except Exception:
                os.close(fd)
                raise
            self._fd = fd
        return self._fd

    @staticmethod
    def _identifier(identifier):
        if not isinstance(identifier, str) or not ID.fullmatch(identifier):
            raise ValueError('会話の識別子が正しくありません。')
        return identifier + '.json'

    @staticmethod
    def _check_file(info):
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > MAX_BYTES):
            raise OSError('安全に読み込めない会話ファイルがあります。')
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                info.st_mode, info.st_uid, info.st_nlink)

    def _read_one(self, identifier):
        name = self._identifier(identifier)
        if self.path is None:
            if identifier not in self._memory:
                raise FileNotFoundError('会話が見つかりません。')
            return deepcopy(self._memory[identifier])
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self._directory())
        with os.fdopen(fd, 'rb') as source:
            self._check_file(os.fstat(source.fileno()))
            data = source.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError('会話ファイルが大きすぎます。')
            value = validate_record(json.loads(data))
            if value['id'] != identifier:
                raise ValueError('会話の識別子が一致しません。')
            return value

    def _sync_metadata(self):
        if self.path is None:
            self._unreadable_count = 0
            self._metadata = {key: {k: value[k] for k in self.META_FIELDS}
                              for key, value in self._memory.items()}
            return
        directory = self._directory()
        metadata, signatures = {}, {}
        unreadable = 0
        for name in os.listdir(directory):
            if not name.endswith('.json') or not ID.fullmatch(name[:-5]):
                continue
            identifier = name[:-5]
            try:
                signature = self._check_file(os.stat(name, dir_fd=directory, follow_symlinks=False))
                if self._metadata is not None and self._signatures.get(identifier) == signature:
                    value = self._metadata[identifier]
                else:
                    record = self._read_one(identifier)
                    value = {k: record[k] for k in self.META_FIELDS}
            except (OSError, ValueError, RecursionError):
                # Keep all validation intact. Never cache or expose a rejected
                # record, and retry it next time so repairs become visible.
                unreadable += 1
                continue
            metadata[identifier], signatures[identifier] = value, signature
        self._metadata, self._signatures = metadata, signatures
        self._unreadable_count = unreadable

    def _delete(self, identifier):
        name = self._identifier(identifier)
        if self.path is None:
            self._memory.pop(identifier, None)
        else:
            try:
                os.unlink(name, dir_fd=self._directory())
                os.fsync(self._fd)
            except FileNotFoundError:
                pass
        if self._metadata is not None:
            self._metadata.pop(identifier, None)
        self._signatures.pop(identifier, None)

    def _metadata_listing(self):
        return HistoryListing(sorted(self._metadata.values(), key=lambda r: r['updated'], reverse=True),
                              unreadable_count=self._unreadable_count)

    def _prune(self):
        self._sync_metadata()
        values = self._metadata_listing()
        if values.unreadable_count:
            # A partial inventory cannot justify deleting even healthy records.
            return values
        with self._lock:
            active = set(self._active)
        count = 0
        for value in values:
            if value['pinned'] or value['id'] in active:
                continue
            count += 1
            if count > 20 or value['updated'] < time.time() - 30 * 86400:
                self._delete(value['id'])
        return self._metadata_listing()

    def _save(self, record):
        value = validate_record(record)
        data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')
        if len(data) > MAX_BYTES:
            raise ValueError('会話が保存上限（8 MiB）を超えました。全文をコピーして保管してください。')
        if self.path is None:
            self._memory[value['id']] = value
        else:
            directory = self._directory()
            temporary = '.' + uuid4().hex + '.tmp'
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, 'wb') as output:
                    output.write(data)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, value['id'] + '.json', src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
            finally:
                try:
                    os.unlink(temporary, dir_fd=directory)
                except FileNotFoundError:
                    pass
            if self._metadata is not None:
                self._signatures[value['id']] = self._check_file(os.stat(
                    value['id'] + '.json', dir_fd=directory, follow_symlinks=False))
        if self._metadata is not None:
            self._metadata[value['id']] = {k: value[k] for k in self.META_FIELDS}

    def _drain_write(self, identifier, entry):
        with self._lock:
            if self._writes.get(identifier) is entry:
                del self._writes[identifier]
            record, futures = entry
        running = [future for future in futures if future.set_running_or_notify_cancel()]
        try:
            self._save(record)
        except Exception as error:
            for future in running:
                future.set_exception(error)
        else:
            for future in running:
                future.set_result(None)

    def save(self, record):
        identifier = record.get('id')
        self._identifier(identifier)
        snapshot, future = deepcopy(record), Future()
        with self._lock:
            if self._closed:
                raise RuntimeError('会話の保存処理は終了しています。')
            # Saves delimit cleanup batches, preserving executor order.
            self._prune_entry = None
            entry = self._writes.get(identifier)
            if entry is None:
                entry = [snapshot, [future]]
                self._writes[identifier] = entry
                self._pool.submit(self._drain_write, identifier, entry)
            else:
                entry[0] = snapshot
                entry[1].append(future)
        return future

    def _barrier(self, function, *args):
        with self._lock:
            self._writes.clear()
            self._prune_entry = None
            return self._pool.submit(function, *args)

    def delete(self, identifier):
        return self._barrier(self._delete, identifier)

    def _invalidate_metadata(self, identifier):
        if not isinstance(identifier, str):
            return
        if self._metadata is not None:
            self._metadata.pop(identifier, None)
        self._signatures.pop(identifier, None)

    def load(self, identifier):
        """Read just the selected conversation, checking its actual file again."""
        def read():
            try:
                return self._read_one(identifier)
            except (OSError, ValueError, RecursionError):
                # A denial after a cached validation must also suspend retention
                # until a fresh scan can validate this record again.
                self._invalidate_metadata(identifier)
                raise
        return self._barrier(read)

    def recent_metadata(self):
        """List lightweight metadata; never retain all conversation bodies."""
        return self._barrier(lambda: deepcopy(self._prune()))

    def recent(self):
        """Compatibility API for callers explicitly requesting full snapshots."""
        def read():
            self._sync_metadata()
            metadata = self._metadata_listing()
            records = HistoryListing(unreadable_count=metadata.unreadable_count)
            for row in metadata:
                try:
                    records.append(self._read_one(row['id']))
                except (OSError, ValueError, RecursionError):
                    self._invalidate_metadata(row['id'])
                    records.unreadable_count += 1
            if records.unreadable_count:
                return records
            # Full-snapshot callers must finish their reads before retention is
            # allowed: a read may fail even after a cached metadata validation.
            retained = self._prune()
            identifiers = {row['id'] for row in retained}
            return HistoryListing((row for row in records if row['id'] in identifiers),
                                  unreadable_count=retained.unreadable_count)
        return self._barrier(read)

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._pool.shutdown(wait=True)
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
