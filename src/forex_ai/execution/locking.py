"""Cross-OS fail-closed file locking primitive.

Wing: execution | Topic: locking | Updated: 2026-11-10 11:55
"""
from __future__ import annotations

import errno
import math
import os
import stat
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

fcntl: Any
try:
    import fcntl as _fcntl
    fcntl = _fcntl
except ImportError:  # pragma: no cover - platform dependent
    fcntl = None

msvcrt: Any
try:
    import msvcrt as _msvcrt
    msvcrt = _msvcrt
except ImportError:  # pragma: no cover - platform dependent
    msvcrt = None


class UnsupportedLockError(RuntimeError):
    """Raised when locking configuration, target path, or OS backend cannot guarantee mutual exclusion."""


class LockAcquisitionError(RuntimeError):
    """Raised when a valid lock cannot be acquired."""


class LockTimeoutError(LockAcquisitionError, TimeoutError):
    """Raised when lock acquisition times out or fails a non-blocking attempt."""


_CONTENTION_ERRNOS = frozenset(
    code
    for code in (
        errno.EACCES,
        errno.EAGAIN,
        getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
        getattr(errno, "EDEADLOCK", 36),
        getattr(errno, "EDEADLK", 36),
    )
    if isinstance(code, int)
)


# Controller-lock acquisition floor (p7 flake fix, 2026-11-19).
# The controller lock (``<db>.controller.lock``, see dispatch_lock_path)
# serializes a WHOLE dispatch: claim -> fence -> broker send -> readback
# (lifecycle.dispatch_entry holds it for the entire call). On a loaded
# Windows CI runner one dispatch can take longer than the 5.0s timeout
# every call site passes, so a racing second worker raised LockTimeoutError
# even though the holder was making progress -- p7 failed 2 of 3 Windows
# runs on 75474e0. The controller lock therefore waits at least
# CONTROLLER_LOCK_TIMEOUT_SECONDS. This changes nothing for other lock
# paths (their short timeouts still fail fast, see the Slice 1 tests) and
# nothing for non-blocking probes (timeout 0.0 stays 0.0). At-most-once is
# untouched: the lock still serializes dispatchers, it just waits longer.
CONTROLLER_LOCK_TIMEOUT_SECONDS = 30.0
_CONTROLLER_LOCK_SUFFIX = ".controller.lock"


def _controller_lock_timeout(path: Path, timeout_seconds: float | None) -> float | None:
    """Apply the controller-lock acquisition floor, if this is one."""
    if (
        timeout_seconds is not None
        and timeout_seconds > 0
        and str(path).endswith(_CONTROLLER_LOCK_SUFFIX)
        and timeout_seconds < CONTROLLER_LOCK_TIMEOUT_SECONDS
    ):
        return CONTROLLER_LOCK_TIMEOUT_SECONDS
    return timeout_seconds


def _validate_timeout(timeout_seconds: float | None, poll_interval_seconds: float) -> None:
    if timeout_seconds is not None:
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
            raise UnsupportedLockError("INVALID_LOCK_TIMEOUT")
        if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
            raise UnsupportedLockError("INVALID_LOCK_TIMEOUT")
    if isinstance(poll_interval_seconds, bool) or not isinstance(poll_interval_seconds, (int, float)):
        raise UnsupportedLockError("INVALID_LOCK_POLL_INTERVAL")
    if not math.isfinite(poll_interval_seconds) or poll_interval_seconds <= 0:
        raise UnsupportedLockError("INVALID_LOCK_POLL_INTERVAL")


def _validate_path_before_open(path: Path) -> None:
    raw = str(path)
    if not raw or not raw.strip():
        raise UnsupportedLockError("EMPTY_LOCK_PATH")
    if path.is_symlink():
        raise UnsupportedLockError(f"SYMLINK_LOCK_UNSUPPORTED:{path}")
    parent = path.parent
    if parent.is_symlink():
        raise UnsupportedLockError(f"SYMLINK_LOCK_PARENT_UNSUPPORTED:{parent}")
    if path.exists() and path.is_dir():
        raise UnsupportedLockError(f"DIRECTORY_LOCK_UNSUPPORTED:{path}")
    if os.path.lexists(path):
        try:
            st = os.lstat(path)
        except OSError as exc:
            raise UnsupportedLockError(f"LOCK_LSTAT_FAILED:{path}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise UnsupportedLockError(f"SYMLINK_LOCK_UNSUPPORTED:{path}")
        if not stat.S_ISREG(st.st_mode):
            raise UnsupportedLockError(f"NON_REGULAR_LOCK_FILE:{path}")


def _platform_name() -> str:
    return os.name


def _resolve_backend(*, exclusive: bool, allow_exclusive_fallback: bool) -> str:
    platform_name = _platform_name()
    if platform_name == "posix":
        if fcntl is None:
            raise UnsupportedLockError("POSIX_FCNTL_UNAVAILABLE")
        return "posix"
    if platform_name == "nt":
        if msvcrt is None:
            raise UnsupportedLockError("WINDOWS_MSVCRT_UNAVAILABLE")
        if not exclusive and not allow_exclusive_fallback:
            raise UnsupportedLockError("SHARED_LOCK_UNSUPPORTED_ON_WINDOWS")
        return "nt"
    raise UnsupportedLockError(f"UNSUPPORTED_LOCK_PLATFORM:{platform_name}")


class CrossOSFileLock:
    """Fail-closed cross-OS advisory/byte-range file lock (`fcntl.flock` / `msvcrt.locking`).

    Controller locks (``*.controller.lock``) wait at least
    CONTROLLER_LOCK_TIMEOUT_SECONDS -- see _controller_lock_timeout.

    Updated: 2026-11-10 11:55
    """

    def __init__(
        self,
        path: Path | str,
        *,
        exclusive: bool = True,
        timeout_seconds: float | None = 5.0,
        poll_interval_seconds: float = 0.01,
        allow_exclusive_fallback: bool = True,
    ) -> None:
        self.path = Path(path)
        self.exclusive = bool(exclusive)
        self.timeout_seconds = _controller_lock_timeout(self.path, timeout_seconds)
        self.poll_interval_seconds = poll_interval_seconds
        self.allow_exclusive_fallback = bool(allow_exclusive_fallback)
        self._fd: int | None = None
        self._backend: str | None = None

        _validate_timeout(timeout_seconds, poll_interval_seconds)
        _validate_path_before_open(self.path)
        _resolve_backend(exclusive=self.exclusive, allow_exclusive_fallback=self.allow_exclusive_fallback)

    @property
    def locked(self) -> bool:
        """Return True while this instance currently holds the OS file lock."""
        return self._fd is not None

    def _open_fd(self) -> int:
        _validate_path_before_open(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.parent.is_symlink():
            raise UnsupportedLockError(f"SYMLINK_LOCK_PARENT_UNSUPPORTED:{self.path.parent}")
        flags = os.O_RDWR | os.O_CREAT
        flags |= getattr(os, "O_NOFOLLOW", 0)
        flags |= getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(os.fspath(self.path), flags, 0o600)
        except OSError as exc:
            if exc.errno == getattr(errno, "ELOOP", -1):
                raise UnsupportedLockError(f"SYMLINK_LOCK_UNSUPPORTED:{self.path}") from exc
            if exc.errno == errno.EISDIR:
                raise UnsupportedLockError(f"DIRECTORY_LOCK_UNSUPPORTED:{self.path}") from exc
            raise LockAcquisitionError(f"LOCK_OPEN_FAILED:{self.path}:{exc}") from exc

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise UnsupportedLockError(f"NON_REGULAR_LOCK_FILE:{self.path}")
            # Re-check lstat to reject any symlink race if O_NOFOLLOW is absent on Windows.
            lst = os.lstat(self.path)
            if stat.S_ISLNK(lst.st_mode):
                raise UnsupportedLockError(f"SYMLINK_LOCK_UNSUPPORTED:{self.path}")
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _try_lock_once(self, fd: int, backend: str) -> None:
        if backend == "posix":
            assert fcntl is not None
            op = fcntl.LOCK_EX if self.exclusive else fcntl.LOCK_SH
            fcntl.flock(fd, op | fcntl.LOCK_NB)
            return
        assert msvcrt is not None
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def acquire(self) -> None:
        """Acquire the cross-OS lock or fail closed with LockTimeoutError / UnsupportedLockError."""
        if self._fd is not None:
            raise LockAcquisitionError(f"LOCK_ALREADY_HELD:{self.path}")
        _validate_timeout(self.timeout_seconds, self.poll_interval_seconds)
        backend = _resolve_backend(
            exclusive=self.exclusive,
            allow_exclusive_fallback=self.allow_exclusive_fallback,
        )
        fd = self._open_fd()
        deadline = None if self.timeout_seconds is None else (time.monotonic() + self.timeout_seconds)
        try:
            if backend == "posix" and self.timeout_seconds is None:
                assert fcntl is not None
                op = fcntl.LOCK_EX if self.exclusive else fcntl.LOCK_SH
                fcntl.flock(fd, op)
            else:
                while True:
                    try:
                        self._try_lock_once(fd, backend)
                        break
                    except BlockingIOError as exc:
                        if deadline is not None and time.monotonic() >= deadline:
                            raise LockTimeoutError(f"LOCK_TIMEOUT:{self.path}") from exc
                    except OSError as exc:
                        if exc.errno not in _CONTENTION_ERRNOS:
                            raise LockAcquisitionError(f"LOCK_FAILED:{self.path}:{exc}") from exc
                        if deadline is not None and time.monotonic() >= deadline:
                            raise LockTimeoutError(f"LOCK_TIMEOUT:{self.path}") from exc
                    sleep_for = self.poll_interval_seconds
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise LockTimeoutError(f"LOCK_TIMEOUT:{self.path}")
                        sleep_for = min(sleep_for, remaining)
                    time.sleep(sleep_for)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        self._fd = fd
        self._backend = backend

    def release(self) -> None:
        """Release the OS lock and close the underlying file descriptor."""
        fd = self._fd
        backend = self._backend
        self._fd = None
        self._backend = None
        if fd is None:
            return
        try:
            if backend == "posix":
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            elif backend == "nt":
                if msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)

    def __enter__(self) -> CrossOSFileLock:
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()


@contextmanager
def file_lock(
    path: Path | str,
    *,
    exclusive: bool = True,
    timeout_seconds: float | None = 5.0,
    blocking: bool = True,
    poll_interval_seconds: float = 0.01,
    allow_exclusive_fallback: bool = True,
) -> Iterator[CrossOSFileLock]:
    """Context manager acquiring a CrossOSFileLock and releasing it deterministically.

    Updated: 2026-11-10 11:55
    """
    effective_timeout = 0.0 if not blocking else timeout_seconds
    lock = CrossOSFileLock(
        path,
        exclusive=exclusive,
        timeout_seconds=effective_timeout,
        poll_interval_seconds=poll_interval_seconds,
        allow_exclusive_fallback=allow_exclusive_fallback,
    )
    with lock:
        yield lock


def dispatch_lock_path(db_path: Path, scope: str = "dispatch") -> Path:
    """Return canonical lockfile path next to the execution SQLite database.

    Updated: 2026-11-10 11:55
    """
    clean_scope = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in scope).strip("_") or "dispatch"
    return Path(db_path).with_name(f"{Path(db_path).name}.{clean_scope}.lock")
