"""Private, atomic local conversation snapshots; no product or GUI dependencies."""
from concurrent.futures import ThreadPoolExecutor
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


class HistoryStore:
    """One ordered worker: UI never waits on disk, writes/deletes cannot overtake each other.

    A None path is a completely isolated in-memory store for tests. Active records
    are protected from retention; pinned records never expire automatically.
    """
    def __init__(self, path=None):
        self.path = Path(path) if path is not None else None
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='conversation-history')
        self._memory = {}
        self._active = set()
        self._lock = threading.Lock()
        self._fd = None

    def activate(self, identifier):
        with self._lock:
            self._active.add(identifier)

    def deactivate(self, identifier):
        with self._lock:
            self._active.discard(identifier)
        return self._pool.submit(self._prune)

    def _directory(self):
        if self._fd is None:
            self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                os.close(fd)
                raise OSError('会話の保存先には本人だけがアクセスできる必要があります。')
            try:
                # Also guards orphan cleanup from another live writer.
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                for name in os.listdir(fd):
                    if re.fullmatch(r'\.[a-f0-9]{32}\.tmp', name):
                        os.unlink(name, dir_fd=fd)
            except Exception:
                os.close(fd)
                raise
            self._fd = fd
        return self._fd

    def _read_all(self):
        if self.path is None:
            return deepcopy(list(self._memory.values()))
        fd = self._directory()
        values = []
        for name in os.listdir(fd):
            if not name.endswith('.json') or not ID.fullmatch(name[:-5]):
                continue
            file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(file_fd, 'rb') as source:
                info = os.fstat(source.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_mode & 0o077 or info.st_size > MAX_BYTES):
                    raise OSError('安全に読み込めない会話ファイルがあります。')
                data = source.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise ValueError('会話ファイルが大きすぎます。')
                value = validate_record(json.loads(data))
                if value['id'] != name[:-5]:
                    raise ValueError('会話の識別子が一致しません。')
                values.append(value)
        return values

    def _delete(self, identifier):
        if not ID.fullmatch(identifier):
            raise ValueError('会話の識別子が正しくありません。')
        if self.path is None:
            self._memory.pop(identifier, None)
        else:
            try:
                os.unlink(identifier + '.json', dir_fd=self._directory())
                os.fsync(self._fd)
            except FileNotFoundError:
                pass

    def _prune(self):
        values = sorted(self._read_all(), key=lambda r: r['updated'], reverse=True)
        with self._lock:
            active = set(self._active)
        count = 0
        for value in values:
            if value['pinned'] or value['id'] in active:
                continue
            count += 1
            if count > 20 or value['updated'] < time.time() - 30 * 86400:
                self._delete(value['id'])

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
            file_fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                              0o600, dir_fd=directory)
            try:
                with os.fdopen(file_fd, 'wb') as output:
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

    def save(self, record):
        return self._pool.submit(self._save, deepcopy(record))

    def delete(self, identifier):
        return self._pool.submit(self._delete, identifier)

    def recent(self):
        def read():
            self._prune()
            return sorted(self._read_all(), key=lambda r: r['updated'], reverse=True)
        return self._pool.submit(read)

    def close(self):
        self._pool.shutdown(wait=True)
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
