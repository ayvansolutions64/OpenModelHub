"""
OpenModelHub - OS-Level Single-Instance Protection (Milestone 113 Phase 113S-3)

Prevents two independently launched backend processes from simultaneously opening or
mutating the same persistent OpenModelHub data directory (`OPENMODELHUB_DATA_DIR`).

Platform Locking Semantics:
- Windows: kernel-managed non-blocking exclusive byte-range lock on byte 0 via
  `msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)`.
- Linux / POSIX: kernel-managed non-blocking exclusive advisory lock via
  `fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)`.

Crash Recovery & Security Boundaries:
- Both Windows byte-range locks and POSIX `flock` locks are bound to kernel file
  handles / open file descriptions and are automatically released by the OS when
  the owning process exits or terminates unexpectedly (including `SIGKILL` /
  `TerminateProcess`). Lock ownership never relies on PID liveness heuristics, and
  `.openmodelhub.lock` is never unlinked during normal shutdown or acquisition,
  avoiding inode-replacement lock races.
- Local filesystems (`NTFS`, `ext4`, `xfs`, `apfs`) enforce these locks reliably;
  network filesystems (`NFS`, `SMB`) may exhibit non-atomic or inconsistent lock
  semantics and are unsuitable for shared multi-host data directories.
- Trust boundary: locking protects against accidental or concurrent same-user
  backend launches; an adversary already executing arbitrary code as the same OS
  user (or Administrator/root) is outside the local single-instance boundary.
- Pre-open validation, `O_NOFOLLOW` (POSIX), `O_EXCL` create probes, and
  `(st_dev, st_ino)` identity verification before and after locking mitigate local
  link/replacement hazards, though kernel TOCTOU races cannot be completely
  eliminated if an untrusted party holds write access to parent directories.
"""

from __future__ import annotations

from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time
from typing import Any

import config

if os.name == "nt":
    import msvcrt
else:
    import fcntl


INSTANCE_LOCK_FILENAME = ".openmodelhub.lock"
LOCK_METADATA_SCHEMA_VERSION = 1
_MAX_LOCK_METADATA_READ_BYTES = 4096

# Keep Windows principal enforcement aligned with services.auth_service
_FORBIDDEN_WINDOWS_PRINCIPALS = (
    "\\everyone:",
    "everyone:",
    "builtin\\users:",
    "\\users:",
    "nt authority\\authenticated users:",
    "authenticated users:",
    "nt authority\\interactive:",
    "builtin\\guests:",
    "anonymous logon:",
)

_CONTENTION_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, "EACCES", None),
        getattr(errno, "EAGAIN", None),
        getattr(errno, "EWOULDBLOCK", None),
        getattr(errno, "EDEADLK", None),
        getattr(errno, "EDEADLOCK", None),
    )
    if code is not None
)
_WINDOWS_LOCK_WINERRORS = frozenset((32, 33))  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION


class InstanceLockError(RuntimeError):
    """Raised when single-instance data directory lock cannot be safely acquired or held."""


def _utc_now_iso(now_ts: float | None = None) -> str:
    ts = now_ts if now_ts is not None else time.time()
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _stat_is_link_or_reparse(path: Path, st: os.stat_result) -> bool:
    attrs = getattr(st, "st_file_attributes", 0) or 0
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(st.st_mode) or path.is_symlink() or bool(attrs & reparse_flag)


def _lstat_if_exists(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise InstanceLockError(f"Unable to inspect lock path '{path}': {exc}") from exc


def _assert_safe_existing_target(path: Path, *, expect_dir: bool) -> os.stat_result | None:
    """Inspect existing path via lstat, failing closed on links, reparse points, or wrong type."""
    st = _lstat_if_exists(path)
    if st is None:
        return None

    if _stat_is_link_or_reparse(path, st):
        if config.is_isolation_required() and config.is_path_in_production_data(path):
            raise config.IsolationViolationError(
                f"Refusing symlink or reparse point targeting production data at '{path}'."
            )
        raise config.DataDirConfigError(f"Refusing symlink or reparse point at '{path}'.")

    if expect_dir:
        if not stat.S_ISDIR(st.st_mode):
            raise config.DataDirConfigError(f"Configured data directory '{path}' is not a directory.")
    else:
        if stat.S_ISDIR(st.st_mode):
            raise config.DataDirConfigError(f"Expected file path, found directory at '{path}'.")
        if not stat.S_ISREG(st.st_mode):
            raise InstanceLockError(
                f"Lock target '{path}' exists as non-regular file (mode={oct(stat.S_IMODE(st.st_mode))})."
            )
    return st


def _get_windows_current_user_sid() -> str:
    proc = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise InstanceLockError("Unable to determine current Windows user SID for lockfile ACL setup.")
    last_field = proc.stdout.strip().splitlines()[-1].split(",")[-1].strip().strip('"')
    if not last_field.startswith("S-1-"):
        raise InstanceLockError("Unexpected Windows user SID format returned by OS.")
    return last_field


def _apply_windows_restrictive_acl(path: Path) -> None:
    sid = _get_windows_current_user_sid()
    proc = subprocess.run(
        ["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(F)"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise InstanceLockError(f"Failed to restrict Windows ACL permissions on lockfile '{path}'.")


def _verify_windows_lockfile_acl(path: Path) -> None:
    proc = subprocess.run(
        ["icacls", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise InstanceLockError(f"Cannot verify Windows ACL protections on lockfile '{path}'.")

    path_prefix = str(path).lower()
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lower_line = line.lower()
        if lower_line.startswith(path_prefix):
            line = line[len(str(path)) :].strip()
            lower_line = line.lower()
        for forbidden in _FORBIDDEN_WINDOWS_PRINCIPALS:
            if forbidden in lower_line:
                raise InstanceLockError(
                    f"Lockfile '{path}' exposes overly broad Windows ACL permissions."
                )


def _apply_and_verify_new_lockfile_permissions(fd: int, path: Path) -> None:
    if os.name == "nt":
        _apply_windows_restrictive_acl(path)
        _verify_windows_lockfile_acl(path)
    else:
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            else:
                os.chmod(path, 0o600)
        except OSError as exc:
            raise InstanceLockError(
                f"Failed to set owner-only (0600) permissions on lockfile '{path}': {exc}"
            ) from exc
        fd_stat = os.fstat(fd)
        if (fd_stat.st_mode & 0o077) != 0:
            raise InstanceLockError(
                f"Lockfile '{path}' retains group/other permissions after creation."
            )


def _verify_existing_lockfile_permissions(fd: int, path: Path) -> None:
    if os.name == "nt":
        _verify_windows_lockfile_acl(path)
    else:
        fd_stat = os.fstat(fd)
        path_stat = _assert_safe_existing_target(path, expect_dir=False)
        if path_stat is None:
            raise InstanceLockError(f"Lockfile '{path}' disappeared during permission verification.")
        if (fd_stat.st_mode & 0o077) != 0 or (path_stat.st_mode & 0o077) != 0:
            raise InstanceLockError(
                f"Lockfile '{path}' permissions are too broad "
                f"(mode={oct(stat.S_IMODE(fd_stat.st_mode))}); expected owner-only (0600)."
            )


def _is_contention_oserror(exc: OSError) -> bool:
    if isinstance(exc, BlockingIOError):
        return True
    if exc.errno in _CONTENTION_ERRNOS:
        return True
    if os.name == "nt" and getattr(exc, "winerror", None) in _WINDOWS_LOCK_WINERRORS:
        return True
    return False


def _read_holder_metadata_from_fd(fd: int) -> dict[str, Any] | None:
    """
    Best-effort read of non-secret lock holder metadata without mutating or unlocking.

    On Windows, byte 0 holds the mandatory exclusive lock `[0, 1)`. We write a leading
    ASCII space at byte 0 (`b" " + json`), so reading from offset 1 reads the complete
    JSON object even while another process holds the byte-range lock on offset 0.
    """
    raw_bytes = b""
    offsets = (1, 0) if os.name == "nt" else (0, 1)
    for offset in offsets:
        try:
            os.lseek(fd, offset, os.SEEK_SET)
            chunk = os.read(fd, _MAX_LOCK_METADATA_READ_BYTES)
            if chunk.strip():
                raw_bytes = chunk
                break
        except OSError:
            continue

    if not raw_bytes:
        return None

    try:
        parsed = json.loads(raw_bytes.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

    if not isinstance(parsed, dict):
        return None

    sanitized: dict[str, Any] = {}
    pid = parsed.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        sanitized["pid"] = pid

    acquired_at = parsed.get("acquired_at")
    if (
        isinstance(acquired_at, str)
        and acquired_at.isascii()
        and len(acquired_at) <= 64
        and not any(ord(ch) < 32 for ch in acquired_at)
    ):
        sanitized["acquired_at"] = acquired_at

    return sanitized or None


def _open_lockfile_safely(lock_path: Path) -> tuple[int, bool]:
    """
    Open or create the lockfile without truncating pre-existing contents and without
    following final-component symlinks.
    """
    common_nofollow = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    create_flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | common_nofollow
    existing_flags = os.O_RDWR | common_nofollow

    for attempt in range(2):
        _assert_safe_existing_target(lock_path, expect_dir=False)
        try:
            fd = os.open(str(lock_path), create_flags, 0o600)
            created_new = True
        except FileExistsError:
            _assert_safe_existing_target(lock_path, expect_dir=False)
            try:
                fd = os.open(str(lock_path), existing_flags, 0o600)
                created_new = False
            except FileNotFoundError:
                if attempt == 0:
                    continue
                raise
        except OSError as exc:
            raise InstanceLockError(f"Unable to open instance lockfile '{lock_path}': {exc}") from exc

        try:
            os.set_inheritable(fd, False)
        except OSError as exc:
            try:
                os.close(fd)
            except OSError:
                pass
            raise InstanceLockError(
                f"Failed to mark lockfile descriptor non-inheritable for '{lock_path}': {exc}"
            ) from exc

        return fd, created_new

    raise InstanceLockError(f"Unable to open or create stable lockfile at '{lock_path}'.")


def _try_acquire_os_lock(fd: int) -> None:
    if os.name == "nt":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _release_os_lock_best_effort(fd: int) -> None:
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


class DataDirInstanceLock:
    """
    Exclusive kernel-backed single-instance lock bound to `<OPENMODELHUB_DATA_DIR>/.openmodelhub.lock`.
    """

    def __init__(
        self,
        data_dir: Path | str | None = None,
        *,
        lock_path: Path | str | None = None,
    ) -> None:
        self._explicit_data_dir = data_dir
        self._explicit_lock_path = lock_path
        resolved_dir, resolved_lock = self._resolve_and_validate_paths()
        self._data_dir = resolved_dir
        self._lock_path = resolved_lock
        self._fd: int | None = None
        self._owner_pid: int | None = None
        self._file_id: tuple[int, int] | None = None
        self._metadata: dict[str, Any] | None = None

    def _resolve_and_validate_paths(self) -> tuple[Path, Path]:
        if self._explicit_lock_path is not None and self._explicit_data_dir is not None:
            resolved_dir = config.validate_storage_path(self._explicit_data_dir, expect_dir=True)
            resolved_lock = config.validate_storage_path(self._explicit_lock_path, expect_dir=False)
            if os.path.normcase(str(resolved_lock.parent)) != os.path.normcase(str(resolved_dir)):
                raise config.DataDirConfigError(
                    f"Lockfile '{resolved_lock}' must reside directly inside data directory '{resolved_dir}'."
                )
            return resolved_dir, resolved_lock

        if self._explicit_data_dir is not None:
            resolved_dir = config.validate_storage_path(self._explicit_data_dir, expect_dir=True)
            resolved_lock = config.validate_storage_path(
                resolved_dir / INSTANCE_LOCK_FILENAME,
                expect_dir=False,
            )
            return resolved_dir, resolved_lock

        if self._explicit_lock_path is not None:
            resolved_lock = config.validate_storage_path(self._explicit_lock_path, expect_dir=False)
            resolved_dir = config.validate_storage_path(resolved_lock.parent, expect_dir=True)
            return resolved_dir, resolved_lock

        active = config.get_active_storage_paths()
        storage_paths = active if active is not None else config.resolve_storage_paths()
        resolved_dir = config.validate_storage_path(storage_paths.data_dir, expect_dir=True)
        resolved_lock = config.validate_storage_path(storage_paths.instance_lock_path, expect_dir=False)
        return resolved_dir, resolved_lock

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    @property
    def is_locked(self) -> bool:
        return self._fd is not None and self._owner_pid == os.getpid()

    @property
    def metadata(self) -> dict[str, Any] | None:
        return dict(self._metadata) if self._metadata is not None else None

    def acquire(self) -> DataDirInstanceLock:
        if self._fd is not None:
            raise InstanceLockError(
                f"Instance lock handle is already held for '{self._data_dir}' ('{self._lock_path}')."
            )

        # Re-validate isolation policy and symlink safety immediately prior to filesystem ops
        resolved_dir, resolved_lock = self._resolve_and_validate_paths()
        self._data_dir = resolved_dir
        self._lock_path = resolved_lock

        # Create data_dir only after isolation and link-safety validation succeed
        try:
            resolved_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise InstanceLockError(
                f"Failed to prepare data directory '{resolved_dir}' for single-instance lock: {exc}"
            ) from exc

        _assert_safe_existing_target(resolved_dir, expect_dir=True)
        _assert_safe_existing_target(resolved_lock, expect_dir=False)

        fd, created_new = _open_lockfile_safely(resolved_lock)
        lock_acquired = False

        try:
            fd_stat = os.fstat(fd)
            if not stat.S_ISREG(fd_stat.st_mode):
                raise InstanceLockError(f"Lock target '{resolved_lock}' is not a regular file.")

            path_stat = _assert_safe_existing_target(resolved_lock, expect_dir=False)
            if path_stat is None:
                raise InstanceLockError(f"Lockfile '{resolved_lock}' disappeared immediately after open.")

            pre_id = (fd_stat.st_dev, fd_stat.st_ino)
            if pre_id != (path_stat.st_dev, path_stat.st_ino):
                raise InstanceLockError(
                    f"Lockfile '{resolved_lock}' changed identity during open; aborting."
                )

            try:
                _try_acquire_os_lock(fd)
                lock_acquired = True
            except OSError as exc:
                holder_info = _read_holder_metadata_from_fd(fd)
                holder_parts: list[str] = []
                if holder_info:
                    if "pid" in holder_info:
                        holder_parts.append(f"holding_pid={holder_info['pid']}")
                    if "acquired_at" in holder_info:
                        holder_parts.append(f"acquired_at={holder_info['acquired_at']}")
                holder_suffix = f" ({', '.join(holder_parts)})" if holder_parts else ""
                if _is_contention_oserror(exc):
                    raise InstanceLockError(
                        f"Another OpenModelHub instance already holds the data directory lock for "
                        f"'{resolved_dir}' at '{resolved_lock}'{holder_suffix}. "
                        "Stop the running instance before starting another process against this directory."
                    ) from exc
                raise InstanceLockError(
                    f"Failed to acquire OS lock on '{resolved_lock}'{holder_suffix}: {exc}"
                ) from exc

            # Verify lockfile at path still resolves to our exact locked inode before ACL/metadata writes
            post_lock_stat = _assert_safe_existing_target(resolved_lock, expect_dir=False)
            if post_lock_stat is None or pre_id != (post_lock_stat.st_dev, post_lock_stat.st_ino):
                raise InstanceLockError(
                    f"Lockfile '{resolved_lock}' was replaced concurrently during lock acquisition."
                )

            if created_new:
                _apply_and_verify_new_lockfile_permissions(fd, resolved_lock)
            else:
                _verify_existing_lockfile_permissions(fd, resolved_lock)

            metadata: dict[str, Any] = {
                "schema_version": LOCK_METADATA_SCHEMA_VERSION,
                "pid": os.getpid(),
                "acquired_at": _utc_now_iso(),
                "platform": sys.platform,
            }
            payload = b" " + json.dumps(metadata, separators=(",", ":")).encode("utf-8") + b"\n"

            try:
                os.lseek(fd, 0, os.SEEK_SET)
                os.ftruncate(fd, 0)
                view = memoryview(payload)
                offset = 0
                while offset < len(payload):
                    written = os.write(fd, view[offset:])
                    if written <= 0:
                        raise OSError("Zero-byte write while updating lockfile metadata.")
                    offset += written
                os.fsync(fd)
                os.lseek(fd, 0, os.SEEK_SET)
            except OSError as exc:
                raise InstanceLockError(
                    f"Failed to write lockfile metadata to '{resolved_lock}': {exc}"
                ) from exc

            self._fd = fd
            self._owner_pid = os.getpid()
            self._file_id = pre_id
            self._metadata = metadata
            return self
        except BaseException:
            if lock_acquired:
                _release_os_lock_best_effort(fd)
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def release(self) -> None:
        fd = self._fd
        if fd is None:
            return

        owner_pid = self._owner_pid
        self._fd = None
        self._owner_pid = None
        self._file_id = None
        self._metadata = None

        if owner_pid != os.getpid():
            # Inherited file descriptor in a forked child process: close only the child's
            # handle reference without calling flock(LOCK_UN), preserving parent's lock.
            try:
                os.close(fd)
            except OSError:
                pass
            return

        unlock_error: OSError | None = None
        try:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError as exc:
            unlock_error = exc
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

        if unlock_error is not None:
            raise InstanceLockError(
                f"Failed to cleanly release instance lock '{self._lock_path}': {unlock_error}"
            ) from unlock_error

    def __enter__(self) -> DataDirInstanceLock:
        return self.acquire()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()
