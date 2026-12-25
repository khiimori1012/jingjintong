"""通用 JSON 持久化抽象。

之前 routes_store / calendar_overrides / preferences / notify_config / grab_history /
sale_time 各自实现一份 read JSON → migrate → tmp write + replace + lock 的样板。
这里抽出最小公约数：原子读写 + 进程内/跨进程串行化 + 落盘 fsync。

各调用方仍负责 schema / migration / validation：
- read() 返回原始数据（仅在文件不存在时返回 default 拷贝）
- write(data) 原子落盘（tmp + fsync + os.replace + 目录 fsync）
- update(fn) 在跨进程锁内执行 read-modify-write
"""
from __future__ import annotations

import errno
import fcntl
import json
import logging
import os
import secrets
import threading
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Optional, TextIO


log = logging.getLogger("train.store")


def _fsync_dir(directory: Path) -> None:
    """尽力 fsync 父目录元数据，保证 rename 在突然断电后持久化。"""
    dir_fd: Optional[int] = None
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
        os.fsync(dir_fd)
    except OSError:
        # 少数文件系统不支持目录 fsync，忽略即可，不阻断正常写入
        pass
    finally:
        if dir_fd is not None:
            try:
                os.close(dir_fd)
            except OSError:
                pass


class _CrossProcessRLock:
    """结合 threading.RLock（进程内可重入）与 sidecar 文件 fcntl.flock（跨进程互斥）。

    使用独立 sidecar `.{filename}.lock` 而不是目标文件本身，避免原子替换
    (`tmp.replace(target)`) 更换目标 inode 导致跨进程锁失效。
    """

    def __init__(self, lock_path_fn: Callable[[], Path]) -> None:
        self._lock_path_fn = lock_path_fn
        self._rlock = threading.RLock()
        self._depth = 0
        self._fh: Optional[TextIO] = None

    def acquire(self, blocking: bool = True) -> bool:
        if not self._rlock.acquire(blocking=blocking):
            return False
        if self._depth == 0:
            lock_path = self._lock_path_fn()
            fh: Optional[TextIO] = None
            try:
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                fh = lock_path.open("a", encoding="utf-8")
                flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh.fileno(), flags)
                self._fh = fh
            except BlockingIOError:
                if fh is not None:
                    fh.close()
                self._rlock.release()
                return False
            except Exception:
                if fh is not None:
                    fh.close()
                self._rlock.release()
                raise
        self._depth += 1
        return True

    def release(self) -> None:
        if self._depth <= 0:
            self._rlock.release()
            return
        self._depth -= 1
        fh_to_close: Optional[TextIO] = None
        if self._depth == 0:
            fh_to_close = self._fh
            self._fh = None
        try:
            if fh_to_close is not None:
                try:
                    fcntl.flock(fh_to_close.fileno(), fcntl.LOCK_UN)
                finally:
                    fh_to_close.close()
        finally:
            self._rlock.release()

    def __enter__(self) -> "_CrossProcessRLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()


class JSONStore:
    """文件级 JSON 存储。

    - 进程内可重入 RLock + 跨进程 sidecar `.lock` 文件 `fcntl.flock`
    - 使用同目录独立临时文件 + `flush`/`fsync` + 原子替换 + 父目录 `fsync`，
      断电或写入失败时保留原值、不留 0 字节损坏文件
    - 文件存在但读不出时抛出异常，阻止调用方按空数据写回
    """

    def __init__(
        self,
        path: Path,
        default: Any,
        *,
        indent: int = 2,
        sort_keys: bool = False,
    ) -> None:
        self._path = path
        self._default = default
        self._indent = indent
        self._sort_keys = sort_keys
        self._lock = _CrossProcessRLock(self._lock_file_path)

    def _lock_file_path(self) -> Path:
        return self._path.with_name(f".{self._path.name}.lock")

    @property
    def path(self) -> Path:
        return self._path

    @property
    def lock_path(self) -> Path:
        return self._lock_file_path()

    @property
    def lock(self) -> _CrossProcessRLock:
        """暴露跨进程可重入锁给需要做 read-modify-write 复合操作的调用方。"""
        return self._lock

    def exists(self) -> bool:
        return self._path.exists()

    def read(self) -> Any:
        # 父目录尚不存在且当前未持锁时，直接返回默认拷贝，避免纯读取创建空目录
        with self._lock._rlock:
            if self._lock._depth == 0 and not self._path.parent.exists():
                return deepcopy(self._default)
        acquired = False
        try:
            self._lock.acquire()
            acquired = True
        except OSError as exc:
            # 只读文件系统（如容器 :ro 挂载的测试目录）无法创建 sidecar .lock，
            # 退回进程内 RLock 读取（只读 FS 上不存在并发写入者）
            if exc.errno not in (errno.EROFS, errno.EACCES, errno.EPERM):
                raise
        if acquired:
            try:
                return self._read_unlocked()
            finally:
                self._lock.release()
        with self._lock._rlock:
            return self._read_unlocked()

    def _read_unlocked(self) -> Any:
        try:
            return json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return deepcopy(self._default)
        except (json.JSONDecodeError, UnicodeError, OSError) as exc:
            log.error("数据文件 %s 读取失败（%s），保留原文件", self._path, type(exc).__name__)
            raise

    def write(self, data: Any) -> None:
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(f".{self._path.name}.{secrets.token_hex(8)}.tmp")
            handle = tmp.open("x", encoding="utf-8")
            try:
                with handle:
                    json.dump(data, handle, ensure_ascii=False, indent=self._indent,
                              sort_keys=self._sort_keys)
                    handle.flush()
                    os.fsync(handle.fileno())
                tmp.replace(self._path)
                _fsync_dir(self._path.parent)
            finally:
                tmp.unlink(missing_ok=True)

    def update(self, fn: Callable[[Any], Any]) -> Any:
        """在进程内 + 跨进程互斥锁内原子执行 read -> fn(data) -> write。"""
        with self._lock:
            current = self.read()
            updated = fn(current)
            self.write(updated)
            return updated
