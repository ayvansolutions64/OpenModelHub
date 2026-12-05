"""
OpenModelHub - Audited Model Registry SQLite Recovery Tooling (Milestone 113 Phase 113S-4C1)

Provides a fail-closed, auditable recovery workflow for SQLite WAL-mode databases:
- Zero side effects on import; requires explicit target and conversation DB paths
  (zero fallback to backend/data).
- Explicitly models sidecar expectations (`SIDECAR_ABSENT` vs exact 64-char SHA-256)
  and never skips verification when an optional argument is omitted.
- Validates external backup archives strictly before opening SQLite: rejects absolute
  manifest paths, traversal segments, root escapes, duplicate or unexpected manifest
  entries, missing required entries, symlinks, NTFS reparse points, non-regular files,
  hash mismatches, and broad/unsafe filesystem ACLs/permissions without modifying archives.
- Enforces production isolation (`OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR`) and requires
  explicit `--authorize-production-maintenance` opt-in for paths under `backend/data`.
- Manages WAL files strictly through standard SQLite APIs (`PRAGMA wal_checkpoint(RESTART)`
  followed by `PRAGMA wal_checkpoint(TRUNCATE)`), validating returned `(busy, log,
  checkpointed)` tuples cleanly without ever manually deleting `-wal`/`-shm` sidecars.
- Refuses Option A replacement whenever any WAL/SHM sidecar remains on disk, verifies
  restored SQLite integrity, and generates a redacted, owner-readable logical summary via
  post-close isolated read-only inspection (`?mode=ro&immutable=1`).
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import ctypes
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from typing import Any
import uuid

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import config  # noqa: E402
from services.instance_lock import (  # noqa: E402
    _FORBIDDEN_WINDOWS_PRINCIPALS,
    DataDirInstanceLock,
)
from services.maintenance_state import (  # noqa: E402
    MAINTENANCE_MARKER_FILENAME,
    MAINTENANCE_MARKER_SCHEMA_VERSION,
    OPTION_B_AWAITING_OWNER_REVIEW,
    OPTION_B_OPERATION_TYPE,
    OPTION_B_PENDING,
    OPTION_B_PERSISTED_STATES,
    PERSISTED_MARKER_STATES,
    ROLLBACK_OPERATION_TYPE,
    SUPPORTED_CONVERSATIONS_ACTIONS,
    MaintenanceIncompleteError,
    MaintenanceMarker,
    MaintenanceStateError,
    _apply_restrictive_file_acl,
    _fsync_dir_best_effort,
    _get_windows_user_identity,
    _verify_restrictive_file_acl,
    apply_and_verify_owner_acl,
    assert_no_incomplete_maintenance,
    inspect_maintenance_marker,
    remove_maintenance_marker,
    write_maintenance_marker_atomic,
)

EXPECTED_REGISTRY_TABLES = ("models", "model_installations", "model_pull_jobs")
SIDECAR_ABSENT = "ABSENT"
SQLITE_BUSY_TIMEOUT_MS = 1000
MAX_OWNER_SUMMARY_ROWS = 200


class RecoveryError(RuntimeError):
    """Base error for controlled database recovery failures."""


class RecoverySafetyError(RecoveryError):
    """Raised when path, isolation, link-safety, or mandatory preconditions fail."""


class HashVerificationError(RecoveryError):
    """Raised when pre-operation, sidecar, or post-operation SHA-256 verification fails."""


class BackupVerificationError(RecoveryError):
    """Raised when the external preservation archive cannot be verified cleanly."""


class CheckpointFailedError(RecoveryError):
    """Raised when WAL checkpointing fails, is blocked (`busy!=0`), or is partial."""


class IntegrityVerificationError(RecoveryError):
    """Raised when SQLite integrity, foreign keys, schema version, or logical state fail checks."""


class AmbiguousRecoveryStateError(RecoveryError):
    """Raised when on-disk live, stage, or quarantine state conflicts with expected rollback state."""


class ExternalProcessContentionError(RecoverySafetyError):
    """Raised when an external OS process handle holds target database or sidecar files open."""


@dataclass(frozen=True)
class ExpectedIncidentHashes:
    db_sha256: str
    wal_sha256: str | None = None
    shm_sha256: str | None = None
    conversations_sha256: str | None = None


@dataclass(frozen=True)
class CheckpointResult:
    busy: int
    log_frames: int
    checkpointed_frames: int
    truncate_busy: int = 0
    truncate_log_frames: int = 0
    truncate_checkpointed_frames: int = 0


@dataclass(frozen=True)
class IntegrityReport:
    journal_mode: str
    user_version: int
    quick_check_ok: bool
    integrity_ok: bool
    foreign_key_violations: int
    table_counts: dict[str, int]
    logical_digest_sha256: str


@dataclass(frozen=True)
class OwnerLogicalSummary:
    schema_version: int
    journal_mode: str
    integrity_ok: bool
    quick_check_ok: bool
    foreign_key_violations: int
    table_counts: dict[str, int]
    logical_digest_sha256: str
    resulting_db_sha256: str
    models: list[dict[str, Any]]
    installations: list[dict[str, Any]]
    pull_job_status_counts: dict[str, int]
    pull_jobs: list[dict[str, Any]]
    provenance_note: str


@dataclass(frozen=True)
class OptionBRecoveryResult:
    db_path: Path
    pre_db_sha256: str
    post_db_sha256: str
    pre_checkpoint_logical_digest_sha256: str
    checkpoint: CheckpointResult
    integrity: IntegrityReport
    owner_summary: OwnerLogicalSummary
    wal_exists_after: bool
    wal_size_after: int
    shm_exists_after: bool
    shm_size_after: int
    conversations_unchanged: bool
    backup_verified: bool
    lock_used: bool
    operation_id: str
    maintenance_marker_state: str
    marker_retained_for_owner_review: bool


@dataclass(frozen=True)
class FinalizeOptionBResult:
    db_path: Path
    conversations_db_path: Path
    archive_dir: Path
    archive_manifest_sha256: str
    operation_id: str
    previous_marker_state: str
    final_db_sha256: str
    final_wal_exists: bool
    final_wal_size: int
    final_shm_exists: bool
    final_shm_size: int
    conversations_unchanged: bool
    integrity: IntegrityReport
    owner_summary: OwnerLogicalSummary
    marker_cleared: bool
    lock_used: bool


@dataclass(frozen=True)
class OptionARestoreResult:
    db_path: Path
    restored_from: Path
    pre_db_sha256: str
    post_db_sha256: str
    integrity: IntegrityReport
    owner_summary: OwnerLogicalSummary
    conversations_unchanged: bool
    backup_verified: bool
    lock_used: bool


@dataclass(frozen=True)
class CrashSafeRollbackResult:
    db_path: Path
    conversations_db_path: Path
    archive_dir: Path
    archive_manifest_sha256: str
    operation_id: str
    resumed: bool
    recovered_from_state: str | None
    final_state: str
    conversations_action: str
    conversations_unchanged: bool
    wal_mode_reconciled: str
    pre_db_sha256: str
    post_db_sha256: str
    backup_db_sha256: str
    backup_wal_sha256: str
    post_wal_exists: bool
    post_wal_size: int
    post_wal_sha256: str | None
    post_shm_exists: bool
    post_shm_size: int
    post_shm_sha256: str | None
    byte_identical_to_backup_db: bool
    logically_equivalent_only: bool
    equivalence_classification: str
    sidecar_changes: list[str]
    integrity: IntegrityReport
    owner_summary: OwnerLogicalSummary
    marker_cleared: bool
    lock_used: bool
    quarantine_dir: Path | None
    audit_trail: list[str]


def _normalize_sha256(digest: Any, *, field_name: str = "SHA-256 digest") -> str:
    if not isinstance(digest, str):
        raise RecoverySafetyError(f"{field_name} must be a 64-character hex string.")
    cleaned = digest.strip().upper()
    if len(cleaned) != 64 or any(ch not in "0123456789ABCDEF" for ch in cleaned):
        raise RecoverySafetyError(f"Invalid {field_name} format: {digest!r}")
    return cleaned


def _normalize_sidecar_expectation(spec: Any, *, label: str) -> str:
    """Validate explicit tri-state sidecar specification (`ABSENT` or 64-char SHA-256)."""
    if spec is None:
        raise RecoverySafetyError(
            f"Expected {label} sidecar state must be specified explicitly "
            f"('{SIDECAR_ABSENT}' or 64-character SHA-256)."
        )
    if not isinstance(spec, str):
        raise RecoverySafetyError(f"Expected {label} sidecar specification must be a string.")
    cleaned = spec.strip().upper()
    if cleaned == SIDECAR_ABSENT:
        return SIDECAR_ABSENT
    return _normalize_sha256(cleaned, field_name=f"{label} SHA-256")


def _lstat_no_follow(path: Path, *, error_cls: type[RecoveryError] = RecoverySafetyError) -> os.stat_result:
    try:
        return os.lstat(path)
    except FileNotFoundError as exc:
        raise error_cls(f"Required path does not exist: '{path}'") from exc
    except OSError as exc:
        raise error_cls(f"Unable to inspect path '{path}': {exc}") from exc


def _assert_not_link_or_reparse(
    path: Path,
    st: os.stat_result,
    *,
    error_cls: type[RecoveryError] = RecoverySafetyError,
) -> None:
    attrs = getattr(st, "st_file_attributes", 0) or 0
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if stat.S_ISLNK(st.st_mode) or path.is_symlink() or bool(attrs & reparse_flag):
        raise error_cls(f"Refusing symlink or reparse point at '{path}'.")


def _assert_regular_existing_file(
    path: Path,
    *,
    error_cls: type[RecoveryError] = RecoverySafetyError,
) -> os.stat_result:
    st = _lstat_no_follow(path, error_cls=error_cls)
    _assert_not_link_or_reparse(path, st, error_cls=error_cls)
    if not stat.S_ISREG(st.st_mode):
        raise error_cls(f"Expected regular file at '{path}', found non-regular type.")
    return st


def _assert_safe_directory_chain(
    directory: Path,
    *,
    error_cls: type[RecoveryError] = RecoverySafetyError,
) -> os.stat_result:
    st = _lstat_no_follow(directory, error_cls=error_cls)
    _assert_not_link_or_reparse(directory, st, error_cls=error_cls)
    if not stat.S_ISDIR(st.st_mode):
        raise error_cls(f"Expected directory at '{directory}', found non-directory.")
    for parent in Path(os.path.abspath(str(directory))).parents:
        if parent == parent.parent:
            break
        if os.name != "nt" and parent in (Path("/var"), Path("/tmp")):
            continue
        pst = _lstat_no_follow(parent, error_cls=error_cls)
        _assert_not_link_or_reparse(parent, pst, error_cls=error_cls)
    return st


def _assert_safe_sidecar_if_present(path: Path) -> bool:
    """Validate sibling WAL/SHM path link safety without opening SQLite. Returns True if present."""
    config.validate_storage_path(path, allow_memory=False, expect_dir=False)
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    _assert_regular_existing_file(path)
    return True


def _verify_restrictive_backup_permissions(path: Path, *, is_dir: bool) -> None:
    """Fail closed if a backup directory, manifest, or copied DB file exposes broad access."""
    if is_dir:
        _assert_safe_directory_chain(path, error_cls=BackupVerificationError)
    else:
        _assert_regular_existing_file(path, error_cls=BackupVerificationError)

    if os.name == "nt":
        proc = subprocess.run(
            ["icacls", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            raise BackupVerificationError(f"Unable to inspect Windows ACL protections on '{path}'.")
        prefix = str(path).lower()
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line or line.lower().startswith("successfully processed"):
                continue
            lower_line = line.lower()
            if lower_line.startswith(prefix):
                lower_line = lower_line[len(prefix) :].strip()
            for forbidden in _FORBIDDEN_WINDOWS_PRINCIPALS:
                if forbidden in lower_line:
                    raise BackupVerificationError(
                        f"Backup path '{path}' exposes unsafe Windows ACL permissions: {line}"
                    )
    else:
        st = _lstat_no_follow(path, error_cls=BackupVerificationError)
        forbidden_mask = 0o077
        if (st.st_mode & forbidden_mask) != 0:
            raise BackupVerificationError(
                f"Backup path '{path}' has overly permissive POSIX mode "
                f"({oct(stat.S_IMODE(st.st_mode))}); expected zero group/other access."
            )


def compute_file_sha256(path: Path) -> str:
    """Compute uppercase SHA-256 hex digest of a validated regular file using chunked reads."""
    _assert_regular_existing_file(path)
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().upper()


def validate_recovery_target(
    raw_path: Path | str | None,
    *,
    expected_filename: str | None = None,
    allow_production_maintenance: bool = False,
) -> Path:
    """
    Validate an explicit SQLite target file path. Fails closed on missing targets,
    unexpected filenames, symlinks/reparse points, active test isolation, or unapproved
    production paths.
    """
    if raw_path is None:
        raise RecoverySafetyError("Target database path must be provided explicitly (no default fallback).")

    clean_path = config.validate_storage_path(raw_path, allow_memory=False, expect_dir=False)
    if expected_filename is not None and clean_path.name != expected_filename:
        raise RecoverySafetyError(
            f"Unexpected target filename '{clean_path.name}'; expected '{expected_filename}'."
        )

    _assert_regular_existing_file(clean_path)

    if config.is_path_in_production_data(clean_path) and not allow_production_maintenance:
        raise RecoverySafetyError(
            f"Refusing production database target '{clean_path}' without explicit "
            "production maintenance authorization."
        )
    return clean_path


def _parse_safe_manifest_relpath(raw_rel: str, manifest_path: Path) -> str:
    """Reject absolute paths, Windows drive letters, path traversal, and empty/dot segments."""
    if not raw_rel or "\x00" in raw_rel:
        raise BackupVerificationError(f"Empty or null manifest path in '{manifest_path}'.")
    if raw_rel.startswith(("/", "\\")):
        raise BackupVerificationError(f"Absolute path rejected in manifest '{manifest_path}': {raw_rel!r}")
    if len(raw_rel) >= 2 and raw_rel[1] == ":" and raw_rel[0].isalpha():
        raise BackupVerificationError(f"Drive-qualified path rejected in manifest '{manifest_path}': {raw_rel!r}")
    if "\\" in raw_rel:
        raise BackupVerificationError(f"Non-canonical backslash path rejected in manifest '{manifest_path}': {raw_rel!r}")

    parts = raw_rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise BackupVerificationError(
            f"Path traversal or non-canonical segment rejected in manifest '{manifest_path}': {raw_rel!r}"
        )
    return PurePosixPath(*parts).as_posix()


def verify_backup_manifest(
    backup_dir: Path | str | None,
    *,
    target_data_dir: Path,
    required_files: tuple[str, ...],
    live_hashes_to_match: dict[str, str],
) -> dict[str, str]:
    """
    Validate an external preservation backup directory, restrictive permissions, strict
    manifest path canonicalization/allowlisting, and SHA-256 parity with live disk files
    without mutating any archived file or manifest.
    """
    if backup_dir is None:
        raise BackupVerificationError("Preservation backup directory must be specified explicitly.")
    if not required_files:
        raise BackupVerificationError("Required backup file list cannot be empty.")

    clean_backup = config.validate_storage_path(backup_dir, allow_memory=False, expect_dir=True)
    _assert_safe_directory_chain(clean_backup, error_cls=BackupVerificationError)
    _verify_restrictive_backup_permissions(clean_backup, is_dir=True)

    backup_real = Path(os.path.normcase(os.path.realpath(clean_backup)))
    target_real = Path(os.path.normcase(os.path.realpath(target_data_dir)))
    repo_real = Path(os.path.normcase(os.path.realpath(REPO_ROOT)))
    if backup_real == target_real or backup_real.is_relative_to(target_real):
        raise BackupVerificationError(
            f"Backup directory '{clean_backup}' must reside outside target data directory '{target_data_dir}'."
        )
    if backup_real == repo_real or backup_real.is_relative_to(repo_real):
        raise BackupVerificationError(
            f"Backup directory '{clean_backup}' must reside outside the Git repository '{REPO_ROOT}'."
        )

    manifest_path = clean_backup / "MANIFEST.sha256"
    config.validate_storage_path(manifest_path, allow_memory=False, expect_dir=False)
    _verify_restrictive_backup_permissions(manifest_path, is_dir=False)

    manifest_hashes: dict[str, str] = {}
    for raw_line in manifest_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "  " not in line:
            raise BackupVerificationError(f"Malformed manifest entry in '{manifest_path}': {line!r}")
        digest_part, rel_part = line.split("  ", 1)
        rel_clean = _parse_safe_manifest_relpath(rel_part, manifest_path)
        if rel_clean in manifest_hashes:
            raise BackupVerificationError(
                f"Duplicate manifest entry '{rel_clean}' rejected in '{manifest_path}'."
            )
        manifest_hashes[rel_clean] = _normalize_sha256(digest_part, field_name="manifest SHA-256")

    if not manifest_hashes:
        raise BackupVerificationError(f"Backup manifest '{manifest_path}' is empty.")

    required_set = set(required_files)
    flat_expected = set(required_set)
    nested_expected = {f"files/{name}" for name in required_set}
    manifest_keys = set(manifest_hashes.keys())

    if manifest_keys == flat_expected:
        prefix = ""
    elif manifest_keys == nested_expected:
        prefix = "files/"
    else:
        missing = sorted(flat_expected - manifest_keys) if manifest_keys <= flat_expected else sorted(
            f"{name}" for name in required_set if name not in manifest_keys and f"files/{name}" not in manifest_keys
        )
        unexpected = sorted(manifest_keys - flat_expected - nested_expected)
        if unexpected:
            raise BackupVerificationError(
                f"Unexpected or unauthorized manifest entries in '{manifest_path}': {', '.join(unexpected)}"
            )
        if missing:
            raise BackupVerificationError(
                f"Backup manifest '{manifest_path}' is missing required entry/entries: {', '.join(missing)}"
            )
        raise BackupVerificationError(
            f"Mixed or inconsistent manifest layout in '{manifest_path}': {sorted(manifest_keys)!r}"
        )

    verified: dict[str, str] = {}
    for filename in required_files:
        rel_key = f"{prefix}{filename}"
        backup_file = clean_backup / rel_key
        config.validate_storage_path(backup_file, allow_memory=False, expect_dir=False)
        resolved_backup_file = Path(os.path.normcase(os.path.realpath(backup_file)))
        if resolved_backup_file == backup_real or not resolved_backup_file.is_relative_to(backup_real):
            raise BackupVerificationError(
                f"Backup file path '{backup_file}' escapes backup root '{clean_backup}'."
            )
        _verify_restrictive_backup_permissions(backup_file, is_dir=False)

        actual_backup_hash = compute_file_sha256(backup_file)
        expected_manifest_hash = manifest_hashes[rel_key]
        if actual_backup_hash != expected_manifest_hash:
            raise BackupVerificationError(
                f"Backup file '{backup_file}' hash mismatch: actual={actual_backup_hash}, "
                f"manifest={expected_manifest_hash}."
            )
        if filename not in live_hashes_to_match or actual_backup_hash != live_hashes_to_match[filename]:
            raise BackupVerificationError(
                f"Backup file '{filename}' ({actual_backup_hash}) does not match live incident file "
                f"({live_hashes_to_match.get(filename)})."
            )
        verified[filename] = actual_backup_hash

    return verified


def _normalize_expected_hashes_map(
    expected: ExpectedIncidentHashes,
) -> dict[str, str]:
    """Validate and normalize all four ExpectedIncidentHashes fields into canonical dict form."""
    if not isinstance(expected, ExpectedIncidentHashes):
        raise RecoverySafetyError("ExpectedIncidentHashes specification is required.")
    return {
        "model_registry.db": _normalize_sha256(
            expected.db_sha256,
            field_name="model_registry.db SHA-256",
        ),
        "model_registry.db-wal": _normalize_sidecar_expectation(
            expected.wal_sha256,
            label="model_registry.db-wal",
        ),
        "model_registry.db-shm": _normalize_sidecar_expectation(
            expected.shm_sha256,
            label="model_registry.db-shm",
        ),
        "conversations.db": _normalize_sha256(
            expected.conversations_sha256,
            field_name="conversations.db SHA-256",
        ),
    }


def _verify_expected_pre_hashes(
    db_path: Path,
    expected: ExpectedIncidentHashes,
    *,
    conversations_db_path: Path,
) -> dict[str, str]:
    """Verify explicit target DB, conversations DB, and tri-state WAL/SHM sidecars before SQLite open."""
    if not isinstance(expected, ExpectedIncidentHashes):
        raise RecoverySafetyError("ExpectedIncidentHashes specification is required.")

    observed: dict[str, str] = {}
    expected_db = _normalize_sha256(expected.db_sha256, field_name="model_registry.db SHA-256")
    actual_db = compute_file_sha256(db_path)
    if actual_db != expected_db:
        raise HashVerificationError(
            f"Pre-operation hash mismatch for '{db_path}': expected={expected_db}, actual={actual_db}."
        )
    observed[db_path.name] = actual_db

    expected_conv = _normalize_sha256(
        expected.conversations_sha256,
        field_name="conversations.db SHA-256",
    )
    actual_conv = compute_file_sha256(conversations_db_path)
    if actual_conv != expected_conv:
        raise HashVerificationError(
            f"Pre-operation hash mismatch for '{conversations_db_path}': "
            f"expected={expected_conv}, actual={actual_conv}."
        )
    observed[conversations_db_path.name] = actual_conv

    sidecars = (
        ("WAL", Path(f"{db_path}-wal"), expected.wal_sha256),
        ("SHM", Path(f"{db_path}-shm"), expected.shm_sha256),
    )
    for label, sidecar_path, sidecar_spec in sidecars:
        normalized_spec = _normalize_sidecar_expectation(sidecar_spec, label=label)
        sidecar_exists = _assert_safe_sidecar_if_present(sidecar_path)
        if normalized_spec == SIDECAR_ABSENT:
            if sidecar_exists:
                raise HashVerificationError(
                    f"Unexpected {label} sidecar exists at '{sidecar_path}'; expected '{SIDECAR_ABSENT}'."
                )
        else:
            if not sidecar_exists:
                raise HashVerificationError(f"Expected {label} file missing at '{sidecar_path}'.")
            actual_sidecar = compute_file_sha256(sidecar_path)
            if actual_sidecar != normalized_spec:
                raise HashVerificationError(
                    f"Pre-operation {label} hash mismatch for '{sidecar_path}': "
                    f"expected={normalized_spec}, actual={actual_sidecar}."
                )
            observed[sidecar_path.name] = actual_sidecar

    return observed


def _fetchall_closed(
    connection: sqlite3.Connection,
    sql: str,
    params: tuple[Any, ...] = (),
) -> list[Any]:
    """Execute a SQL statement, fully consume all rows, and close the cursor deterministically."""
    cursor = connection.execute(sql, params)
    try:
        return cursor.fetchall()
    finally:
        cursor.close()


def _fetchone_closed(
    connection: sqlite3.Connection,
    sql: str,
    params: tuple[Any, ...] = (),
) -> Any:
    """Execute a SQL statement, consume its single row, and close the cursor deterministically."""
    cursor = connection.execute(sql, params)
    try:
        return cursor.fetchone()
    finally:
        cursor.close()


def capture_logical_registry_snapshot(
    connection: sqlite3.Connection,
    *,
    required_tables: tuple[str, ...] = EXPECTED_REGISTRY_TABLES,
) -> tuple[dict[str, int], str]:
    """
    Read deterministic ordered rows from registry tables and compute a canonical SHA-256 digest.

    Fully consumes and closes every SQLite cursor and maps database errors to
    `IntegrityVerificationError`, leaving no active statements or read transactions open.
    """
    try:
        table_rows = _fetchall_closed(
            connection,
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'",
        )
    except sqlite3.DatabaseError as exc:
        raise IntegrityVerificationError(f"Failed inspecting registry schema tables: {exc}") from exc

    present_tables = {row[0] for row in table_rows}
    missing = [tbl for tbl in required_tables if tbl not in present_tables]
    if missing:
        raise IntegrityVerificationError(
            f"Missing required model registry tables: {', '.join(missing)}"
        )

    snapshot_payload: dict[str, list[dict[str, Any]]] = {}
    counts: dict[str, int] = {}
    for table in required_tables:
        order_col = "id" if table in ("models", "model_installations", "model_pull_jobs") else "rowid"
        try:
            rows = _fetchall_closed(connection, f"SELECT * FROM {table} ORDER BY {order_col} ASC")
        except sqlite3.DatabaseError as exc:
            raise IntegrityVerificationError(
                f"Failed capturing logical snapshot from table '{table}': {exc}"
            ) from exc
        row_dicts = [{key: row[key] for key in row.keys()} for row in rows]
        snapshot_payload[table] = row_dicts
        counts[table] = len(row_dicts)

    canonical_json = json.dumps(snapshot_payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest().upper()
    return counts, digest


def inspect_sqlite_integrity(
    connection: sqlite3.Connection,
    *,
    expected_user_version: int | None = 1,
    verify_registry_tables: bool = True,
) -> IntegrityReport:
    """Run SQLite structural, foreign-key, schema-version, and logical consistency checks."""
    try:
        journal_mode = str(_fetchone_closed(connection, "PRAGMA journal_mode")[0]).lower()
        user_version = int(_fetchone_closed(connection, "PRAGMA user_version")[0])

        quick_rows = [str(row[0]) for row in _fetchall_closed(connection, "PRAGMA quick_check")]
        quick_ok = quick_rows == ["ok"]

        integrity_rows = [str(row[0]) for row in _fetchall_closed(connection, "PRAGMA integrity_check")]
        integrity_ok = integrity_rows == ["ok"]

        fk_rows = _fetchall_closed(connection, "PRAGMA foreign_key_check")
        fk_violations = len(fk_rows)
    except sqlite3.DatabaseError as exc:
        raise IntegrityVerificationError(f"SQLite integrity inspection failed: {exc}") from exc

    if not quick_ok:
        raise IntegrityVerificationError(f"PRAGMA quick_check failed: {quick_rows!r}")
    if not integrity_ok:
        raise IntegrityVerificationError(f"PRAGMA integrity_check failed: {integrity_rows!r}")
    if fk_violations != 0:
        raise IntegrityVerificationError(
            f"PRAGMA foreign_key_check reported {fk_violations} violation(s)."
        )
    if expected_user_version is not None and user_version != expected_user_version:
        raise IntegrityVerificationError(
            f"Unexpected SQLite user_version {user_version}; expected {expected_user_version}."
        )

    if verify_registry_tables:
        counts, logical_digest = capture_logical_registry_snapshot(connection)
    else:
        counts = {}
        logical_digest = hashlib.sha256(b"{}").hexdigest().upper()

    return IntegrityReport(
        journal_mode=journal_mode,
        user_version=user_version,
        quick_check_ok=quick_ok,
        integrity_ok=integrity_ok,
        foreign_key_violations=fk_violations,
        table_counts=counts,
        logical_digest_sha256=logical_digest,
    )


def _sqlite_immutable_ro_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro&immutable=1"


def build_owner_logical_summary(
    db_path: Path,
    *,
    authoritative_integrity: IntegrityReport,
    resulting_db_sha256: str,
    expected_pre_checkpoint_digest: str | None = None,
) -> OwnerLogicalSummary:
    """
    Build a redacted, owner-readable logical verification summary strictly via isolated
    immutable read-only inspection (`?mode=ro&immutable=1`), omitting local paths,
    raw metadata blobs, and free-text messages while preserving model/installation/job state.
    """
    ro_conn = sqlite3.connect(_sqlite_immutable_ro_uri(db_path), uri=True)
    ro_conn.row_factory = sqlite3.Row
    try:
        ro_integrity = inspect_sqlite_integrity(
            ro_conn,
            expected_user_version=authoritative_integrity.user_version,
            verify_registry_tables=True,
        )
        if ro_integrity.logical_digest_sha256 != authoritative_integrity.logical_digest_sha256:
            raise IntegrityVerificationError(
                "Post-close immutable verification logical digest diverged from post-checkpoint digest."
            )
        if (
            expected_pre_checkpoint_digest is not None
            and ro_integrity.logical_digest_sha256 != expected_pre_checkpoint_digest
        ):
            raise IntegrityVerificationError(
                "Post-close immutable verification logical digest diverged from pre-checkpoint digest."
            )

        models_rows = _fetchall_closed(
            ro_conn,
            """
            SELECT id, canonical_name, display_name, source, model_format
            FROM models
            ORDER BY id ASC
            LIMIT ?
            """,
            (MAX_OWNER_SUMMARY_ROWS,),
        )
        models = [
            {
                "id": int(r["id"]),
                "canonical_name": str(r["canonical_name"]),
                "display_name": str(r["display_name"]),
                "source": str(r["source"]),
                "model_format": r["model_format"],
            }
            for r in models_rows
        ]

        inst_rows = _fetchall_closed(
            ro_conn,
            """
            SELECT id, model_id, runtime, runtime_model_id, status, installed_at
            FROM model_installations
            ORDER BY id ASC
            LIMIT ?
            """,
            (MAX_OWNER_SUMMARY_ROWS,),
        )
        installations = [
            {
                "id": int(r["id"]),
                "model_id": int(r["model_id"]),
                "runtime": str(r["runtime"]),
                "runtime_model_id": str(r["runtime_model_id"]),
                "status": str(r["status"]),
                "installed_at": r["installed_at"],
            }
            for r in inst_rows
        ]

        all_job_statuses = [
            str(r["status"])
            for r in _fetchall_closed(ro_conn, "SELECT status FROM model_pull_jobs ORDER BY id ASC")
        ]
        status_counts = dict(sorted(Counter(all_job_statuses).items()))

        job_rows = _fetchall_closed(
            ro_conn,
            """
            SELECT id, runtime, model, status, progress, completed_bytes, total_bytes, created_at, completed_at
            FROM model_pull_jobs
            ORDER BY id ASC
            LIMIT ?
            """,
            (MAX_OWNER_SUMMARY_ROWS,),
        )
        pull_jobs = [
            {
                "id": str(r["id"]),
                "runtime": str(r["runtime"]),
                "model": str(r["model"]),
                "status": str(r["status"]),
                "progress": float(r["progress"]),
                "completed_bytes": int(r["completed_bytes"]),
                "total_bytes": r["total_bytes"],
                "created_at": r["created_at"],
                "completed_at": r["completed_at"],
            }
            for r in job_rows
        ]
    finally:
        ro_conn.close()

    if compute_file_sha256(db_path) != resulting_db_sha256:
        raise HashVerificationError("Immutable post-close check unexpectedly altered database hash.")

    return OwnerLogicalSummary(
        schema_version=authoritative_integrity.user_version,
        journal_mode=authoritative_integrity.journal_mode,
        integrity_ok=ro_integrity.integrity_ok,
        quick_check_ok=ro_integrity.quick_check_ok,
        foreign_key_violations=ro_integrity.foreign_key_violations,
        table_counts=dict(ro_integrity.table_counts),
        logical_digest_sha256=ro_integrity.logical_digest_sha256,
        resulting_db_sha256=resulting_db_sha256,
        models=models,
        installations=installations,
        pull_job_status_counts=status_counts,
        pull_jobs=pull_jobs,
        provenance_note=(
            "Verified via isolated read-only inspection (?mode=ro&immutable=1). Confirms current "
            "SQLite structural and logical integrity only; without an authentic pre-incident backup, "
            "healthy checks do not establish pre-incident historical row equivalence."
        ),
    )


def _inspect_wal_header_versions(db_path: Path) -> tuple[int, int]:
    """Read SQLite header bytes 18..19 (write/read format versions: 2 == WAL) without opening SQLite."""
    with open(db_path, "rb") as f:
        header = f.read(24)
    if len(header) < 20 or not header.startswith(b"SQLite format 3\x00"):
        raise IntegrityVerificationError(f"Database '{db_path}' lacks a valid SQLite format 3 header.")
    return int(header[18]), int(header[19])


def _validate_checkpoint_row(pragma_name: str, row: Any) -> tuple[int, int, int]:
    if row is None or len(row) != 3:
        raise CheckpointFailedError(f"Unexpected {pragma_name} response row: {row!r}")
    busy, log_frames, checkpointed_frames = int(row[0]), int(row[1]), int(row[2])
    if busy != 0:
        raise CheckpointFailedError(
            f"{pragma_name} blocked by concurrent database connection (busy={busy}, "
            f"log={log_frames}, checkpointed={checkpointed_frames})."
        )
    if log_frames < 0 or checkpointed_frames < 0:
        raise CheckpointFailedError(
            f"{pragma_name} reported failure counts (busy={busy}, "
            f"log={log_frames}, checkpointed={checkpointed_frames})."
        )
    if checkpointed_frames != log_frames:
        raise CheckpointFailedError(
            f"{pragma_name} was incomplete (busy={busy}, log={log_frames}, "
            f"checkpointed={checkpointed_frames})."
        )
    return busy, log_frames, checkpointed_frames


def execute_wal_checkpoint_truncate(connection: sqlite3.Connection) -> CheckpointResult:
    """
    Execute `PRAGMA wal_checkpoint(RESTART)` followed by `PRAGMA wal_checkpoint(TRUNCATE)`
    and strictly inspect returned `(busy, log, checkpointed)` tuples.
    """
    try:
        restart_row = connection.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()
    except sqlite3.DatabaseError as exc:
        raise CheckpointFailedError(f"PRAGMA wal_checkpoint(RESTART) raised SQLite error: {exc}") from exc

    busy, log_frames, checkpointed_frames = _validate_checkpoint_row(
        "PRAGMA wal_checkpoint(RESTART)",
        restart_row,
    )

    try:
        truncate_row = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.DatabaseError as exc:
        raise CheckpointFailedError(f"PRAGMA wal_checkpoint(TRUNCATE) raised SQLite error: {exc}") from exc

    t_busy, t_log, t_checkpointed = _validate_checkpoint_row(
        "PRAGMA wal_checkpoint(TRUNCATE)",
        truncate_row,
    )

    return CheckpointResult(
        busy=busy,
        log_frames=log_frames,
        checkpointed_frames=checkpointed_frames,
        truncate_busy=t_busy,
        truncate_log_frames=t_log,
        truncate_checkpointed_frames=t_checkpointed,
    )


def _validate_data_dir_pairing(clean_db: Path, clean_conv: Path) -> None:
    if os.path.normcase(str(clean_conv.parent)) != os.path.normcase(str(clean_db.parent)):
        raise RecoverySafetyError(
            f"Target registry database '{clean_db}' and conversations database '{clean_conv}' "
            "must reside in the same validated data directory."
        )


def _determine_option_b_wal_mode(wal_path: Path, wal_spec: str) -> str:
    if wal_spec == SIDECAR_ABSENT:
        return "absent_wal"
    return "zero_byte_wal" if wal_path.stat().st_size == 0 else "populated_wal"


def recover_registry_option_b(
    *,
    db_path: Path | str,
    expected_hashes: ExpectedIncidentHashes,
    conversations_db_path: Path | str,
    backup_dir: Path | str,
    use_instance_lock: bool = True,
    allow_production_maintenance: bool = False,
    expected_filename: str | None = "model_registry.db",
    expected_user_version: int | None = 1,
    verify_registry_tables: bool = True,
    checkpoint_fn: Callable[[sqlite3.Connection], CheckpointResult] = execute_wal_checkpoint_truncate,
    fault_hook: Callable[[str], None] | None = None,
) -> OptionBRecoveryResult:
    """
    Controlled Option B recovery workflow: verify mandatory preconditions, backup archive,
    and incident hashes (including tri-state WAL/SHM & conversations.db), enforce absent
    conversations WAL/SHM, acquire `DataDirInstanceLock`, enforce `assert_no_incomplete_maintenance`
    under the held lock, persist a durable `.maintenance_rollback.json` marker in `OPTION_B_PENDING`
    prior to mutating SQLite, run & validate WAL checkpoints, close cleanly, generate redacted
    owner-readable logical summary, verify conversations untouched, and advance the marker to
    `OPTION_B_AWAITING_OWNER_REVIEW` so normal OpenModelHub startup stays blocked pending explicit
    owner finalization (`--mode finalize-option-b`) or authorized rollback (`--mode rollback`).
    """
    clean_db = validate_recovery_target(
        db_path,
        expected_filename=expected_filename,
        allow_production_maintenance=allow_production_maintenance,
    )
    clean_conv = validate_recovery_target(
        conversations_db_path,
        expected_filename="conversations.db",
        allow_production_maintenance=allow_production_maintenance,
    )
    _validate_data_dir_pairing(clean_db, clean_conv)
    data_dir = config.validate_storage_path(clean_db.parent, allow_memory=False, expect_dir=True)
    _assert_safe_directory_chain(data_dir, error_cls=RecoverySafetyError)
    assert_no_incomplete_maintenance(data_dir)

    pre_hash_map = _normalize_expected_hashes_map(expected_hashes)
    _assert_conversations_untouched_baseline(clean_conv, error_cls=RecoverySafetyError)

    observed_pre = _verify_expected_pre_hashes(
        clean_db,
        expected_hashes,
        conversations_db_path=clean_conv,
    )

    verify_backup_manifest(
        backup_dir,
        target_data_dir=data_dir,
        required_files=tuple(sorted(observed_pre.keys())),
        live_hashes_to_match=observed_pre,
    )
    clean_backup = config.validate_storage_path(backup_dir, allow_memory=False, expect_dir=True)
    archive_manifest_sha = compute_file_sha256(clean_backup / "MANIFEST.sha256")

    instance_lock: DataDirInstanceLock | None = None
    if use_instance_lock:
        instance_lock = DataDirInstanceLock(data_dir=data_dir).acquire()

    try:
        # Enforce maintenance-state guard under DataDirInstanceLock BEFORE opening SQLite
        assert_no_incomplete_maintenance(data_dir)
        _assert_conversations_untouched_baseline(clean_conv, error_cls=RecoverySafetyError)

        # Revalidate hashes and backup parity under the held instance lock before opening SQLite
        observed_under_lock = _verify_expected_pre_hashes(
            clean_db,
            expected_hashes,
            conversations_db_path=clean_conv,
        )
        if observed_under_lock != observed_pre:
            raise HashVerificationError("Target file hashes changed between initial verification and lock acquisition.")

        wal_path = Path(f"{clean_db}-wal")
        shm_path = Path(f"{clean_db}-shm")
        op_id = uuid.uuid4().hex[:16]
        created_ts = _utc_now_iso()
        pending_marker = MaintenanceMarker(
            schema_version=MAINTENANCE_MARKER_SCHEMA_VERSION,
            operation_id=op_id,
            operation_type=OPTION_B_OPERATION_TYPE,
            state=OPTION_B_PENDING,
            data_dir=os.path.normcase(os.path.abspath(str(data_dir))),
            archive_dir=os.path.abspath(str(clean_backup)),
            archive_manifest_sha256=archive_manifest_sha,
            stage_dir_name=f".option_b_stage.{op_id}",
            quarantine_dir_name=f".option_b_quarantine.{op_id}",
            expected_target_hashes=dict(pre_hash_map),
            expected_pre_incident_hashes=dict(pre_hash_map),
            conversations_action="preserve_unchanged",
            wal_mode_expected=_determine_option_b_wal_mode(wal_path, pre_hash_map["model_registry.db-wal"]),
            verification_started=False,
            expected_logical_digest_sha256=None,
            expected_table_counts=None,
            created_at_utc=created_ts,
            updated_at_utc=created_ts,
            notes=("OPTION_B_PENDING persisted prior to opening SQLite",),
        )
        write_maintenance_marker_atomic(data_dir, pending_marker)
        if fault_hook is not None:
            fault_hook("after_option_b_marker_before_sqlite")

        try:
            connection = sqlite3.connect(
                clean_db.resolve().as_uri(),
                uri=True,
                timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0,
                isolation_level=None,
            )
        except sqlite3.DatabaseError as exc:
            raise CheckpointFailedError(f"Failed to open SQLite database '{clean_db}': {exc}") from exc

        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")

            # 1. Capture pre-checkpoint logical fingerprint without retaining an active read transaction
            if verify_registry_tables:
                try:
                    _fetchone_closed(connection, "PRAGMA query_only = ON")
                    pre_counts, pre_checkpoint_digest = capture_logical_registry_snapshot(connection)
                except sqlite3.DatabaseError as exc:
                    raise IntegrityVerificationError(
                        f"Pre-checkpoint SQLite fingerprint collection failed: {exc}"
                    ) from exc
                finally:
                    try:
                        _fetchone_closed(connection, "PRAGMA query_only = OFF")
                    except sqlite3.DatabaseError:
                        pass
                if connection.in_transaction:
                    try:
                        connection.rollback()
                    except sqlite3.DatabaseError:
                        pass
                    if connection.in_transaction:
                        raise IntegrityVerificationError(
                            "Active transaction remained open after pre-checkpoint fingerprint collection."
                        )
            else:
                pre_counts = {}
                pre_checkpoint_digest = hashlib.sha256(b"{}").hexdigest().upper()

            # 2. Execute existing RESTART + TRUNCATE checkpoint sequence
            checkpoint = checkpoint_fn(connection)
            if fault_hook is not None:
                fault_hook("after_option_b_checkpoint_before_verify")

            # 3. Verify post-checkpoint structural integrity and compare logical fingerprint against pre-checkpoint
            integrity = inspect_sqlite_integrity(
                connection,
                expected_user_version=expected_user_version,
                verify_registry_tables=verify_registry_tables,
            )
            if verify_registry_tables and (
                integrity.logical_digest_sha256 != pre_checkpoint_digest
                or integrity.table_counts != pre_counts
            ):
                raise IntegrityVerificationError(
                    "Post-checkpoint logical registry fingerprint diverged from pre-checkpoint state: "
                    f"pre={pre_checkpoint_digest}, post={integrity.logical_digest_sha256}."
                )
        finally:
            connection.close()

        wal_exists_after = _assert_safe_sidecar_if_present(wal_path)
        shm_exists_after = _assert_safe_sidecar_if_present(shm_path)
        wal_size_after = wal_path.stat().st_size if wal_exists_after else 0
        shm_size_after = shm_path.stat().st_size if shm_exists_after else 0

        if wal_size_after != 0:
            raise CheckpointFailedError(
                f"WAL file '{wal_path}' remains non-empty ({wal_size_after} bytes) after cleanup."
            )

        post_db_sha256 = compute_file_sha256(clean_db)
        write_ver, read_ver = _inspect_wal_header_versions(clean_db)
        if integrity.journal_mode == "wal" and (write_ver != 2 or read_ver != 2):
            raise IntegrityVerificationError(
                f"Expected WAL format header (2, 2) after checkpoint, observed ({write_ver}, {read_ver})."
            )

        owner_summary = build_owner_logical_summary(
            clean_db,
            authoritative_integrity=integrity,
            resulting_db_sha256=post_db_sha256,
            expected_pre_checkpoint_digest=pre_checkpoint_digest,
        )

        expected_conv_sha = _normalize_sha256(
            expected_hashes.conversations_sha256,
            field_name="conversations.db SHA-256",
        )
        conv_after = _assert_conversations_untouched_baseline(clean_conv, error_cls=RecoverySafetyError)
        if conv_after != expected_conv_sha:
            raise HashVerificationError(
                f"Conversations database hash changed unexpectedly during recovery: {conv_after}"
            )

        if fault_hook is not None:
            fault_hook("after_option_b_verify_before_review_marker")

        post_wal_sha = compute_file_sha256(wal_path) if wal_exists_after else SIDECAR_ABSENT
        post_shm_sha = compute_file_sha256(shm_path) if shm_exists_after else SIDECAR_ABSENT
        post_hash_map = {
            "model_registry.db": post_db_sha256,
            "model_registry.db-wal": post_wal_sha,
            "model_registry.db-shm": post_shm_sha,
            "conversations.db": conv_after,
        }
        review_marker = MaintenanceMarker(
            schema_version=MAINTENANCE_MARKER_SCHEMA_VERSION,
            operation_id=op_id,
            operation_type=OPTION_B_OPERATION_TYPE,
            state=OPTION_B_AWAITING_OWNER_REVIEW,
            data_dir=pending_marker.data_dir,
            archive_dir=pending_marker.archive_dir,
            archive_manifest_sha256=pending_marker.archive_manifest_sha256,
            stage_dir_name=pending_marker.stage_dir_name,
            quarantine_dir_name=pending_marker.quarantine_dir_name,
            expected_target_hashes=post_hash_map,
            expected_pre_incident_hashes=pending_marker.expected_pre_incident_hashes,
            conversations_action="preserve_unchanged",
            wal_mode_expected=pending_marker.wal_mode_expected,
            verification_started=True,
            expected_logical_digest_sha256=integrity.logical_digest_sha256,
            expected_table_counts=dict(integrity.table_counts),
            created_at_utc=pending_marker.created_at_utc,
            updated_at_utc=_utc_now_iso(),
            notes=(
                "OPTION_B_PENDING persisted prior to opening SQLite",
                "OPTION_B_AWAITING_OWNER_REVIEW: checkpoint/integrity verified; awaiting explicit owner disposition",
            ),
        )
        write_maintenance_marker_atomic(data_dir, review_marker)

        return OptionBRecoveryResult(
            db_path=clean_db,
            pre_db_sha256=observed_pre[clean_db.name],
            post_db_sha256=post_db_sha256,
            pre_checkpoint_logical_digest_sha256=pre_checkpoint_digest,
            checkpoint=checkpoint,
            integrity=integrity,
            owner_summary=owner_summary,
            wal_exists_after=wal_exists_after,
            wal_size_after=wal_size_after,
            shm_exists_after=shm_exists_after,
            shm_size_after=shm_size_after,
            conversations_unchanged=True,
            backup_verified=True,
            lock_used=use_instance_lock,
            operation_id=op_id,
            maintenance_marker_state=OPTION_B_AWAITING_OWNER_REVIEW,
            marker_retained_for_owner_review=True,
        )
    finally:
        if instance_lock is not None:
            try:
                instance_lock.release()
            except Exception:
                # Never mask a primary recovery exception during cleanup
                if sys.exc_info()[0] is None:
                    raise


def restore_registry_option_a(
    *,
    db_path: Path | str,
    verified_original_backup_file: Path | str,
    expected_original_sha256: str,
    expected_incident_hashes: ExpectedIncidentHashes,
    preservation_backup_dir: Path | str,
    conversations_db_path: Path | str,
    use_instance_lock: bool = True,
    allow_production_maintenance: bool = False,
    expected_filename: str | None = "model_registry.db",
    expected_user_version: int | None = 1,
    verify_registry_tables: bool = True,
) -> OptionARestoreResult:
    """
    Controlled Option A restoration workflow: applicable ONLY when an authentic pre-incident
    backup file matching `expected_original_sha256` exists alongside a verified preservation
    archive of current incident state AND zero WAL/SHM sidecars remain on disk to mix states.

    Fail-closed maintenance-marker enforcement (`assert_no_incomplete_maintenance`) runs before
    entering mutation and again while holding `DataDirInstanceLock` prior to staging, replacing,
    or opening SQLite.
    """
    clean_db = validate_recovery_target(
        db_path,
        expected_filename=expected_filename,
        allow_production_maintenance=allow_production_maintenance,
    )
    clean_conv = validate_recovery_target(
        conversations_db_path,
        expected_filename="conversations.db",
        allow_production_maintenance=allow_production_maintenance,
    )
    _validate_data_dir_pairing(clean_db, clean_conv)
    _assert_safe_directory_chain(clean_db.parent, error_cls=RecoverySafetyError)
    assert_no_incomplete_maintenance(clean_db.parent)

    if verified_original_backup_file is None:
        raise RecoverySafetyError("Original backup file path must be specified explicitly.")
    clean_source = config.validate_storage_path(
        verified_original_backup_file,
        allow_memory=False,
        expect_dir=False,
    )
    _verify_restrictive_backup_permissions(clean_source, is_dir=False)

    expected_orig = _normalize_sha256(expected_original_sha256, field_name="original backup SHA-256")
    actual_orig = compute_file_sha256(clean_source)
    if actual_orig != expected_orig:
        raise HashVerificationError(
            f"Candidate original backup '{clean_source}' SHA-256 ({actual_orig}) does not match "
            f"required baseline ({expected_orig})."
        )

    observed_pre = _verify_expected_pre_hashes(
        clean_db,
        expected_incident_hashes,
        conversations_db_path=clean_conv,
    )
    verify_backup_manifest(
        preservation_backup_dir,
        target_data_dir=clean_db.parent,
        required_files=tuple(sorted(observed_pre.keys())),
        live_hashes_to_match=observed_pre,
    )

    wal_path = Path(f"{clean_db}-wal")
    shm_path = Path(f"{clean_db}-shm")
    if _assert_safe_sidecar_if_present(wal_path):
        raise RecoverySafetyError(
            f"Incompatible WAL sidecar exists at '{wal_path}'; refusing Option A replace "
            "rather than mixing sidecars from different database states or unlinking sidecars."
        )
    if _assert_safe_sidecar_if_present(shm_path):
        raise RecoverySafetyError(
            f"Incompatible SHM sidecar exists at '{shm_path}'; refusing Option A replace "
            "rather than mixing sidecars from different database states or unlinking sidecars."
        )

    ro_src = sqlite3.connect(_sqlite_immutable_ro_uri(clean_source), uri=True)
    ro_src.row_factory = sqlite3.Row
    try:
        src_integrity = inspect_sqlite_integrity(
            ro_src,
            expected_user_version=expected_user_version,
            verify_registry_tables=verify_registry_tables,
        )
    finally:
        ro_src.close()

    instance_lock: DataDirInstanceLock | None = None
    if use_instance_lock:
        instance_lock = DataDirInstanceLock(data_dir=clean_db.parent).acquire()

    temp_stage = clean_db.parent / f".{clean_db.name}.restore_tmp.{uuid.uuid4().hex}"
    try:
        # Enforce maintenance-state guard under DataDirInstanceLock BEFORE staging, replacing, or opening SQLite
        assert_no_incomplete_maintenance(clean_db.parent)
        _verify_expected_pre_hashes(
            clean_db,
            expected_incident_hashes,
            conversations_db_path=clean_conv,
        )
        if _assert_safe_sidecar_if_present(wal_path) or _assert_safe_sidecar_if_present(shm_path):
            raise RecoverySafetyError("Sidecar appeared prior to Option A replacement; aborting.")

        shutil.copyfile(clean_source, temp_stage)
        with open(temp_stage, "r+b") as tf:
            tf.flush()
            os.fsync(tf.fileno())
        if compute_file_sha256(temp_stage) != expected_orig:
            raise HashVerificationError("Staged restore file SHA-256 verification failed before replace.")
        os.replace(temp_stage, clean_db)

        post_hash = compute_file_sha256(clean_db)
        if post_hash != expected_orig:
            raise HashVerificationError("Restored database SHA-256 verification failed after replace.")

        ro_post = sqlite3.connect(_sqlite_immutable_ro_uri(clean_db), uri=True)
        ro_post.row_factory = sqlite3.Row
        try:
            post_integrity = inspect_sqlite_integrity(
                ro_post,
                expected_user_version=expected_user_version,
                verify_registry_tables=verify_registry_tables,
            )
        finally:
            ro_post.close()

        owner_summary = build_owner_logical_summary(
            clean_db,
            authoritative_integrity=post_integrity,
            resulting_db_sha256=post_hash,
        )

        expected_conv_sha = _normalize_sha256(
            expected_incident_hashes.conversations_sha256,
            field_name="conversations.db SHA-256",
        )
        if compute_file_sha256(clean_conv) != expected_conv_sha:
            raise HashVerificationError("Conversations database changed unexpectedly during restore.")

        return OptionARestoreResult(
            db_path=clean_db,
            restored_from=clean_source,
            pre_db_sha256=observed_pre[clean_db.name],
            post_db_sha256=post_hash,
            integrity=post_integrity,
            owner_summary=owner_summary,
            conversations_unchanged=True,
            backup_verified=True,
            lock_used=use_instance_lock,
        )
    finally:
        if temp_stage.exists():
            try:
                temp_stage.unlink()
            except OSError:
                pass
        if instance_lock is not None:
            try:
                instance_lock.release()
            except Exception:
                if sys.exc_info()[0] is None:
                    raise


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _snapshot_file_state(path: Path) -> tuple[bool, int, str | None]:
    """Return `(exists, size_bytes, sha256_or_none)` after validating non-link regular file safety."""
    exists = _assert_safe_sidecar_if_present(path)
    if not exists:
        return False, 0, None
    return True, path.stat().st_size, compute_file_sha256(path)


def _assert_no_external_file_handles(
    paths: list[Path],
    *,
    require_posix_tools: bool = False,
    _os_name: str | None = None,
) -> bool:
    """
    Probe target database/sidecar files for competing active OS handles without
    modifying file bytes or timestamps. Returns True when an OS probe ran, or False
    when non-production POSIX fallback found neither `lsof` nor `fuser`.

    Security & Platform Limitations:
    - Windows (`os.name == "nt"`): Opens each existing file with `CreateFileW` and
      `dwShareMode = 0` to detect any active OS read/write/SQLite handle at probe time,
      then closes the temporary probe handle before file replacement.
    - POSIX (`os.name != "nt"`): Queries `lsof` or `fuser` when available; refuses
      production maintenance cleanly if neither tool is installed so exclusive access
      is never assumed silently. Even where installed, `lsof`/`fuser` may require
      matching UID permissions or elevated privileges to observe processes owned by
      other users.
    - General TOCTOU boundary: Point-in-time handle probing cannot prevent an external
      non-OpenModelHub tool with sufficient OS privileges from opening files after the
      probe completes; concurrent OpenModelHub launches remain excluded across the
      entire operation by `DataDirInstanceLock`. Does not terminate external processes.
    """
    existing = [p for p in paths if _assert_safe_sidecar_if_present(p)]
    if not existing:
        return True

    effective_os = os.name if _os_name is None else _os_name
    if effective_os == "nt":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel32.CreateFileW
        create_file.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
        ]
        create_file.restype = wintypes.HANDLE
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        invalid_handle = ctypes.c_void_p(-1).value
        generic_read = 0x80000000
        open_existing = 3
        file_attribute_normal = 0x80

        for path in existing:
            handle = create_file(
                str(path),
                generic_read,
                0,  # Zero sharing detects any open OS read/write/SQLite handle
                None,
                open_existing,
                file_attribute_normal,
                None,
            )
            if handle == invalid_handle or handle is None:
                err = ctypes.get_last_error()
                if err in (32, 33):
                    raise ExternalProcessContentionError(
                        f"Refusing rollback: external OS handle holds '{path.name}' open (winerror={err})."
                    )
                raise RecoverySafetyError(
                    f"Unable to verify external handle exclusion on '{path.name}' (winerror={err})."
                )
            close_handle(handle)
        return True

    for tool in ("lsof", "fuser"):
        resolved = shutil.which(tool)
        if not resolved:
            continue
        for p in existing:
            cmd = [resolved, str(p)] if tool == "fuser" else [resolved, "-F", "p", str(p)]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                raise ExternalProcessContentionError(
                    f"Refusing rollback: external process holds '{p.name}' open."
                )
            if proc.returncode not in (0, 1):
                raise RecoverySafetyError(
                    f"External handle check via '{tool}' failed for '{p.name}' "
                    f"(exit={proc.returncode}, stderr={proc.stderr.strip()!r})."
                )
        return True

    if require_posix_tools:
        raise RecoverySafetyError(
            "Refusing production rollback on POSIX: neither 'lsof' nor 'fuser' is available "
            "to verify absence of competing external process file handles."
        )
    return False


def _ensure_restricted_subdir(subdir: Path) -> None:
    """Create or validate a staging/quarantine directory with restrictive owner-only ACLs."""
    parent_real = Path(os.path.normcase(os.path.realpath(subdir.parent)))
    if subdir.exists() or os.path.islink(subdir):
        _assert_safe_directory_chain(subdir, error_cls=RecoverySafetyError)
    else:
        subdir.mkdir(mode=0o700, exist_ok=True)
        _assert_safe_directory_chain(subdir, error_cls=RecoverySafetyError)

    child_real = Path(os.path.normcase(os.path.realpath(subdir)))
    if not child_real.is_relative_to(parent_real):
        raise RecoverySafetyError(f"Subdirectory '{subdir}' escapes data directory.")

    if os.name == "nt":
        _, sid = _get_windows_user_identity()
        proc = subprocess.run(
            ["icacls", str(subdir), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RecoverySafetyError(
                f"Failed setting owner-only Windows ACL on '{subdir.name}': {proc.stderr.strip()}"
            )
    else:
        os.chmod(subdir, 0o700)
    _verify_restrictive_backup_permissions(subdir, is_dir=True)


def _remove_file_if_present_safe(path: Path) -> bool:
    if not _assert_safe_sidecar_if_present(path):
        return False
    path.unlink()
    _fsync_dir_best_effort(path.parent)
    return True


def _copy_and_fsync_verified(
    src: Path,
    dst: Path,
    *,
    expected_sha256: str,
    apply_acl: bool = True,
    verify_acl: bool = True,
    fault_hook: Callable[[str], None] | None = None,
    fault_point_mid_copy: str | None = None,
) -> str:
    """
    Copy `src` to `dst` via exclusive temp file -> owner ACL -> chunked SHA-256 ->
    `flush()` + `os.fsync()` -> digest check -> single-file `os.replace()`.
    """
    _assert_regular_existing_file(src, error_cls=RecoverySafetyError)
    if _assert_safe_sidecar_if_present(dst):
        _assert_regular_existing_file(dst, error_cls=RecoverySafetyError)

    temp_path = dst.parent / f".{dst.name}.stage_tmp.{uuid.uuid4().hex}"
    fd: int | None = None
    try:
        fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        fd = None
        if apply_acl:
            _apply_restrictive_file_acl(temp_path)

        h = hashlib.sha256()
        copied_bytes = 0
        with open(src, "rb") as src_f, open(temp_path, "wb") as tmp_f:
            while True:
                chunk = src_f.read(65536)
                if not chunk:
                    break
                tmp_f.write(chunk)
                h.update(chunk)
                copied_bytes += len(chunk)
                if fault_hook is not None and fault_point_mid_copy is not None and copied_bytes > 0:
                    tmp_f.flush()
                    fault_hook(fault_point_mid_copy)
                    fault_point_mid_copy = None  # Trigger once cleanly if hook didn't raise
            tmp_f.flush()
            os.fsync(tmp_f.fileno())

        if fault_hook is not None and fault_point_mid_copy is not None:
            fault_hook(fault_point_mid_copy)

        actual_digest = h.hexdigest().upper()
        if actual_digest != expected_sha256:
            raise HashVerificationError(
                f"Staged/copied file hash mismatch for '{dst.name}': "
                f"expected={expected_sha256}, actual={actual_digest}."
            )

        os.replace(temp_path, dst)
        _fsync_dir_best_effort(dst.parent)
        if verify_acl:
            _verify_restrictive_file_acl(dst)

        final_digest = compute_file_sha256(dst)
        if final_digest != expected_sha256:
            raise HashVerificationError(
                f"Post-replace hash mismatch for '{dst.name}': "
                f"expected={expected_sha256}, actual={final_digest}."
            )
        return final_digest
    except Exception:
        try:
            _remove_file_if_present_safe(temp_path)
        except Exception:
            pass
        raise
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def verify_rollback_archive_manifest(
    archive_dir: Path | str,
    *,
    target_data_dir: Path,
    expected_manifest_sha256: str | None = None,
    expected_archive_hashes: ExpectedIncidentHashes | None = None,
    require_expected_manifest: bool = True,
) -> tuple[Path, str, dict[str, Path], dict[str, str]]:
    """
    Read-only validation of an external incident/backup archive for crash-safe rollback.
    Does not mutate any archive file or manifest and does not require live files to match.
    """
    clean_archive = config.validate_storage_path(archive_dir, allow_memory=False, expect_dir=True)
    _assert_safe_directory_chain(clean_archive, error_cls=BackupVerificationError)
    _verify_restrictive_backup_permissions(clean_archive, is_dir=True)

    archive_real = Path(os.path.normcase(os.path.realpath(clean_archive)))
    target_real = Path(os.path.normcase(os.path.realpath(target_data_dir)))
    repo_real = Path(os.path.normcase(os.path.realpath(REPO_ROOT)))
    if archive_real == target_real or archive_real.is_relative_to(target_real):
        raise BackupVerificationError(
            f"Archive directory '{clean_archive}' must reside outside target data directory '{target_data_dir}'."
        )
    if archive_real == repo_real or archive_real.is_relative_to(repo_real):
        raise BackupVerificationError(
            f"Archive directory '{clean_archive}' must reside outside repository '{REPO_ROOT}'."
        )

    manifest_path = clean_archive / "MANIFEST.sha256"
    config.validate_storage_path(manifest_path, allow_memory=False, expect_dir=False)
    _verify_restrictive_backup_permissions(manifest_path, is_dir=False)
    actual_manifest_sha = compute_file_sha256(manifest_path)

    if expected_manifest_sha256 is not None:
        normalized_manifest = _normalize_sha256(
            expected_manifest_sha256,
            field_name="expected archive MANIFEST.sha256",
        )
        if actual_manifest_sha != normalized_manifest:
            raise BackupVerificationError(
                f"Archive manifest SHA-256 mismatch: expected={normalized_manifest}, actual={actual_manifest_sha}."
            )
    elif require_expected_manifest:
        raise RecoverySafetyError(
            "Expected archive MANIFEST.sha256 digest must be supplied explicitly "
            "(refusing unpinned archive verification)."
        )

    manifest_hashes: dict[str, str] = {}
    for raw_line in manifest_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "  " not in line:
            raise BackupVerificationError(f"Malformed manifest entry in '{manifest_path}': {line!r}")
        digest_part, rel_part = line.split("  ", 1)
        rel_clean = _parse_safe_manifest_relpath(rel_part, manifest_path)
        if rel_clean in manifest_hashes:
            raise BackupVerificationError(f"Duplicate manifest entry '{rel_clean}' rejected.")
        manifest_hashes[rel_clean] = _normalize_sha256(digest_part, field_name="manifest SHA-256")

    if not manifest_hashes:
        raise BackupVerificationError(f"Archive manifest '{manifest_path}' is empty.")

    allowed_names = ("model_registry.db", "conversations.db", "model_registry.db-wal", "model_registry.db-shm")
    manifest_keys = set(manifest_hashes.keys())
    if all(k.startswith("files/") for k in manifest_keys):
        prefix = "files/"
        logical_names = {k[len("files/") :] for k in manifest_keys}
    elif not any(k.startswith("files/") for k in manifest_keys):
        prefix = ""
        logical_names = set(manifest_keys)
    else:
        raise BackupVerificationError(f"Mixed manifest layout in '{manifest_path}': {sorted(manifest_keys)!r}")

    unexpected = sorted(logical_names - set(allowed_names))
    if unexpected:
        raise BackupVerificationError(
            f"Unexpected entries in rollback manifest '{manifest_path}': {', '.join(unexpected)}"
        )
    for mandatory in ("model_registry.db", "conversations.db"):
        if mandatory not in logical_names:
            raise BackupVerificationError(f"Archive manifest missing mandatory file '{mandatory}'.")

    file_map: dict[str, Path] = {}
    verified_hashes: dict[str, str] = {
        "model_registry.db-wal": SIDECAR_ABSENT,
        "model_registry.db-shm": SIDECAR_ABSENT,
    }
    for name in sorted(logical_names):
        rel_key = f"{prefix}{name}"
        candidate = clean_archive / rel_key
        config.validate_storage_path(candidate, allow_memory=False, expect_dir=False)
        cand_real = Path(os.path.normcase(os.path.realpath(candidate)))
        if cand_real == archive_real or not cand_real.is_relative_to(archive_real):
            raise BackupVerificationError(f"Archive path '{candidate}' escapes '{clean_archive}'.")
        _verify_restrictive_backup_permissions(candidate, is_dir=False)
        actual_file_sha = compute_file_sha256(candidate)
        if actual_file_sha != manifest_hashes[rel_key]:
            raise BackupVerificationError(
                f"Archive file '{rel_key}' hash mismatch: actual={actual_file_sha}, "
                f"manifest={manifest_hashes[rel_key]}."
            )
        file_map[name] = candidate
        verified_hashes[name] = actual_file_sha

    if expected_archive_hashes is not None:
        exp_db = _normalize_sha256(expected_archive_hashes.db_sha256, field_name="archive model_registry.db SHA-256")
        if verified_hashes["model_registry.db"] != exp_db:
            raise BackupVerificationError(
                f"Archive model_registry.db hash mismatch: expected={exp_db}, "
                f"actual={verified_hashes['model_registry.db']}."
            )
        exp_conv = _normalize_sha256(
            expected_archive_hashes.conversations_sha256,
            field_name="archive conversations.db SHA-256",
        )
        if verified_hashes["conversations.db"] != exp_conv:
            raise BackupVerificationError(
                f"Archive conversations.db hash mismatch: expected={exp_conv}, "
                f"actual={verified_hashes['conversations.db']}."
            )
        exp_wal = _normalize_sidecar_expectation(expected_archive_hashes.wal_sha256, label="archive WAL")
        if verified_hashes["model_registry.db-wal"] != exp_wal:
            raise BackupVerificationError(
                f"Archive model_registry.db-wal mismatch: expected={exp_wal}, "
                f"actual={verified_hashes['model_registry.db-wal']}."
            )
        exp_shm = _normalize_sidecar_expectation(expected_archive_hashes.shm_sha256, label="archive SHM")
        if verified_hashes["model_registry.db-shm"] != exp_shm:
            raise BackupVerificationError(
                f"Archive model_registry.db-shm mismatch: expected={exp_shm}, "
                f"actual={verified_hashes['model_registry.db-shm']}."
            )

    return clean_archive, actual_manifest_sha, file_map, verified_hashes


def _verify_wal_pair_isolated_reference(
    stage_dir: Path,
    *,
    expected_db_sha256: str,
    expected_wal_sha256: str,
    expected_user_version: int | None,
    verify_registry_tables: bool,
) -> tuple[dict[str, int], str]:
    """
    Run WAL-aware SQLite verification on an isolated copy inside `stage_dir/_ref_verify`
    without modifying external archive files or primary staged payloads.
    """
    ref_dir = stage_dir / "_ref_verify"
    if ref_dir.exists():
        shutil.rmtree(ref_dir)
    _ensure_restricted_subdir(ref_dir)
    try:
        ref_db = ref_dir / "model_registry.db"
        _copy_and_fsync_verified(
            stage_dir / "model_registry.db",
            ref_db,
            expected_sha256=expected_db_sha256,
            apply_acl=False,
            verify_acl=False,
        )
        if expected_wal_sha256 != SIDECAR_ABSENT:
            ref_wal = ref_dir / "model_registry.db-wal"
            _copy_and_fsync_verified(
                stage_dir / "model_registry.db-wal",
                ref_wal,
                expected_sha256=expected_wal_sha256,
                apply_acl=False,
                verify_acl=False,
            )

        conn = sqlite3.connect(
            ref_db.resolve().as_uri(),
            uri=True,
            timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        try:
            _fetchone_closed(conn, "PRAGMA foreign_keys = ON")
            _fetchone_closed(conn, f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
            _fetchone_closed(conn, "PRAGMA query_only = ON")
            rep = inspect_sqlite_integrity(
                conn,
                expected_user_version=expected_user_version,
                verify_registry_tables=verify_registry_tables,
            )
            return dict(rep.table_counts), rep.logical_digest_sha256
        finally:
            try:
                _fetchone_closed(conn, "PRAGMA query_only = OFF")
            except sqlite3.DatabaseError:
                pass
            conn.close()
    finally:
        if ref_dir.exists():
            shutil.rmtree(ref_dir, ignore_errors=True)


def _run_wal_aware_live_integrity(
    db_path: Path,
    *,
    expected_user_version: int | None,
    verify_registry_tables: bool,
) -> tuple[IntegrityReport, int, str]:
    """
    Verify a restored database + any paired WAL using standard WAL-aware SQLite inspection
    (not `?immutable=1` alone) under held instance lock, closing cursors and connection
    cleanly and ensuring no uncheckpointed WAL frames remain before immutable summary checks.
    """
    conn = sqlite3.connect(
        db_path.resolve().as_uri(),
        uri=True,
        timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    wal_path = Path(f"{db_path}-wal")
    try:
        _fetchone_closed(conn, "PRAGMA foreign_keys = ON")
        _fetchone_closed(conn, f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        _fetchone_closed(conn, "PRAGMA query_only = ON")
        report = inspect_sqlite_integrity(
            conn,
            expected_user_version=expected_user_version,
            verify_registry_tables=verify_registry_tables,
        )
        _fetchone_closed(conn, "PRAGMA query_only = OFF")
        # If non-empty WAL frames exist, execute clean RESTART+TRUNCATE checkpoint cleanly
        if _assert_safe_sidecar_if_present(wal_path) and wal_path.stat().st_size > 0 and report.journal_mode == "wal":
            execute_wal_checkpoint_truncate(conn)
            post_cp = inspect_sqlite_integrity(
                conn,
                expected_user_version=expected_user_version,
                verify_registry_tables=verify_registry_tables,
            )
            if post_cp.logical_digest_sha256 != report.logical_digest_sha256:
                raise IntegrityVerificationError(
                    "Post-WAL-checkpoint logical digest diverged during live rollback verification."
                )
            report = post_cp
    except sqlite3.DatabaseError as exc:
        raise IntegrityVerificationError(f"Live SQLite WAL-aware verification failed: {exc}") from exc
    finally:
        conn.close()

    wal_after_size = wal_path.stat().st_size if _assert_safe_sidecar_if_present(wal_path) else 0
    if wal_after_size != 0:
        raise CheckpointFailedError(f"Restored database WAL remains non-empty ({wal_after_size} bytes) after close.")
    post_db_sha = compute_file_sha256(db_path)
    return report, wal_after_size, post_db_sha


def _assert_conversations_untouched_baseline(
    conv_path: Path,
    *,
    error_cls: type[RecoveryError] = RecoverySafetyError,
) -> str:
    """
    Fail closed unless `conversations.db` is a regular non-link file and both
    `conversations.db-wal` and `conversations.db-shm` are absent from disk.
    """
    _assert_regular_existing_file(conv_path, error_cls=error_cls)
    conv_wal = Path(f"{conv_path}-wal")
    conv_shm = Path(f"{conv_path}-shm")
    if _assert_safe_sidecar_if_present(conv_wal):
        raise error_cls(
            f"Refusing rollback: unexpected '{conv_wal.name}' sidecar exists on disk; "
            "conversations database must remain clean without WAL/SHM sidecars."
        )
    if _assert_safe_sidecar_if_present(conv_shm):
        raise error_cls(
            f"Refusing rollback: unexpected '{conv_shm.name}' sidecar exists on disk; "
            "conversations database must remain clean without WAL/SHM sidecars."
        )
    return compute_file_sha256(conv_path)


def _verify_conversations_integrity_ro(conv_path: Path) -> None:
    """
    Verify conversations.db structural and foreign-key integrity without mutating
    `conv_path` or creating live `-wal`/`-shm` sidecars, and without using SQLite
    `immutable=1` (failing closed whenever live `-wal`/`-shm` exist on disk).
    """
    pre_sha = _assert_conversations_untouched_baseline(
        conv_path,
        error_cls=IntegrityVerificationError,
    )
    with tempfile.TemporaryDirectory(prefix="omh_conv_verify_") as tmp_root:
        tmp_dir = Path(tmp_root)
        _ensure_restricted_subdir(tmp_dir)
        tmp_conv = tmp_dir / conv_path.name
        _copy_and_fsync_verified(
            conv_path,
            tmp_conv,
            expected_sha256=pre_sha,
            apply_acl=True,
            verify_acl=False,
        )
        # Inspect copied DB via standard read-only SQLite URI (no `immutable=1`) inside isolated temp dir
        ro_uri = f"{tmp_conv.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(ro_uri, uri=True, timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0)
        try:
            _fetchone_closed(conn, f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
            _fetchone_closed(conn, "PRAGMA query_only = ON")
            _fetchone_closed(conn, "PRAGMA foreign_keys = ON")
            quick_rows = [str(r[0]) for r in _fetchall_closed(conn, "PRAGMA quick_check")]
            if quick_rows != ["ok"]:
                raise IntegrityVerificationError(
                    f"conversations.db PRAGMA quick_check failed: {quick_rows!r}"
                )
            integ_rows = [str(r[0]) for r in _fetchall_closed(conn, "PRAGMA integrity_check")]
            if integ_rows != ["ok"]:
                raise IntegrityVerificationError(
                    f"conversations.db PRAGMA integrity_check failed: {integ_rows!r}"
                )
            fk_rows = _fetchall_closed(conn, "PRAGMA foreign_key_check")
            if fk_rows:
                raise IntegrityVerificationError(
                    f"conversations.db PRAGMA foreign_key_check reported {len(fk_rows)} violation(s)."
                )
        except sqlite3.DatabaseError as exc:
            raise IntegrityVerificationError(f"conversations.db SQLite inspection failed: {exc}") from exc
        finally:
            conn.close()

    post_sha = _assert_conversations_untouched_baseline(
        conv_path,
        error_cls=IntegrityVerificationError,
    )
    if post_sha != pre_sha:
        raise IntegrityVerificationError("conversations.db SHA-256 changed during verification.")


def _observe_live_data_hashes(clean_db: Path, clean_conv: Path) -> dict[str, str]:
    wal_path = Path(f"{clean_db}-wal")
    shm_path = Path(f"{clean_db}-shm")
    observed: dict[str, str] = {}
    if _assert_safe_sidecar_if_present(clean_db):
        observed["model_registry.db"] = compute_file_sha256(clean_db)
    else:
        observed["model_registry.db"] = SIDECAR_ABSENT
    observed["conversations.db"] = _assert_conversations_untouched_baseline(
        clean_conv,
        error_cls=RecoverySafetyError,
    )

    wal_exists, _, wal_sha = _snapshot_file_state(wal_path)
    shm_exists, _, shm_sha = _snapshot_file_state(shm_path)
    observed["model_registry.db-wal"] = wal_sha if wal_exists and wal_sha is not None else SIDECAR_ABSENT
    observed["model_registry.db-shm"] = shm_sha if shm_exists and shm_sha is not None else SIDECAR_ABSENT
    return observed


def _determine_wal_mode(archive_file_map: dict[str, Path], archive_hashes: dict[str, str]) -> str:
    wal_hash = archive_hashes["model_registry.db-wal"]
    if wal_hash == SIDECAR_ABSENT:
        return "absent_wal"
    wal_size = archive_file_map["model_registry.db-wal"].stat().st_size
    return "zero_byte_wal" if wal_size == 0 else "populated_wal"


def rollback_registry_crash_safe(
    *,
    db_path: Path | str,
    conversations_db_path: Path | str,
    archive_dir: Path | str,
    expected_manifest_sha256: str | None = None,
    expected_archive_hashes: ExpectedIncidentHashes | None = None,
    expected_live_hashes: ExpectedIncidentHashes | None = None,
    expected_operation_id: str | None = None,
    use_instance_lock: bool = True,
    allow_production_maintenance: bool = False,
    expected_filename: str | None = "model_registry.db",
    expected_user_version: int | None = 1,
    verify_registry_tables: bool = True,
    fault_hook: Callable[[str], None] | None = None,
) -> CrashSafeRollbackResult:
    """
    Crash-safe, marker-guarded, resumable registry rollback protocol (Phase 113S-4C2C..4C2F).

    Scope & Restrictions:
    - Strictly restricted to preserving existing `conversations.db` unchanged
      (`conversations_action == 'preserve_unchanged'`) with absent `-wal`/`-shm` sidecars;
      general-purpose `conversations.db` rollback/replacement remains unsupported until its
      separate DB/WAL/SHM lifecycle receives dedicated implementation and testing.
    - Requires explicit `expected_manifest_sha256` and explicit current live hashes
      (`expected_live_hashes`: `model_registry.db`, tri-state `-wal`/`-shm`, `conversations.db`)
      for fresh rollbacks, acquires `DataDirInstanceLock`, verifies external OS handle exclusion,
      persists durable `.maintenance_rollback.json`, reconciles marker phase against observed
      disk hashes, preserves external archive and quarantine immutably, and clears the marker
      only after WAL-aware SQLite verification succeeds.
    """
    if db_path is None:
        raise RecoverySafetyError("Target database path must be provided explicitly (no default fallback).")
    clean_db = config.validate_storage_path(db_path, allow_memory=False, expect_dir=False)
    if expected_filename is not None and clean_db.name != expected_filename:
        raise RecoverySafetyError(
            f"Unexpected target filename '{clean_db.name}'; expected '{expected_filename}'."
        )
    is_prod_db = config.is_path_in_production_data(clean_db)
    if is_prod_db and not allow_production_maintenance:
        raise RecoverySafetyError(
            f"Refusing production database target '{clean_db}' without explicit "
            "production maintenance authorization."
        )

    if conversations_db_path is None:
        raise RecoverySafetyError("Conversations database path must be provided explicitly.")
    clean_conv = config.validate_storage_path(conversations_db_path, allow_memory=False, expect_dir=False)
    if clean_conv.name != "conversations.db":
        raise RecoverySafetyError(f"Unexpected conversations filename '{clean_conv.name}'.")
    is_prod_conv = config.is_path_in_production_data(clean_conv)
    if is_prod_conv and not allow_production_maintenance:
        raise RecoverySafetyError(
            f"Refusing production conversations target '{clean_conv}' without explicit "
            "production maintenance authorization."
        )

    _validate_data_dir_pairing(clean_db, clean_conv)
    data_dir = config.validate_storage_path(clean_db.parent, allow_memory=False, expect_dir=True)
    _assert_safe_directory_chain(data_dir, error_cls=RecoverySafetyError)

    normalized_live_spec: dict[str, str] | None = None
    if expected_live_hashes is not None:
        normalized_live_spec = _normalize_expected_hashes_map(expected_live_hashes)

    # Validate archive & ACLs read-only up front (requires explicit expected_manifest_sha256)
    clean_archive, actual_manifest_sha, archive_file_map, archive_hashes = verify_rollback_archive_manifest(
        archive_dir,
        target_data_dir=data_dir,
        expected_manifest_sha256=expected_manifest_sha256,
        expected_archive_hashes=expected_archive_hashes,
        require_expected_manifest=True,
    )

    instance_lock: DataDirInstanceLock | None = None
    if use_instance_lock:
        instance_lock = DataDirInstanceLock(data_dir=data_dir).acquire()

    audit_trail: list[str] = []
    wal_path = Path(f"{clean_db}-wal")
    shm_path = Path(f"{clean_db}-shm")
    conv_wal_path = Path(f"{clean_conv}-wal")
    conv_shm_path = Path(f"{clean_conv}-shm")

    try:
        # Step 1: PRECHECK_AND_LOCK — reject any active external OS handles on live DB/sidecars
        handle_probe_ran = _assert_no_external_file_handles(
            [clean_db, clean_conv, wal_path, shm_path, conv_wal_path, conv_shm_path],
            require_posix_tools=(is_prod_db or is_prod_conv or allow_production_maintenance),
        )
        if handle_probe_ran:
            audit_trail.append("PRECHECK_AND_LOCK: external OS handle exclusion and archive manifest verified")
        else:
            audit_trail.append(
                "PRECHECK_AND_LOCK: non-production POSIX handle probe unavailable (no lsof/fuser); "
                "DataDirInstanceLock and archive manifest verified"
            )

        # Inspect existing marker strictly (fails closed on corrupt/symlink/mismatched marker)
        existing_marker = inspect_maintenance_marker(data_dir)
        resumed = existing_marker is not None
        recovered_from_state = existing_marker.state if existing_marker is not None else None

        if existing_marker is None:
            if expected_operation_id is not None:
                raise RecoverySafetyError(
                    "Cannot bind to expected_operation_id on fresh rollback: no active maintenance marker exists."
                )
            if normalized_live_spec is None or expected_live_hashes is None:
                raise RecoverySafetyError(
                    "Expected live file hashes (model_registry.db, WAL, SHM, conversations.db) "
                    "must be supplied explicitly for every fresh rollback operation."
                )

            # Fresh rollback run: require live DBs cleanly present, conversations clean without WAL/SHM
            _assert_regular_existing_file(clean_db, error_cls=RecoverySafetyError)
            _assert_conversations_untouched_baseline(clean_conv, error_cls=RecoverySafetyError)
            _verify_expected_pre_hashes(clean_db, expected_live_hashes, conversations_db_path=clean_conv)
            observed_live = _observe_live_data_hashes(clean_db, clean_conv)
            if observed_live != normalized_live_spec:
                raise HashVerificationError(
                    "Observed live database/sidecar hashes do not match explicitly expected live hashes."
                )

            if (
                observed_live["conversations.db"] != archive_hashes["conversations.db"]
                or normalized_live_spec["conversations.db"] != archive_hashes["conversations.db"]
            ):
                raise RecoverySafetyError(
                    "Refusing rollback: live conversations.db SHA-256 differs from archive conversations.db, "
                    "and general-purpose conversations.db replacement is unsupported in this milestone."
                )

            conversations_action = "preserve_unchanged"
            wal_mode_expected = _determine_wal_mode(archive_file_map, archive_hashes)
            op_id = uuid.uuid4().hex[:16]
            now_ts = _utc_now_iso()
            marker = MaintenanceMarker(
                schema_version=MAINTENANCE_MARKER_SCHEMA_VERSION,
                operation_id=op_id,
                operation_type=ROLLBACK_OPERATION_TYPE,
                state="MARKER_INIT",
                data_dir=os.path.normcase(os.path.abspath(str(data_dir))),
                archive_dir=os.path.abspath(str(clean_archive)),
                archive_manifest_sha256=actual_manifest_sha,
                stage_dir_name=f".rollback_stage.{op_id}",
                quarantine_dir_name=f".rollback_quarantine.{op_id}",
                expected_target_hashes=dict(archive_hashes),
                expected_pre_incident_hashes=dict(observed_live),
                conversations_action=conversations_action,
                wal_mode_expected=wal_mode_expected,
                verification_started=False,
                expected_logical_digest_sha256=None,
                expected_table_counts=None,
                created_at_utc=now_ts,
                updated_at_utc=now_ts,
                notes=("MARKER_INIT created prior to live filesystem mutations",),
            )
            if fault_hook is not None:
                fault_hook("before_marker_creation")
            marker = write_maintenance_marker_atomic(data_dir, marker)
            audit_trail.append(f"MARKER_INIT: operation_id={marker.operation_id}")
            if fault_hook is not None:
                fault_hook("after_marker_creation")
        elif existing_marker.operation_type == OPTION_B_OPERATION_TYPE:
            # Transition interrupted/unapproved Option B marker atomically into a crash-safe rollback
            if existing_marker.conversations_action not in SUPPORTED_CONVERSATIONS_ACTIONS:
                raise RecoverySafetyError(
                    f"Refusing rollback from Option B marker '{existing_marker.operation_id}' with unsupported "
                    f"conversations_action '{existing_marker.conversations_action}'."
                )
            if existing_marker.state not in OPTION_B_PERSISTED_STATES:
                raise AmbiguousRecoveryStateError(
                    f"Refusing rollback from invalid Option B marker state '{existing_marker.state}'."
                )
            if expected_operation_id is not None and existing_marker.operation_id != expected_operation_id:
                raise RecoverySafetyError(
                    f"Option B operation_id mismatch: marker={existing_marker.operation_id}, "
                    f"expected={expected_operation_id}."
                )
            if existing_marker.data_dir != os.path.normcase(os.path.abspath(str(data_dir))):
                raise AmbiguousRecoveryStateError(
                    f"Option B marker data_dir mismatch: marker={existing_marker.data_dir}, target={data_dir}."
                )
            marker_arch = os.path.normcase(os.path.realpath(existing_marker.archive_dir))
            cur_arch = os.path.normcase(os.path.realpath(clean_archive))
            if marker_arch != cur_arch:
                raise BackupVerificationError(
                    f"Rollback archive mismatch against Option B marker: "
                    f"marker='{existing_marker.archive_dir}', got='{clean_archive}'."
                )
            if existing_marker.archive_manifest_sha256 != actual_manifest_sha:
                raise BackupVerificationError(
                    f"Rollback archive manifest SHA-256 mismatch against Option B marker: "
                    f"marker={existing_marker.archive_manifest_sha256}, actual={actual_manifest_sha}."
                )
            if normalized_live_spec is None or expected_live_hashes is None:
                raise RecoverySafetyError(
                    "Expected current live file hashes (model_registry.db, WAL, SHM, conversations.db) "
                    "must be supplied explicitly to roll back an Option B maintenance state."
                )

            _assert_regular_existing_file(clean_db, error_cls=RecoverySafetyError)
            _assert_conversations_untouched_baseline(clean_conv, error_cls=RecoverySafetyError)
            _verify_expected_pre_hashes(clean_db, expected_live_hashes, conversations_db_path=clean_conv)
            observed_live = _observe_live_data_hashes(clean_db, clean_conv)
            if observed_live != normalized_live_spec:
                raise HashVerificationError(
                    "Observed live database/sidecar hashes do not match explicitly expected live hashes."
                )
            if (
                observed_live["conversations.db"] != archive_hashes["conversations.db"]
                or existing_marker.expected_pre_incident_hashes["conversations.db"]
                != archive_hashes["conversations.db"]
            ):
                raise RecoverySafetyError(
                    "Refusing rollback from Option B state: live or marker conversations.db diverges from archive."
                )

            new_op_id = uuid.uuid4().hex[:16]
            now_ts = _utc_now_iso()
            wal_mode_expected = _determine_wal_mode(archive_file_map, archive_hashes)
            transitioned = MaintenanceMarker(
                schema_version=MAINTENANCE_MARKER_SCHEMA_VERSION,
                operation_id=new_op_id,
                operation_type=ROLLBACK_OPERATION_TYPE,
                state="MARKER_INIT",
                data_dir=os.path.normcase(os.path.abspath(str(data_dir))),
                archive_dir=os.path.abspath(str(clean_archive)),
                archive_manifest_sha256=actual_manifest_sha,
                stage_dir_name=f".rollback_stage.{new_op_id}",
                quarantine_dir_name=f".rollback_quarantine.{new_op_id}",
                expected_target_hashes=dict(archive_hashes),
                expected_pre_incident_hashes=dict(observed_live),
                conversations_action="preserve_unchanged",
                wal_mode_expected=wal_mode_expected,
                verification_started=False,
                expected_logical_digest_sha256=None,
                expected_table_counts=None,
                created_at_utc=now_ts,
                updated_at_utc=now_ts,
                notes=(
                    f"Transitioned atomically from Option B marker '{existing_marker.operation_id}' "
                    f"(state={existing_marker.state}) into MARKER_INIT",
                ),
            )
            if fault_hook is not None:
                fault_hook("before_marker_creation")
            marker = write_maintenance_marker_atomic(data_dir, transitioned)
            audit_trail.append(
                f"MARKER_INIT: transitioned from Option B operation_id={existing_marker.operation_id} "
                f"to rollback operation_id={marker.operation_id}"
            )
            if fault_hook is not None:
                fault_hook("after_marker_creation")
        else:
            marker = existing_marker
            if marker.conversations_action not in SUPPORTED_CONVERSATIONS_ACTIONS:
                raise RecoverySafetyError(
                    f"Refusing resume of marker '{marker.operation_id}' with unsupported "
                    f"conversations_action '{marker.conversations_action}'; preserving marker and "
                    "affected files for separate owner-reviewed recovery."
                )
            if marker.state not in PERSISTED_MARKER_STATES:
                raise AmbiguousRecoveryStateError(
                    f"Refusing resume: marker '{marker.operation_id}' has invalid state '{marker.state}'."
                )
            if expected_operation_id is not None and marker.operation_id != expected_operation_id:
                raise RecoverySafetyError(
                    f"Resume operation_id mismatch: marker={marker.operation_id}, expected={expected_operation_id}."
                )
            if marker.data_dir != os.path.normcase(os.path.abspath(str(data_dir))):
                raise AmbiguousRecoveryStateError(
                    f"Resume data_dir mismatch: marker={marker.data_dir}, target={data_dir}."
                )
            marker_arch = os.path.normcase(os.path.realpath(marker.archive_dir))
            cur_arch = os.path.normcase(os.path.realpath(clean_archive))
            if marker_arch != cur_arch:
                raise BackupVerificationError(
                    f"Resume archive mismatch: marker recorded '{marker.archive_dir}', got '{clean_archive}'."
                )
            if marker.archive_manifest_sha256 != actual_manifest_sha:
                raise BackupVerificationError(
                    f"Resume archive manifest SHA-256 mismatch: marker={marker.archive_manifest_sha256}, "
                    f"actual={actual_manifest_sha}."
                )
            if marker.expected_target_hashes != archive_hashes:
                raise BackupVerificationError(
                    "Resume archive file hashes diverge from marker expected_target_hashes."
                )
            if normalized_live_spec is not None and normalized_live_spec != marker.expected_pre_incident_hashes:
                raise HashVerificationError(
                    "Resume expected live hashes conflict with recorded marker expected_pre_incident_hashes."
                )
            _assert_conversations_untouched_baseline(clean_conv, error_cls=AmbiguousRecoveryStateError)
            audit_trail.append(f"RESUMING: operation_id={marker.operation_id} from state={marker.state}")

        def _advance_marker(
            new_state: str,
            *,
            note: str,
            verification_started: bool | None = None,
            logical_digest: str | None = None,
            table_counts: dict[str, int] | None = None,
        ) -> MaintenanceMarker:
            updated = MaintenanceMarker(
                schema_version=marker.schema_version,
                operation_id=marker.operation_id,
                operation_type=marker.operation_type,
                state=new_state,
                data_dir=marker.data_dir,
                archive_dir=marker.archive_dir,
                archive_manifest_sha256=marker.archive_manifest_sha256,
                stage_dir_name=marker.stage_dir_name,
                quarantine_dir_name=marker.quarantine_dir_name,
                expected_target_hashes=dict(marker.expected_target_hashes),
                expected_pre_incident_hashes=dict(marker.expected_pre_incident_hashes),
                conversations_action=marker.conversations_action,
                wal_mode_expected=marker.wal_mode_expected,
                verification_started=(
                    marker.verification_started if verification_started is None else verification_started
                ),
                expected_logical_digest_sha256=(
                    marker.expected_logical_digest_sha256 if logical_digest is None else logical_digest
                ),
                expected_table_counts=(
                    marker.expected_table_counts if table_counts is None else dict(table_counts)
                ),
                created_at_utc=marker.created_at_utc,
                updated_at_utc=_utc_now_iso(),
                notes=tuple((list(marker.notes) + [note])[-50:]),
            )
            audit_trail.append(note)
            return write_maintenance_marker_atomic(data_dir, updated)

        def _assert_preserved_conversations_intact() -> None:
            if marker.conversations_action not in SUPPORTED_CONVERSATIONS_ACTIONS:
                raise RecoverySafetyError(
                    f"Unsupported conversations_action '{marker.conversations_action}' encountered."
                )
            live_conv_sha = _assert_conversations_untouched_baseline(
                clean_conv,
                error_cls=AmbiguousRecoveryStateError,
            )
            exp_conv = marker.expected_pre_incident_hashes["conversations.db"]
            if live_conv_sha != exp_conv or exp_conv != marker.expected_target_hashes["conversations.db"]:
                raise AmbiguousRecoveryStateError(
                    f"Unchanged conversations.db diverged unexpectedly during rollback "
                    f"(expected={exp_conv}, actual={live_conv_sha}); retaining maintenance marker."
                )

        stage_dir = data_dir / marker.stage_dir_name
        quarantine_dir = data_dir / marker.quarantine_dir_name

        required_stage_names = ["model_registry.db"]
        if marker.wal_mode_expected != "absent_wal":
            required_stage_names.append("model_registry.db-wal")

        # Clean stray interrupted temp replacement/staging files only inside validated data_dir
        # (never unlink live target files or committed stage/quarantine directories here)
        allowed_tmp_prefixes = (
            f".{clean_db.name}.stage_tmp.",
            f".{clean_db.name}-wal.stage_tmp.",
            f".{clean_db.name}.replace_tmp.",
        )
        for p in data_dir.iterdir():
            if p.name.startswith(allowed_tmp_prefixes) and _assert_safe_sidecar_if_present(p):
                p.unlink()

        _assert_preserved_conversations_intact()

        # Step 2: STAGED_VERIFIED
        if marker.state == "MARKER_INIT":
            if stage_dir.exists() or os.path.islink(stage_dir):
                _assert_safe_directory_chain(stage_dir, error_cls=RecoverySafetyError)
                # Discard incomplete partial stage files only while marker.state == MARKER_INIT
                shutil.rmtree(stage_dir)
            _ensure_restricted_subdir(stage_dir)

            for idx, fname in enumerate(required_stage_names):
                _copy_and_fsync_verified(
                    archive_file_map[fname],
                    stage_dir / fname,
                    expected_sha256=marker.expected_target_hashes[fname],
                    apply_acl=False,
                    verify_acl=False,
                    fault_hook=fault_hook,
                    fault_point_mid_copy="during_staging" if idx == 0 else None,
                )

            ref_counts, ref_digest = _verify_wal_pair_isolated_reference(
                stage_dir,
                expected_db_sha256=marker.expected_target_hashes["model_registry.db"],
                expected_wal_sha256=marker.expected_target_hashes["model_registry.db-wal"],
                expected_user_version=expected_user_version,
                verify_registry_tables=verify_registry_tables,
            )
            marker = _advance_marker(
                "STAGED_VERIFIED",
                note="STAGED_VERIFIED: archive files fsynced, hashed, and reference SQLite digest captured",
                logical_digest=ref_digest,
                table_counts=ref_counts,
            )
            if fault_hook is not None:
                fault_hook("after_staging")
        elif marker.state != "CLEANUP_AND_RELEASE":
            # Reconcile committed staging directory strictly without overwriting corrupted files
            if not stage_dir.exists():
                raise AmbiguousRecoveryStateError(
                    f"Committed stage directory '{stage_dir.name}' missing at state '{marker.state}'."
                )
            _assert_safe_directory_chain(stage_dir, error_cls=AmbiguousRecoveryStateError)
            _verify_restrictive_backup_permissions(stage_dir, is_dir=True)
            for fname in required_stage_names:
                staged_file = stage_dir / fname
                if not _assert_safe_sidecar_if_present(staged_file):
                    raise AmbiguousRecoveryStateError(
                        f"Missing staged file '{fname}' after STAGED_VERIFIED; retaining marker."
                    )
                actual_s = compute_file_sha256(staged_file)
                exp_s = marker.expected_target_hashes[fname]
                if actual_s != exp_s:
                    raise HashVerificationError(
                        f"Staged file '{fname}' was modified after verification "
                        f"(expected={exp_s}, actual={actual_s}); refusing to proceed."
                    )
            if marker.expected_logical_digest_sha256 is None:
                ref_counts, ref_digest = _verify_wal_pair_isolated_reference(
                    stage_dir,
                    expected_db_sha256=marker.expected_target_hashes["model_registry.db"],
                    expected_wal_sha256=marker.expected_target_hashes["model_registry.db-wal"],
                    expected_user_version=expected_user_version,
                    verify_registry_tables=verify_registry_tables,
                )
                marker = _advance_marker(
                    marker.state,
                    note="Captured missing reference digest cleanly on resume",
                    logical_digest=ref_digest,
                    table_counts=ref_counts,
                )

        # Required quarantine inventory based on pre-incident registry baseline (never touches conversations.db)
        live_files_to_quarantine = ["model_registry.db"]
        if marker.expected_pre_incident_hashes["model_registry.db-wal"] != SIDECAR_ABSENT:
            live_files_to_quarantine.append("model_registry.db-wal")
        if marker.expected_pre_incident_hashes["model_registry.db-shm"] != SIDECAR_ABSENT:
            live_files_to_quarantine.append("model_registry.db-shm")

        # Validate existing quarantine contents cleanly across any resumed state
        if quarantine_dir.exists() or os.path.islink(quarantine_dir):
            _assert_safe_directory_chain(quarantine_dir, error_cls=AmbiguousRecoveryStateError)
            _verify_restrictive_backup_permissions(quarantine_dir, is_dir=True)
            for existing_q in sorted(quarantine_dir.iterdir()):
                name = existing_q.name
                if name.startswith(".") and ".stage_tmp." in name:
                    if marker.state == "STAGED_VERIFIED":
                        _remove_file_if_present_safe(existing_q)
                        continue
                    raise AmbiguousRecoveryStateError(
                        f"Unexpected temporary file '{name}' inside committed quarantine."
                    )
                if name not in marker.expected_pre_incident_hashes:
                    raise AmbiguousRecoveryStateError(
                        f"Unexpected file '{name}' found in quarantine '{quarantine_dir.name}'."
                    )
                _assert_regular_existing_file(existing_q, error_cls=AmbiguousRecoveryStateError)
                q_sha = compute_file_sha256(existing_q)
                exp_pre = marker.expected_pre_incident_hashes[name]
                if exp_pre == SIDECAR_ABSENT or q_sha != exp_pre:
                    raise HashVerificationError(
                        f"Quarantined file '{name}' hash mismatch "
                        f"(expected={exp_pre}, actual={q_sha}); retaining maintenance marker."
                    )

        # Step 3: LIVE_QUARANTINED (disk-reconciled against marker.state)
        if marker.state == "STAGED_VERIFIED":
            _ensure_restricted_subdir(quarantine_dir)
            live_snapshot = _observe_live_data_hashes(clean_db, clean_conv)

            for idx, fname in enumerate(live_files_to_quarantine):
                q_target = quarantine_dir / fname
                exp_pre = marker.expected_pre_incident_hashes[fname]
                if _assert_safe_sidecar_if_present(q_target):
                    # Already validated above to equal exp_pre
                    continue
                live_hash = live_snapshot[fname]
                if live_hash != exp_pre:
                    raise AmbiguousRecoveryStateError(
                        f"Live file '{fname}' hash ({live_hash}) differs from recorded pre-rollback baseline "
                        f"({exp_pre}) before quarantine completed; retaining marker."
                    )
                src_live = data_dir / fname
                _copy_and_fsync_verified(
                    src_live,
                    q_target,
                    expected_sha256=exp_pre,
                    apply_acl=False,
                    verify_acl=False,
                )
                if idx == 0 and fault_hook is not None:
                    fault_hook("during_quarantine")

            # Verify no unexpected WAL suddenly appeared when pre-incident WAL was absent
            if (
                marker.expected_pre_incident_hashes["model_registry.db-wal"] == SIDECAR_ABSENT
                and live_snapshot["model_registry.db-wal"] != SIDECAR_ABSENT
                and live_snapshot["model_registry.db-wal"] != marker.expected_target_hashes["model_registry.db-wal"]
            ):
                raise AmbiguousRecoveryStateError(
                    "Unexpected WAL file present during quarantine when baseline WAL was absent."
                )

            if fault_hook is not None:
                fault_hook("after_partial_quarantine_before_marker")

            # Quarantine confirmed complete with fsync + verified hashes -> remove live stale sidecars ONLY after backup
            if live_snapshot["model_registry.db-shm"] == marker.expected_pre_incident_hashes["model_registry.db-shm"]:
                _remove_file_if_present_safe(shm_path)
            if live_snapshot["model_registry.db-wal"] == marker.expected_pre_incident_hashes["model_registry.db-wal"]:
                _remove_file_if_present_safe(wal_path)

            if fault_hook is not None:
                fault_hook("after_quarantine_before_marker")

            marker = _advance_marker(
                "LIVE_QUARANTINED",
                note="LIVE_QUARANTINED: pre-rollback artifacts copied/fsynced/verified and live sidecars cleared safely",
            )
        else:
            # Every state >= LIVE_QUARANTINED (including CLEANUP_AND_RELEASE) requires verified quarantine inventory
            for fname in live_files_to_quarantine:
                q_file = quarantine_dir / fname
                if not _assert_safe_sidecar_if_present(q_file):
                    raise AmbiguousRecoveryStateError(
                        f"Missing quarantined file '{fname}' at state '{marker.state}'; retaining marker."
                    )
                if compute_file_sha256(q_file) != marker.expected_pre_incident_hashes[fname]:
                    raise HashVerificationError(f"Quarantined file '{fname}' integrity mismatch on resume.")

        _assert_preserved_conversations_intact()

        # Step 4: DB_REPLACED (disk-reconciled)
        if marker.state in ("LIVE_QUARANTINED", "DB_REPLACED"):
            live_snapshot = _observe_live_data_hashes(clean_db, clean_conv)
            target_db_sha = marker.expected_target_hashes["model_registry.db"]
            pre_db_sha = marker.expected_pre_incident_hashes["model_registry.db"]

            # Clean stale pre-incident sidecars if already verified in quarantine (handles partial crash before LIVE_QUARANTINED unlink)
            if live_snapshot["model_registry.db-shm"] != SIDECAR_ABSENT:
                if live_snapshot["model_registry.db-shm"] == marker.expected_pre_incident_hashes["model_registry.db-shm"]:
                    _remove_file_if_present_safe(shm_path)
                else:
                    raise AmbiguousRecoveryStateError(
                        "Unexpected model_registry.db-shm state on disk; retaining maintenance marker."
                    )
            if (
                live_snapshot["model_registry.db-wal"] != SIDECAR_ABSENT
                and live_snapshot["model_registry.db-wal"] != marker.expected_target_hashes["model_registry.db-wal"]
            ):
                if live_snapshot["model_registry.db-wal"] == marker.expected_pre_incident_hashes["model_registry.db-wal"]:
                    _remove_file_if_present_safe(wal_path)
                else:
                    raise AmbiguousRecoveryStateError(
                        "Unexpected model_registry.db-wal hash observed on disk before DB replacement; retaining marker."
                    )

            if live_snapshot["model_registry.db"] == target_db_sha:
                audit_trail.append("DB_REPLACED: live model_registry.db already matches verified archive SHA-256")
            elif live_snapshot["model_registry.db"] in (pre_db_sha, SIDECAR_ABSENT):
                _copy_and_fsync_verified(
                    stage_dir / "model_registry.db",
                    clean_db,
                    expected_sha256=target_db_sha,
                )
            else:
                raise AmbiguousRecoveryStateError(
                    f"Ambiguous live model_registry.db hash ({live_snapshot['model_registry.db']}) before verification; "
                    "matches neither pre-incident nor archive baseline."
                )

            if fault_hook is not None:
                fault_hook("after_db_replace_before_marker")

            if marker.state == "LIVE_QUARANTINED":
                marker = _advance_marker(
                    "DB_REPLACED",
                    note="DB_REPLACED: model_registry.db replaced via atomic single-file os.replace and verified",
                )
            if fault_hook is not None:
                fault_hook("after_db_replacement")
                fault_hook("before_wal_reconciliation")

        # Step 5: WAL_SHM_RECONCILED (disk-reconciled)
        if marker.state in ("DB_REPLACED", "WAL_SHM_RECONCILED") and not marker.verification_started:
            live_snapshot = _observe_live_data_hashes(clean_db, clean_conv)
            if live_snapshot["model_registry.db"] != marker.expected_target_hashes["model_registry.db"]:
                raise AmbiguousRecoveryStateError(
                    f"Live model_registry.db changed unexpectedly before WAL reconciliation "
                    f"({live_snapshot['model_registry.db']}); retaining marker."
                )
            if live_snapshot["model_registry.db-shm"] != SIDECAR_ABSENT:
                raise AmbiguousRecoveryStateError(
                    "Unexpected model_registry.db-shm present before SQLite WAL verification; retaining marker."
                )

            target_wal_sha = marker.expected_target_hashes["model_registry.db-wal"]
            if marker.wal_mode_expected == "absent_wal":
                if live_snapshot["model_registry.db-wal"] != SIDECAR_ABSENT:
                    raise AmbiguousRecoveryStateError(
                        f"Unexpected model_registry.db-wal present when archive specifies ABSENT "
                        f"(observed={live_snapshot['model_registry.db-wal']}); retaining marker."
                    )
            else:
                if live_snapshot["model_registry.db-wal"] == target_wal_sha:
                    audit_trail.append("WAL_SHM_RECONCILED: paired model_registry.db-wal already verified")
                elif live_snapshot["model_registry.db-wal"] == SIDECAR_ABSENT:
                    _copy_and_fsync_verified(
                        stage_dir / "model_registry.db-wal",
                        wal_path,
                        expected_sha256=target_wal_sha,
                        fault_hook=fault_hook,
                        fault_point_mid_copy="during_wal_reconciliation",
                    )
                else:
                    raise AmbiguousRecoveryStateError(
                        f"Unexpected existing WAL hash ({live_snapshot['model_registry.db-wal']}) conflicts with "
                        f"expected archive WAL ({target_wal_sha}); retaining maintenance marker."
                    )

            if marker.state == "DB_REPLACED":
                marker = _advance_marker(
                    "WAL_SHM_RECONCILED",
                    note=f"WAL_SHM_RECONCILED: paired WAL mode='{marker.wal_mode_expected}' cleanly",
                )
            if fault_hook is not None:
                fault_hook("before_integrity_verification")

        _assert_preserved_conversations_intact()

        # Step 6: VERIFIED (authoritative pre-open hashes + WAL-aware SQLite checks + sidecar tracking)
        pre_verify_wal_exists, pre_verify_wal_size, pre_verify_wal_sha = _snapshot_file_state(wal_path)
        pre_verify_shm_exists, pre_verify_shm_size, pre_verify_shm_sha = _snapshot_file_state(shm_path)
        pre_verify_db_sha = compute_file_sha256(clean_db)

        if marker.state in ("WAL_SHM_RECONCILED", "VERIFIED", "CLEANUP_AND_RELEASE"):
            if not marker.verification_started:
                if pre_verify_db_sha != marker.expected_target_hashes["model_registry.db"]:
                    raise HashVerificationError(
                        f"Pre-SQLite-open DB hash mismatch: expected={marker.expected_target_hashes['model_registry.db']}, "
                        f"actual={pre_verify_db_sha}."
                    )
                expected_wal = marker.expected_target_hashes["model_registry.db-wal"]
                if expected_wal == SIDECAR_ABSENT and pre_verify_wal_exists:
                    raise HashVerificationError("Unexpected WAL appeared before SQLite verification.")
                if expected_wal != SIDECAR_ABSENT and pre_verify_wal_sha != expected_wal:
                    raise HashVerificationError(
                        f"Pre-SQLite-open WAL hash mismatch: expected={expected_wal}, actual={pre_verify_wal_sha}."
                    )
                marker = _advance_marker(
                    marker.state,
                    note="Recorded verification_started prior to WAL-aware SQLite inspection",
                    verification_started=True,
                )

            integrity, post_wal_size, post_db_sha = _run_wal_aware_live_integrity(
                clean_db,
                expected_user_version=expected_user_version,
                verify_registry_tables=verify_registry_tables,
            )
            if (
                marker.expected_logical_digest_sha256 is not None
                and integrity.logical_digest_sha256 != marker.expected_logical_digest_sha256
            ):
                raise IntegrityVerificationError(
                    f"Restored SQLite logical digest ({integrity.logical_digest_sha256}) diverges from "
                    f"verified archive digest ({marker.expected_logical_digest_sha256})."
                )
            if (
                marker.expected_table_counts is not None
                and integrity.table_counts != marker.expected_table_counts
            ):
                raise IntegrityVerificationError(
                    f"Restored SQLite row counts ({integrity.table_counts}) diverge from archive ({marker.expected_table_counts})."
                )

            _verify_conversations_integrity_ro(clean_conv)
            _assert_preserved_conversations_intact()

            post_wal_exists, post_wal_size_obs, post_wal_sha = _snapshot_file_state(wal_path)
            post_shm_exists, post_shm_size_obs, post_shm_sha = _snapshot_file_state(shm_path)

            sidecar_changes: list[str] = []
            if pre_verify_db_sha != post_db_sha:
                sidecar_changes.append(
                    f"model_registry.db updated by SQLite WAL checkpoint/close ({pre_verify_db_sha[:12]} -> {post_db_sha[:12]})"
                )
            elif marker.verification_started and post_db_sha != marker.expected_target_hashes["model_registry.db"]:
                sidecar_changes.append(
                    "model_registry.db already reflects SQLite WAL checkpoint committed prior to resume"
                )
            if (pre_verify_wal_exists, pre_verify_wal_size, pre_verify_wal_sha) != (
                post_wal_exists,
                post_wal_size_obs,
                post_wal_sha,
            ):
                sidecar_changes.append(
                    f"model_registry.db-wal changed by SQLite close (exists {pre_verify_wal_exists}->{post_wal_exists}, "
                    f"size {pre_verify_wal_size}->{post_wal_size_obs})"
                )
            elif (
                marker.verification_started
                and marker.expected_target_hashes["model_registry.db-wal"] != SIDECAR_ABSENT
                and post_db_sha != marker.expected_target_hashes["model_registry.db"]
            ):
                sidecar_changes.append(
                    "model_registry.db-wal already checkpointed and cleaned up prior to resume"
                )
            if (pre_verify_shm_exists, pre_verify_shm_size, pre_verify_shm_sha) != (
                post_shm_exists,
                post_shm_size_obs,
                post_shm_sha,
            ):
                sidecar_changes.append(
                    f"model_registry.db-shm changed by SQLite close (exists {pre_verify_shm_exists}->{post_shm_exists}, "
                    f"size {pre_verify_shm_size}->{post_shm_size_obs})"
                )

            owner_summary = build_owner_logical_summary(
                clean_db,
                authoritative_integrity=integrity,
                resulting_db_sha256=post_db_sha,
                expected_pre_checkpoint_digest=marker.expected_logical_digest_sha256,
            )

            if fault_hook is not None:
                fault_hook("after_live_integrity_before_verified_marker")

            if marker.state == "WAL_SHM_RECONCILED":
                marker = _advance_marker(
                    "VERIFIED",
                    note="VERIFIED: SHA-256, WAL-aware SQLite checks, and logical digest verified cleanly",
                )
            if fault_hook is not None:
                fault_hook("after_verification_before_marker_removal")
        else:
            raise AmbiguousRecoveryStateError(f"Unexpected rollback marker state '{marker.state}'.")

        # Step 7: CLEANUP_AND_RELEASE
        if marker.state == "VERIFIED":
            marker = _advance_marker(
                "CLEANUP_AND_RELEASE",
                note="CLEANUP_AND_RELEASE: removing temporary stage directory prior to clearing maintenance marker",
            )
        if fault_hook is not None:
            fault_hook("during_cleanup")

        if stage_dir.exists():
            _assert_safe_directory_chain(stage_dir, error_cls=RecoverySafetyError)
            shutil.rmtree(stage_dir)

        # Final archive immutability check before clearing marker
        verify_rollback_archive_manifest(
            clean_archive,
            target_data_dir=data_dir,
            expected_manifest_sha256=marker.archive_manifest_sha256,
        )

        remove_maintenance_marker(data_dir, expected_operation_id=marker.operation_id)
        audit_trail.append("CLEANUP_AND_RELEASE: staging cleaned and .maintenance_rollback.json unlinked")

        backup_db_sha = marker.expected_target_hashes["model_registry.db"]
        backup_wal_sha = marker.expected_target_hashes["model_registry.db-wal"]
        db_bytes_match = post_db_sha == backup_db_sha
        wal_matches_backup = (
            (backup_wal_sha == SIDECAR_ABSENT and not post_wal_exists)
            or (backup_wal_sha != SIDECAR_ABSENT and post_wal_exists and post_wal_sha == backup_wal_sha)
        )
        if db_bytes_match and wal_matches_backup:
            equivalence_class = "EXACT_BACKUP_BYTES"
        elif db_bytes_match:
            equivalence_class = "EXACT_DB_BYTES_WITH_SQLITE_SIDECAR_CLEANUP"
        else:
            equivalence_class = "LOGICAL_WAL_CHECKPOINT_EQUIVALENT"

        return CrashSafeRollbackResult(
            db_path=clean_db,
            conversations_db_path=clean_conv,
            archive_dir=clean_archive,
            archive_manifest_sha256=marker.archive_manifest_sha256,
            operation_id=marker.operation_id,
            resumed=resumed,
            recovered_from_state=recovered_from_state,
            final_state="CLEANUP_AND_RELEASE",
            conversations_action=marker.conversations_action,
            conversations_unchanged=(marker.conversations_action == "preserve_unchanged"),
            wal_mode_reconciled=marker.wal_mode_expected,
            pre_db_sha256=marker.expected_pre_incident_hashes["model_registry.db"],
            post_db_sha256=post_db_sha,
            backup_db_sha256=backup_db_sha,
            backup_wal_sha256=backup_wal_sha,
            post_wal_exists=post_wal_exists,
            post_wal_size=post_wal_size_obs,
            post_wal_sha256=post_wal_sha,
            post_shm_exists=post_shm_exists,
            post_shm_size=post_shm_size_obs,
            post_shm_sha256=post_shm_sha,
            byte_identical_to_backup_db=db_bytes_match,
            logically_equivalent_only=not db_bytes_match,
            equivalence_classification=equivalence_class,
            sidecar_changes=sidecar_changes,
            integrity=integrity,
            owner_summary=owner_summary,
            marker_cleared=True,
            lock_used=use_instance_lock,
            quarantine_dir=quarantine_dir if quarantine_dir.exists() else None,
            audit_trail=audit_trail,
        )
    finally:
        if instance_lock is not None:
            try:
                instance_lock.release()
            except Exception:
                if sys.exc_info()[0] is None:
                    raise


def finalize_option_b_recovery(
    *,
    db_path: Path | str,
    conversations_db_path: Path | str,
    backup_dir: Path | str,
    expected_manifest_sha256: str,
    expected_post_hashes: ExpectedIncidentHashes,
    expected_operation_id: str,
    expected_logical_digest_sha256: str,
    use_instance_lock: bool = True,
    allow_production_maintenance: bool = False,
    expected_filename: str | None = "model_registry.db",
    expected_user_version: int | None = 1,
    verify_registry_tables: bool = True,
) -> FinalizeOptionBResult:
    """
    Explicit owner-controlled finalization after Option B verification succeeds
    (`state == OPTION_B_AWAITING_OWNER_REVIEW`).

    Refuses interrupted `OPTION_B_PENDING` states, verifies exact operation binding,
    archive identity, post-recovery hashes, WAL-aware integrity, logical digest parity,
    and clean `conversations.db` without `-wal`/`-shm` before clearing `.maintenance_rollback.json`.
    """
    if db_path is None:
        raise RecoverySafetyError("Target database path must be provided explicitly (no default fallback).")
    clean_db = config.validate_storage_path(db_path, allow_memory=False, expect_dir=False)
    if expected_filename is not None and clean_db.name != expected_filename:
        raise RecoverySafetyError(
            f"Unexpected target filename '{clean_db.name}'; expected '{expected_filename}'."
        )
    is_prod_db = config.is_path_in_production_data(clean_db)
    if is_prod_db and not allow_production_maintenance:
        raise RecoverySafetyError(
            f"Refusing production database target '{clean_db}' without explicit "
            "production maintenance authorization."
        )

    if conversations_db_path is None:
        raise RecoverySafetyError("Conversations database path must be provided explicitly.")
    clean_conv = config.validate_storage_path(conversations_db_path, allow_memory=False, expect_dir=False)
    if clean_conv.name != "conversations.db":
        raise RecoverySafetyError(f"Unexpected conversations filename '{clean_conv.name}'.")
    is_prod_conv = config.is_path_in_production_data(clean_conv)
    if is_prod_conv and not allow_production_maintenance:
        raise RecoverySafetyError(
            f"Refusing production conversations target '{clean_conv}' without explicit "
            "production maintenance authorization."
        )

    _validate_data_dir_pairing(clean_db, clean_conv)
    data_dir = config.validate_storage_path(clean_db.parent, allow_memory=False, expect_dir=True)
    _assert_safe_directory_chain(data_dir, error_cls=RecoverySafetyError)

    if not isinstance(expected_operation_id, str) or not expected_operation_id.strip():
        raise RecoverySafetyError("expected_operation_id is required to finalize Option B recovery.")
    clean_op_id = expected_operation_id.strip()
    norm_digest = _normalize_sha256(
        expected_logical_digest_sha256,
        field_name="expected_logical_digest_sha256",
    )
    norm_post_hashes = _normalize_expected_hashes_map(expected_post_hashes)

    clean_archive, actual_manifest_sha, _, archive_hashes = verify_rollback_archive_manifest(
        backup_dir,
        target_data_dir=data_dir,
        expected_manifest_sha256=expected_manifest_sha256,
        require_expected_manifest=True,
    )

    instance_lock: DataDirInstanceLock | None = None
    if use_instance_lock:
        instance_lock = DataDirInstanceLock(data_dir=data_dir).acquire()

    wal_path = Path(f"{clean_db}-wal")
    shm_path = Path(f"{clean_db}-shm")
    conv_wal_path = Path(f"{clean_conv}-wal")
    conv_shm_path = Path(f"{clean_conv}-shm")

    try:
        _assert_no_external_file_handles(
            [clean_db, clean_conv, wal_path, shm_path, conv_wal_path, conv_shm_path],
            require_posix_tools=(is_prod_db or is_prod_conv or allow_production_maintenance),
        )

        marker = inspect_maintenance_marker(data_dir)
        if marker is None:
            raise RecoverySafetyError("Refusing finalize-option-b: no active maintenance marker found.")
        if marker.operation_type != OPTION_B_OPERATION_TYPE:
            raise RecoverySafetyError(
                f"Refusing finalize-option-b: active marker operation_type is '{marker.operation_type}'."
            )
        if marker.state != OPTION_B_AWAITING_OWNER_REVIEW:
            raise RecoverySafetyError(
                f"Refusing finalize-option-b: marker '{marker.operation_id}' is in unverified state "
                f"'{marker.state}'; use authorized rollback (`--mode rollback`) to restore safely."
            )
        if marker.operation_id != clean_op_id:
            raise RecoverySafetyError(
                f"Option B finalization operation_id mismatch: marker={marker.operation_id}, expected={clean_op_id}."
            )
        if marker.data_dir != os.path.normcase(os.path.abspath(str(data_dir))):
            raise AmbiguousRecoveryStateError(
                f"Finalize data_dir mismatch: marker={marker.data_dir}, target={data_dir}."
            )
        if os.path.normcase(os.path.realpath(marker.archive_dir)) != os.path.normcase(
            os.path.realpath(clean_archive)
        ):
            raise BackupVerificationError(
                f"Finalize archive mismatch: marker={marker.archive_dir}, got={clean_archive}."
            )
        if marker.archive_manifest_sha256 != actual_manifest_sha:
            raise BackupVerificationError(
                f"Finalize archive manifest SHA-256 mismatch: marker={marker.archive_manifest_sha256}, "
                f"actual={actual_manifest_sha}."
            )
        if marker.expected_logical_digest_sha256 != norm_digest:
            raise IntegrityVerificationError(
                f"Finalize expected_logical_digest_sha256 mismatch: "
                f"marker={marker.expected_logical_digest_sha256}, expected={norm_digest}."
            )
        if marker.expected_target_hashes != norm_post_hashes:
            raise HashVerificationError(
                "Finalize expected post-recovery hashes diverge from Option B verified target hashes."
            )

        _assert_regular_existing_file(clean_db, error_cls=RecoverySafetyError)
        _assert_conversations_untouched_baseline(clean_conv, error_cls=RecoverySafetyError)
        observed_live = _observe_live_data_hashes(clean_db, clean_conv)
        if observed_live != norm_post_hashes:
            raise HashVerificationError(
                "Current live database/sidecar hashes no longer match reviewed Option B post-recovery hashes."
            )
        if (
            observed_live["conversations.db"] != archive_hashes["conversations.db"]
            or marker.expected_pre_incident_hashes["conversations.db"] != archive_hashes["conversations.db"]
        ):
            raise RecoverySafetyError("conversations.db diverged from preserved baseline during finalization.")

        integrity, post_wal_size, post_db_sha = _run_wal_aware_live_integrity(
            clean_db,
            expected_user_version=expected_user_version,
            verify_registry_tables=verify_registry_tables,
        )
        if integrity.logical_digest_sha256 != norm_digest:
            raise IntegrityVerificationError(
                f"Final SQLite logical digest ({integrity.logical_digest_sha256}) diverges from "
                f"reviewed digest ({norm_digest})."
            )
        if marker.expected_table_counts is not None and integrity.table_counts != marker.expected_table_counts:
            raise IntegrityVerificationError(
                f"Final SQLite row counts ({integrity.table_counts}) diverge from reviewed baseline "
                f"({marker.expected_table_counts})."
            )
        _verify_conversations_integrity_ro(clean_conv)
        if post_db_sha != norm_post_hashes["model_registry.db"] or post_wal_size != 0:
            raise AmbiguousRecoveryStateError(
                "Live model_registry.db or WAL modified unexpectedly during owner finalization check; retaining marker."
            )

        post_wal_exists, post_wal_size_obs, _ = _snapshot_file_state(wal_path)
        post_shm_exists, post_shm_size_obs, _ = _snapshot_file_state(shm_path)

        verify_rollback_archive_manifest(
            clean_archive,
            target_data_dir=data_dir,
            expected_manifest_sha256=marker.archive_manifest_sha256,
        )

        remove_maintenance_marker(
            data_dir,
            expected_operation_id=marker.operation_id,
            expected_operation_type=OPTION_B_OPERATION_TYPE,
        )

        owner_summary = build_owner_logical_summary(
            clean_db,
            authoritative_integrity=integrity,
            resulting_db_sha256=post_db_sha,
            expected_pre_checkpoint_digest=norm_digest,
        )
        return FinalizeOptionBResult(
            db_path=clean_db,
            conversations_db_path=clean_conv,
            archive_dir=clean_archive,
            archive_manifest_sha256=marker.archive_manifest_sha256,
            operation_id=marker.operation_id,
            previous_marker_state=marker.state,
            final_db_sha256=post_db_sha,
            final_wal_exists=post_wal_exists,
            final_wal_size=post_wal_size_obs,
            final_shm_exists=post_shm_exists,
            final_shm_size=post_shm_size_obs,
            conversations_unchanged=True,
            integrity=integrity,
            owner_summary=owner_summary,
            marker_cleared=True,
            lock_used=use_instance_lock,
        )
    finally:
        if instance_lock is not None:
            try:
                instance_lock.release()
            except Exception:
                if sys.exc_info()[0] is None:
                    raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Audited OpenModelHub model registry SQLite recovery tool (fail-closed).",
    )
    parser.add_argument(
        "--mode",
        choices=("option-b", "finalize-option-b", "option-a", "rollback"),
        required=True,
    )
    parser.add_argument("--db-path", required=True, help="Explicit target model_registry.db path.")
    parser.add_argument("--expected-db-sha256", default=None)
    parser.add_argument(
        "--expected-wal-sha256",
        default=None,
        help="Explicit 'ABSENT' or 64-character SHA-256 for model_registry.db-wal.",
    )
    parser.add_argument(
        "--expected-shm-sha256",
        default=None,
        help="Explicit 'ABSENT' or 64-character SHA-256 for model_registry.db-shm.",
    )
    parser.add_argument("--conversations-db-path", required=True, help="Explicit sibling conversations.db path.")
    parser.add_argument("--expected-conversations-sha256", default=None)
    parser.add_argument("--backup-dir", required=True, help="Explicit verified external backup directory.")
    parser.add_argument(
        "--expected-manifest-sha256",
        default=None,
        help="Required for --mode rollback: exact external archive MANIFEST.sha256 digest.",
    )
    parser.add_argument(
        "--expected-operation-id",
        default=None,
        help="Optional for --mode rollback; required for --mode finalize-option-b.",
    )
    parser.add_argument(
        "--expected-logical-digest-sha256",
        default=None,
        help="Required for --mode finalize-option-b: reviewed SQLite logical digest SHA-256.",
    )
    parser.add_argument("--expected-archive-db-sha256", default=None)
    parser.add_argument("--expected-archive-wal-sha256", default=None)
    parser.add_argument("--expected-archive-shm-sha256", default=None)
    parser.add_argument("--expected-archive-conversations-sha256", default=None)
    parser.add_argument("--original-backup-file", default=None, help="Required for --mode option-a.")
    parser.add_argument("--expected-original-sha256", default=None, help="Required for --mode option-a.")
    parser.add_argument(
        "--authorize-production-maintenance",
        action="store_true",
        help="Explicit opt-in required to operate on paths under backend/data.",
    )
    args = parser.parse_args(argv)

    if args.mode == "finalize-option-b":
        required_fin_flags = {
            "--expected-manifest-sha256": args.expected_manifest_sha256,
            "--expected-operation-id": args.expected_operation_id,
            "--expected-logical-digest-sha256": args.expected_logical_digest_sha256,
            "--expected-db-sha256": args.expected_db_sha256,
            "--expected-wal-sha256": args.expected_wal_sha256,
            "--expected-shm-sha256": args.expected_shm_sha256,
            "--expected-conversations-sha256": args.expected_conversations_sha256,
        }
        missing_fin = [
            flag for flag, val in required_fin_flags.items() if val is None or not str(val).strip()
        ]
        if missing_fin:
            parser.error(
                "--mode finalize-option-b requires explicit flags: " + ", ".join(missing_fin)
            )
        expected_post = ExpectedIncidentHashes(
            db_sha256=args.expected_db_sha256,
            wal_sha256=args.expected_wal_sha256,
            shm_sha256=args.expected_shm_sha256,
            conversations_sha256=args.expected_conversations_sha256,
        )
        res_fin = finalize_option_b_recovery(
            db_path=args.db_path,
            conversations_db_path=args.conversations_db_path,
            backup_dir=args.backup_dir,
            expected_manifest_sha256=args.expected_manifest_sha256,
            expected_post_hashes=expected_post,
            expected_operation_id=args.expected_operation_id,
            expected_logical_digest_sha256=args.expected_logical_digest_sha256,
            use_instance_lock=True,
            allow_production_maintenance=args.authorize_production_maintenance,
        )
        print(json.dumps(asdict(res_fin), default=str, indent=2))
        return 0

    if args.mode == "rollback":
        required_pin_flags = {
            "--expected-manifest-sha256": args.expected_manifest_sha256,
            "--expected-db-sha256": args.expected_db_sha256,
            "--expected-wal-sha256": args.expected_wal_sha256,
            "--expected-shm-sha256": args.expected_shm_sha256,
            "--expected-conversations-sha256": args.expected_conversations_sha256,
        }
        missing_flags = [
            flag for flag, val in required_pin_flags.items() if val is None or not str(val).strip()
        ]
        if missing_flags:
            parser.error(
                "--mode rollback requires explicit hash pinning flags: "
                + ", ".join(missing_flags)
            )

        expected_live = ExpectedIncidentHashes(
            db_sha256=args.expected_db_sha256,
            wal_sha256=args.expected_wal_sha256,
            shm_sha256=args.expected_shm_sha256,
            conversations_sha256=args.expected_conversations_sha256,
        )

        archive_pin_values = (
            args.expected_archive_db_sha256,
            args.expected_archive_wal_sha256,
            args.expected_archive_shm_sha256,
            args.expected_archive_conversations_sha256,
        )
        exp_archive: ExpectedIncidentHashes | None = None
        if any(v is not None for v in archive_pin_values):
            if not all(v is not None and str(v).strip() for v in archive_pin_values):
                parser.error(
                    "All four --expected-archive-*-sha256 arguments must be supplied together when set."
                )
            exp_archive = ExpectedIncidentHashes(
                db_sha256=args.expected_archive_db_sha256,
                wal_sha256=args.expected_archive_wal_sha256,
                shm_sha256=args.expected_archive_shm_sha256,
                conversations_sha256=args.expected_archive_conversations_sha256,
            )

        res_rb = rollback_registry_crash_safe(
            db_path=args.db_path,
            conversations_db_path=args.conversations_db_path,
            archive_dir=args.backup_dir,
            expected_manifest_sha256=args.expected_manifest_sha256,
            expected_archive_hashes=exp_archive,
            expected_live_hashes=expected_live,
            expected_operation_id=args.expected_operation_id,
            use_instance_lock=True,
            allow_production_maintenance=args.authorize_production_maintenance,
        )
        print(json.dumps(asdict(res_rb), default=str, indent=2))
        return 0

    if not all(
        v is not None
        for v in (
            args.expected_db_sha256,
            args.expected_wal_sha256,
            args.expected_shm_sha256,
            args.expected_conversations_sha256,
        )
    ):
        parser.error(
            "--expected-db-sha256, --expected-wal-sha256, --expected-shm-sha256, and "
            "--expected-conversations-sha256 are required for option-a and option-b."
        )

    expected = ExpectedIncidentHashes(
        db_sha256=args.expected_db_sha256,
        wal_sha256=args.expected_wal_sha256,
        shm_sha256=args.expected_shm_sha256,
        conversations_sha256=args.expected_conversations_sha256,
    )

    if args.mode == "option-b":
        result = recover_registry_option_b(
            db_path=args.db_path,
            expected_hashes=expected,
            conversations_db_path=args.conversations_db_path,
            backup_dir=args.backup_dir,
            use_instance_lock=True,
            allow_production_maintenance=args.authorize_production_maintenance,
        )
        print(json.dumps(asdict(result), default=str, indent=2))
        return 0

    if not args.original_backup_file or not args.expected_original_sha256:
        raise RecoverySafetyError(
            "--original-backup-file and --expected-original-sha256 are required for option-a."
        )
    result_a = restore_registry_option_a(
        db_path=args.db_path,
        verified_original_backup_file=args.original_backup_file,
        expected_original_sha256=args.expected_original_sha256,
        expected_incident_hashes=expected,
        preservation_backup_dir=args.backup_dir,
        conversations_db_path=args.conversations_db_path,
        use_instance_lock=True,
        allow_production_maintenance=args.authorize_production_maintenance,
    )
    print(json.dumps(asdict(result_a), default=str, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
