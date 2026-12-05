"""
OpenModelHub - Durable Rollback Maintenance Marker & Startup Safety Enforcement
(Milestone 113 Phase 113S-4C2D)

Provides fail-closed startup and database-connection enforcement whenever a database
rollback is in progress, interrupted, corrupt, or unverified.

Security & Durability Guarantees:
- Bound strictly to a validated `OPENMODELHUB_DATA_DIR` (`config.validate_storage_path`);
  rejects symlinks, junctions, and NTFS reparse points at `data_dir` or marker path.
- Written atomically via write-to-temp (`O_EXCL`) -> owner-only ACL enforcement ->
  UTF-8 write -> `flush()` + `os.fsync()` -> single-file `os.replace()`.
- Zero environment-variable bypass and zero silent deletion on malformed/corrupt state.
- Platform Durability Limitation (Windows NTFS): On POSIX, `_fsync_dir_best_effort`
  calls `os.fsync()` on the parent directory fd after `os.replace()`/`unlink()` so
  directory-entry metadata changes reach disk; Windows NTFS does not allow opening a
  directory handle for `os.fsync()` in Python stdlib (raises `PermissionError`), so
  directory entry renames depend on NTFS metadata journaling alongside file-data
  `FlushFileBuffers()` (`os.fsync()` on the temp file handle before `os.replace()`).
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from typing import Any
import uuid

import config
from services.instance_lock import (
    _FORBIDDEN_WINDOWS_PRINCIPALS,
    InstanceLockError,
    _get_windows_current_user_sid,
    _stat_is_link_or_reparse,
)

MAINTENANCE_MARKER_FILENAME = config.MAINTENANCE_MARKER_FILENAME
MAINTENANCE_MARKER_SCHEMA_VERSION = 1
ROLLBACK_OPERATION_TYPE = "registry_rollback"
OPTION_B_OPERATION_TYPE = "registry_option_b"
ALLOWED_OPERATION_TYPES: frozenset[str] = frozenset((ROLLBACK_OPERATION_TYPE, OPTION_B_OPERATION_TYPE))
SIDECAR_ABSENT = "ABSENT"
_MAX_MARKER_BYTES = 1024 * 1024  # 1 MiB safety ceiling

ROLLBACK_STATES: tuple[str, ...] = (
    "PRECHECK_AND_LOCK",
    "MARKER_INIT",
    "STAGED_VERIFIED",
    "LIVE_QUARANTINED",
    "DB_REPLACED",
    "WAL_SHM_RECONCILED",
    "VERIFIED",
    "CLEANUP_AND_RELEASE",
)
OPTION_B_PENDING = "OPTION_B_PENDING"
OPTION_B_AWAITING_OWNER_REVIEW = "OPTION_B_AWAITING_OWNER_REVIEW"
OPTION_B_STATES: tuple[str, ...] = (
    OPTION_B_PENDING,
    OPTION_B_AWAITING_OWNER_REVIEW,
)
OPTION_B_PERSISTED_STATES: frozenset[str] = frozenset(OPTION_B_STATES)
OPTION_B_CLEARABLE_STATES: frozenset[str] = frozenset((OPTION_B_AWAITING_OWNER_REVIEW,))
PERSISTED_MARKER_STATES: frozenset[str] = frozenset(ROLLBACK_STATES[1:])
TERMINAL_CLEARABLE_STATES: frozenset[str] = frozenset(("VERIFIED", "CLEANUP_AND_RELEASE"))
CONVERSATIONS_ACTIONS: frozenset[str] = frozenset(("preserve_unchanged", "replace"))
SUPPORTED_CONVERSATIONS_ACTIONS: frozenset[str] = frozenset(("preserve_unchanged",))
WAL_MODES_EXPECTED: frozenset[str] = frozenset(("zero_byte_wal", "populated_wal", "absent_wal"))

_OPERATION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_SHA256_RE = re.compile(r"^[0-9A-F]{64}$")


class MaintenanceStateError(RuntimeError):
    """Raised when maintenance state persistence, ACLs, or validation fail."""


class MaintenanceIncompleteError(MaintenanceStateError):
    """
    Raised when startup or database opening is blocked due to an active,
    interrupted, corrupt, symlinked, or unverified rollback maintenance marker.
    """


@dataclass(frozen=True)
class MaintenanceMarker:
    schema_version: int
    operation_id: str
    operation_type: str
    state: str
    data_dir: str
    archive_dir: str
    archive_manifest_sha256: str
    stage_dir_name: str
    quarantine_dir_name: str
    expected_target_hashes: dict[str, str]
    expected_pre_incident_hashes: dict[str, str]
    conversations_action: str
    wal_mode_expected: str
    verification_started: bool
    expected_logical_digest_sha256: str | None
    expected_table_counts: dict[str, int] | None
    created_at_utc: str
    updated_at_utc: str
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "operation_id": self.operation_id,
            "operation_type": self.operation_type,
            "state": self.state,
            "data_dir": self.data_dir,
            "archive_dir": self.archive_dir,
            "archive_manifest_sha256": self.archive_manifest_sha256,
            "stage_dir_name": self.stage_dir_name,
            "quarantine_dir_name": self.quarantine_dir_name,
            "expected_target_hashes": dict(self.expected_target_hashes),
            "expected_pre_incident_hashes": dict(self.expected_pre_incident_hashes),
            "conversations_action": self.conversations_action,
            "wal_mode_expected": self.wal_mode_expected,
            "verification_started": self.verification_started,
            "expected_logical_digest_sha256": self.expected_logical_digest_sha256,
            "expected_table_counts": (
                dict(self.expected_table_counts)
                if self.expected_table_counts is not None
                else None
            ),
            "created_at_utc": self.created_at_utc,
            "updated_at_utc": self.updated_at_utc,
            "notes": list(self.notes),
        }


def _normalize_sha256(value: Any, *, allow_absent: bool, field_name: str) -> str:
    if not isinstance(value, str):
        raise MaintenanceIncompleteError(f"Marker field '{field_name}' must be a string.")
    cleaned = value.strip().upper()
    if allow_absent and cleaned == SIDECAR_ABSENT:
        return SIDECAR_ABSENT
    if not _SHA256_RE.fullmatch(cleaned):
        raise MaintenanceIncompleteError(f"Marker field '{field_name}' contains invalid SHA-256 digest.")
    return cleaned


def _validate_hash_map(raw: Any, *, label: str) -> dict[str, str]:
    required_keys = ("model_registry.db", "model_registry.db-wal", "model_registry.db-shm", "conversations.db")
    if not isinstance(raw, dict):
        raise MaintenanceIncompleteError(f"Marker field '{label}' must be an object.")
    if set(raw.keys()) != set(required_keys):
        raise MaintenanceIncompleteError(f"Marker field '{label}' contains invalid key set: {sorted(raw.keys())!r}.")
    return {
        "model_registry.db": _normalize_sha256(
            raw["model_registry.db"],
            allow_absent=False,
            field_name=f"{label}.model_registry.db",
        ),
        "model_registry.db-wal": _normalize_sha256(
            raw["model_registry.db-wal"],
            allow_absent=True,
            field_name=f"{label}.model_registry.db-wal",
        ),
        "model_registry.db-shm": _normalize_sha256(
            raw["model_registry.db-shm"],
            allow_absent=True,
            field_name=f"{label}.model_registry.db-shm",
        ),
        "conversations.db": _normalize_sha256(
            raw["conversations.db"],
            allow_absent=False,
            field_name=f"{label}.conversations.db",
        ),
    }


def _validate_contained_dirname(raw: Any, *, field_name: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise MaintenanceIncompleteError(f"Marker field '{field_name}' must be a non-empty relative directory name.")
    cleaned = raw.strip()
    if "/" in cleaned or "\\" in cleaned or ":" in cleaned or cleaned in (".", "..") or "\x00" in cleaned:
        raise MaintenanceIncompleteError(f"Unsafe directory name in marker field '{field_name}': {cleaned!r}.")
    return cleaned


def _fsync_dir_best_effort(dir_path: Path) -> None:
    """
    Synchronize parent directory metadata after atomic rename or unlink where supported.

    On POSIX, opening the directory with O_RDONLY and calling os.fsync() flushes rename/unlink
    metadata. On Windows NTFS, directory handles cannot be opened with os.open() for fsync();
    rename durability rests on temp-file os.fsync() plus NTFS metadata journaling.
    """
    if os.name == "nt":
        return
    flags = getattr(os, "O_RDONLY", 0)
    try:
        dir_fd = os.open(dir_path, flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


@lru_cache(maxsize=1)
def _get_windows_user_identity() -> tuple[str, str]:
    """Resolve and cache `(DOMAIN\\user_lower, SID)` once per process on Windows."""
    try:
        sid = _get_windows_current_user_sid()
    except InstanceLockError as exc:
        raise MaintenanceStateError(str(exc)) from exc
    proc_id = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"],
        capture_output=True,
        text=True,
        check=False,
    )
    current_account = ""
    if proc_id.returncode == 0 and proc_id.stdout.strip():
        row = proc_id.stdout.strip().splitlines()[-1]
        parts = [p.strip().strip('"') for p in row.split(",")]
        if parts:
            current_account = parts[0].lower()
    return current_account, sid


def _apply_restrictive_file_acl(path: Path) -> None:
    if os.name == "nt":
        _, sid = _get_windows_user_identity()
        proc = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(F)"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise MaintenanceStateError(f"Failed restricting Windows ACL on '{path.name}': {proc.stderr.strip()}")
    else:
        try:
            os.chmod(path, 0o600)
        except OSError as exc:
            raise MaintenanceStateError(f"Failed setting 0600 permissions on '{path.name}': {exc}") from exc


def _verify_restrictive_file_acl(path: Path) -> None:
    if os.name == "nt":
        current_account, current_sid = _get_windows_user_identity()

        proc = subprocess.run(
            ["icacls", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            raise MaintenanceStateError(f"Cannot inspect Windows ACL on '{path.name}'.")

        prefix = str(path).lower()
        found_owner_ace = False
        allowed = {current_sid.lower(), "owner rights"}
        if current_account:
            allowed.add(current_account)

        for raw in proc.stdout.splitlines():
            line = raw.strip()
            if not line or line.lower().startswith("successfully processed"):
                continue
            lower_line = line.lower()
            if lower_line.startswith(prefix):
                lower_line = lower_line[len(prefix) :].strip()
            for forbidden in _FORBIDDEN_WINDOWS_PRINCIPALS:
                if forbidden in lower_line:
                    raise MaintenanceStateError(
                        f"Maintenance file '{path.name}' exposes overly broad Windows ACL: {line}"
                    )
            principal = lower_line.split(":", 1)[0].strip()
            if principal in allowed and "(f)" in lower_line:
                found_owner_ace = True
        if not found_owner_ace:
            raise MaintenanceStateError(f"Maintenance file '{path.name}' lacks confirmed owner full-control ACL.")
    else:
        st = os.lstat(path)
        if (st.st_mode & 0o077) != 0:
            raise MaintenanceStateError(
                f"Maintenance file '{path.name}' exposes overly broad POSIX mode {oct(stat.S_IMODE(st.st_mode))}."
            )


def apply_and_verify_owner_acl(path: Path) -> None:
    """Public helper for applying and verifying restrictive owner-only permissions on a file."""
    _apply_restrictive_file_acl(path)
    _verify_restrictive_file_acl(path)


def validate_maintenance_marker_payload(
    payload: Any,
    *,
    expected_data_dir: Path,
) -> MaintenanceMarker:
    """Strictly validate parsed `.maintenance_rollback.json` payload against normalized `expected_data_dir`."""
    if not isinstance(payload, dict):
        raise MaintenanceIncompleteError("Maintenance marker JSON must be an object.")

    version = payload.get("schema_version")
    if type(version) is not int or version != MAINTENANCE_MARKER_SCHEMA_VERSION:
        raise MaintenanceIncompleteError(
            f"Unsupported or invalid maintenance marker schema_version: {version!r}."
        )

    operation_id = payload.get("operation_id")
    if not isinstance(operation_id, str) or not _OPERATION_ID_RE.fullmatch(operation_id):
        raise MaintenanceIncompleteError("Maintenance marker contains invalid operation_id.")

    operation_type = payload.get("operation_type")
    if operation_type not in ALLOWED_OPERATION_TYPES:
        raise MaintenanceIncompleteError(f"Unexpected maintenance marker operation_type: {operation_type!r}.")

    state = payload.get("state")
    allowed_states = (
        PERSISTED_MARKER_STATES if operation_type == ROLLBACK_OPERATION_TYPE else OPTION_B_PERSISTED_STATES
    )
    if not isinstance(state, str) or state not in allowed_states:
        raise MaintenanceIncompleteError(f"Corrupt or unrecognized maintenance marker state: {state!r}.")

    raw_data_dir = payload.get("data_dir")
    if not isinstance(raw_data_dir, str) or not raw_data_dir.strip():
        raise MaintenanceIncompleteError("Maintenance marker missing 'data_dir'.")
    expected_norm = os.path.normcase(os.path.abspath(str(expected_data_dir)))
    marker_norm = os.path.normcase(os.path.abspath(raw_data_dir))
    if marker_norm != expected_norm:
        raise MaintenanceIncompleteError(
            "Maintenance marker data_dir does not match target data directory."
        )

    archive_dir = payload.get("archive_dir")
    if not isinstance(archive_dir, str) or not archive_dir.strip() or "\x00" in archive_dir:
        raise MaintenanceIncompleteError("Maintenance marker missing valid 'archive_dir'.")

    archive_manifest_sha = _normalize_sha256(
        payload.get("archive_manifest_sha256"),
        allow_absent=False,
        field_name="archive_manifest_sha256",
    )

    stage_dir_name = _validate_contained_dirname(payload.get("stage_dir_name"), field_name="stage_dir_name")
    quarantine_dir_name = _validate_contained_dirname(
        payload.get("quarantine_dir_name"),
        field_name="quarantine_dir_name",
    )
    if os.path.normcase(stage_dir_name) == os.path.normcase(quarantine_dir_name):
        raise MaintenanceIncompleteError("Marker stage_dir_name and quarantine_dir_name must be distinct.")

    target_hashes = _validate_hash_map(payload.get("expected_target_hashes"), label="expected_target_hashes")
    pre_hashes = _validate_hash_map(
        payload.get("expected_pre_incident_hashes"),
        label="expected_pre_incident_hashes",
    )

    conversations_action = payload.get("conversations_action")
    if conversations_action not in CONVERSATIONS_ACTIONS:
        raise MaintenanceIncompleteError(f"Invalid marker conversations_action: {conversations_action!r}.")
    if operation_type == OPTION_B_OPERATION_TYPE and conversations_action not in SUPPORTED_CONVERSATIONS_ACTIONS:
        raise MaintenanceIncompleteError(
            f"Option B marker has unsupported conversations_action: {conversations_action!r}."
        )

    wal_mode_expected = payload.get("wal_mode_expected")
    if wal_mode_expected not in WAL_MODES_EXPECTED:
        raise MaintenanceIncompleteError(f"Invalid marker wal_mode_expected: {wal_mode_expected!r}.")

    verification_started = payload.get("verification_started")
    if type(verification_started) is not bool:
        raise MaintenanceIncompleteError("Invalid marker boolean 'verification_started'.")

    raw_digest = payload.get("expected_logical_digest_sha256")
    expected_digest: str | None
    if raw_digest is None:
        expected_digest = None
    else:
        expected_digest = _normalize_sha256(
            raw_digest,
            allow_absent=False,
            field_name="expected_logical_digest_sha256",
        )

    raw_counts = payload.get("expected_table_counts")
    expected_counts: dict[str, int] | None
    if raw_counts is None:
        expected_counts = None
    elif isinstance(raw_counts, dict) and all(
        isinstance(k, str) and type(v) is int and v >= 0 for k, v in raw_counts.items()
    ):
        expected_counts = dict(raw_counts)
    else:
        raise MaintenanceIncompleteError("Invalid marker 'expected_table_counts'.")

    created_at_utc = payload.get("created_at_utc")
    updated_at_utc = payload.get("updated_at_utc")
    if not isinstance(created_at_utc, str) or not created_at_utc.strip():
        raise MaintenanceIncompleteError("Maintenance marker missing 'created_at_utc'.")
    if not isinstance(updated_at_utc, str) or not updated_at_utc.strip():
        raise MaintenanceIncompleteError("Maintenance marker missing 'updated_at_utc'.")

    if operation_type == OPTION_B_OPERATION_TYPE and state == OPTION_B_AWAITING_OWNER_REVIEW:
        if not verification_started or expected_digest is None or expected_counts is None:
            raise MaintenanceIncompleteError(
                "Corrupt Option B review marker: verification_started, logical digest, and table counts required."
            )

    raw_notes = payload.get("notes", [])
    if not isinstance(raw_notes, list) or not all(isinstance(n, str) for n in raw_notes):
        raise MaintenanceIncompleteError("Maintenance marker 'notes' must be a list of strings.")

    return MaintenanceMarker(
        schema_version=version,
        operation_id=operation_id,
        operation_type=operation_type,
        state=state,
        data_dir=expected_norm,
        archive_dir=os.path.abspath(archive_dir.strip()),
        archive_manifest_sha256=archive_manifest_sha,
        stage_dir_name=stage_dir_name,
        quarantine_dir_name=quarantine_dir_name,
        expected_target_hashes=target_hashes,
        expected_pre_incident_hashes=pre_hashes,
        conversations_action=conversations_action,
        wal_mode_expected=wal_mode_expected,
        verification_started=verification_started,
        expected_logical_digest_sha256=expected_digest,
        expected_table_counts=expected_counts,
        created_at_utc=created_at_utc,
        updated_at_utc=updated_at_utc,
        notes=tuple(raw_notes[:100]),
    )


def inspect_maintenance_marker(data_dir: Path | str) -> MaintenanceMarker | None:
    """
    Inspect `.maintenance_rollback.json` inside `data_dir` without creating directories or
    opening SQLite. Fails closed (`MaintenanceIncompleteError`) on symlinks, reparse points,
    unreadable files, broad/corrupt state, or schema mismatch.
    """
    try:
        clean_dir = config.validate_storage_path(data_dir, allow_memory=False, expect_dir=True)
    except config.IsolationViolationError:
        raise
    except config.DataDirConfigError as exc:
        raise MaintenanceIncompleteError(f"Unsafe data directory for maintenance check: {exc}") from exc

    marker_path = clean_dir / MAINTENANCE_MARKER_FILENAME
    try:
        st = os.lstat(marker_path)
    except FileNotFoundError:
        return None
    except NotADirectoryError as exc:
        raise MaintenanceIncompleteError(f"Invalid data directory layout checking marker: {exc}") from exc
    except OSError as exc:
        raise MaintenanceIncompleteError(f"Unable to inspect maintenance marker '{MAINTENANCE_MARKER_FILENAME}': {exc}") from exc

    if _stat_is_link_or_reparse(marker_path, st):
        raise MaintenanceIncompleteError(
            f"Refusing symlink or reparse point maintenance marker at '{marker_path}'."
        )
    if not stat.S_ISREG(st.st_mode):
        raise MaintenanceIncompleteError(
            f"Maintenance marker at '{marker_path}' is not a regular file."
        )

    try:
        _verify_restrictive_file_acl(marker_path)
    except MaintenanceStateError as exc:
        raise MaintenanceIncompleteError(str(exc)) from exc

    if st.st_size > _MAX_MARKER_BYTES:
        raise MaintenanceIncompleteError(
            f"Maintenance marker exceeds maximum permitted size ({st.st_size} bytes)."
        )

    try:
        with open(marker_path, "r", encoding="utf-8") as fh:
            raw_text = fh.read(_MAX_MARKER_BYTES + 1)
    except (OSError, UnicodeDecodeError) as exc:
        raise MaintenanceIncompleteError(
            f"Unable to read maintenance marker '{marker_path}': {exc}"
        ) from exc

    if len(raw_text) > _MAX_MARKER_BYTES:
        raise MaintenanceIncompleteError("Maintenance marker text exceeds size ceiling.")

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise MaintenanceIncompleteError(
            f"Corrupt maintenance marker JSON at '{marker_path}': {exc}"
        ) from exc

    return validate_maintenance_marker_payload(parsed, expected_data_dir=clean_dir)


def assert_no_incomplete_maintenance(data_dir: Path | str) -> None:
    """
    Fail closed whenever an incomplete, corrupt, symlinked, or unverified maintenance
    marker is present in `data_dir`. Zero environment-variable bypass is permitted.
    """
    marker = inspect_maintenance_marker(data_dir)
    if marker is not None:
        raise MaintenanceIncompleteError(
            f"OpenModelHub startup/database open refused: incomplete rollback operation "
            f"'{marker.operation_id}' in state '{marker.state}'. Resume or verify offline recovery cleanly."
        )


def write_maintenance_marker_atomic(
    data_dir: Path | str,
    marker: MaintenanceMarker,
) -> MaintenanceMarker:
    """
    Validate and durably persist `.maintenance_rollback.json` with restrictive owner-only ACLs
    before replacing the target marker path.

    Phase 113S-4C2F restriction: refuses creating or updating markers unless
    `conversations_action == 'preserve_unchanged'`; general-purpose `conversations.db`
    rollback/replacement remains unsupported pending separate DB/WAL/SHM lifecycle work.
    """
    clean_dir = config.validate_storage_path(data_dir, allow_memory=False, expect_dir=True)
    clean_dir.mkdir(parents=True, exist_ok=True)
    validated = validate_maintenance_marker_payload(marker.to_dict(), expected_data_dir=clean_dir)
    if validated.conversations_action not in SUPPORTED_CONVERSATIONS_ACTIONS:
        raise MaintenanceStateError(
            f"Unsupported conversations_action '{validated.conversations_action}': "
            "general-purpose conversations.db rollback/replacement is not supported in this milestone."
        )

    marker_path = clean_dir / MAINTENANCE_MARKER_FILENAME
    try:
        existing_st = os.lstat(marker_path)
    except FileNotFoundError:
        existing_st = None
    if existing_st is not None:
        if _stat_is_link_or_reparse(marker_path, existing_st) or not stat.S_ISREG(existing_st.st_mode):
            raise MaintenanceStateError(f"Refusing unsafe existing maintenance marker target '{marker_path}'.")

    temp_path = clean_dir / f".{MAINTENANCE_MARKER_FILENAME}.tmp.{uuid.uuid4().hex}"
    content = json.dumps(validated.to_dict(), indent=2, sort_keys=True) + "\n"
    fd: int | None = None
    try:
        fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        fd = None

        _apply_restrictive_file_acl(temp_path)
        with open(temp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())

        os.replace(temp_path, marker_path)
        _fsync_dir_best_effort(clean_dir)

        post_st = os.lstat(marker_path)
        if _stat_is_link_or_reparse(marker_path, post_st) or not stat.S_ISREG(post_st.st_mode):
            raise MaintenanceStateError(f"Maintenance marker '{marker_path}' failed post-replace safety check.")
        _verify_restrictive_file_acl(marker_path)
        return validated
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            temp_st = os.lstat(temp_path)
            if temp_st is not None:
                temp_path.unlink()
        except OSError:
            pass
        raise


def remove_maintenance_marker(
    data_dir: Path | str,
    *,
    expected_operation_id: str,
    expected_operation_type: str = ROLLBACK_OPERATION_TYPE,
) -> None:
    """
    Remove `.maintenance_rollback.json` ONLY after confirming `operation_type`,
    `expected_operation_id`, supported `conversations_action`, and verified terminal state.
    """
    clean_dir = config.validate_storage_path(data_dir, allow_memory=False, expect_dir=True)
    marker = inspect_maintenance_marker(clean_dir)
    if marker is None:
        return
    if marker.operation_type != expected_operation_type:
        raise MaintenanceStateError(
            f"Refusing to remove maintenance marker with operation_type '{marker.operation_type}' "
            f"(expected '{expected_operation_type}')."
        )
    if marker.operation_id != expected_operation_id:
        raise MaintenanceStateError(
            f"Refusing to remove maintenance marker owned by '{marker.operation_id}' "
            f"(expected '{expected_operation_id}')."
        )
    if marker.conversations_action not in SUPPORTED_CONVERSATIONS_ACTIONS:
        raise MaintenanceStateError(
            f"Refusing to clear maintenance marker '{marker.operation_id}' with unsupported "
            f"conversations_action '{marker.conversations_action}'; preserve marker and affected files "
            "for owner-reviewed recovery."
        )
    allowed_clear_states = (
        TERMINAL_CLEARABLE_STATES
        if expected_operation_type == ROLLBACK_OPERATION_TYPE
        else OPTION_B_CLEARABLE_STATES
    )
    if marker.state not in allowed_clear_states:
        raise MaintenanceStateError(
            f"Refusing to clear incomplete maintenance marker in unverified state '{marker.state}'."
        )
    marker_path = clean_dir / MAINTENANCE_MARKER_FILENAME
    marker_path.unlink()
    _fsync_dir_best_effort(clean_dir)
