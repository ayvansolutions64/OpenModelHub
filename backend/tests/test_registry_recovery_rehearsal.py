"""
OpenModelHub - Synthetic Database Recovery Rehearsal & Security Tests (Milestone 113 Phase 113S-4C1)

Tests controlled WAL checkpointing, mandatory precondition enforcement, tri-state sidecar
verification, hardened manifest security, Option A sidecar-conflict & hash rejection,
owner-readable redacted logical summaries, blocking readers, corruption, interrupted/failed
checkpoints, and production isolation strictly on disposable synthetic SQLite fixtures.
Never accesses, opens, or modifies production backend/data.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

BACKEND_DIR = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = BACKEND_DIR / "scripts"
for path_entry in (str(BACKEND_DIR), str(TESTS_DIR), str(SCRIPTS_DIR)):
    if path_entry not in sys.path:
        sys.path.insert(0, path_entry)

from isolation_bootstrap import (
    bootstrap_isolated_test_env,
    capture_production_file_hashes,
    isolated_subprocess_env,
    verify_production_files_unchanged,
)

bootstrap_isolated_test_env()

import config
from config import ENV_DATA_DIR, IsolationViolationError, PRODUCTION_DATA_DIR
import conversation_storage
import main
import model_registry
import registry_recovery as rr
from services.instance_lock import DataDirInstanceLock
from services.maintenance_state import (
    MAINTENANCE_MARKER_FILENAME,
    MaintenanceIncompleteError,
    MaintenanceMarker,
    OPTION_B_AWAITING_OWNER_REVIEW,
    OPTION_B_OPERATION_TYPE,
    OPTION_B_PENDING,
    ROLLBACK_OPERATION_TYPE,
    assert_no_incomplete_maintenance,
    inspect_maintenance_marker,
    write_maintenance_marker_atomic,
)


def _create_synthetic_wal_registry(
    db_path: Path,
    *,
    populate_wal: bool = False,
    leave_open: bool = False,
    secret_marker: str = "SYNTH_PRIVATE_PATH_OR_ERROR_DO_NOT_LEAK",
) -> sqlite3.Connection | None:
    """Build a synthetic WAL-mode model_registry.db fixture inside a temp directory."""
    model_registry.initialize_registry(db_path)
    conn = model_registry.get_connection(db_path)
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    conn.execute(
        """
        INSERT INTO models (canonical_name, display_name, source, model_format, description, metadata_json)
        VALUES ('llama3.2:latest', 'Llama 3.2 Latest', 'ollama', 'gguf', ?, '{"secret":"metadata_blob"}')
        """,
        (secret_marker,),
    )
    model_id = int(conn.execute("SELECT id FROM models WHERE canonical_name = 'llama3.2:latest'").fetchone()[0])
    conn.execute(
        """
        INSERT INTO model_installations (model_id, runtime, runtime_model_id, install_path, status, metadata_json)
        VALUES (?, 'ollama', 'llama3.2:latest', ?, 'installed', '{"token":"internal"}')
        """,
        (model_id, secret_marker),
    )
    conn.execute(
        """
        INSERT INTO model_pull_jobs (id, runtime, model, status, progress, completed_bytes, message, error_message)
        VALUES ('job-synth-1', 'ollama', 'llama3.2:latest', 'completed', 1.0, 1024, ?, ?)
        """,
        (secret_marker, secret_marker),
    )
    conn.commit()
    row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    assert tuple(row) == (0, row[1], row[2]) and row[1] == row[2], tuple(row)

    if populate_wal:
        conn.execute(
            """
            INSERT INTO models (canonical_name, display_name, source, model_format, description)
            VALUES ('qwen2.5:7b', 'Qwen 2.5 7B', 'ollama', 'gguf', 'Uncheckpointed WAL record')
            """
        )
        conn.execute(
            """
            INSERT INTO model_pull_jobs (id, runtime, model, status, progress, completed_bytes)
            VALUES ('job-synth-wal-2', 'ollama', 'qwen2.5:7b', 'interrupted', 0.5, 512)
            """
        )
        conn.commit()

    if leave_open:
        return conn

    conn.close()
    return None


def _create_synthetic_conversations_db(conv_path: Path) -> str:
    conversation_storage.initialize_database(conv_path)
    c = conversation_storage.get_connection(conv_path)
    try:
        conversation_storage.create_conversation(c, model="llama3.2:latest", title="Synthetic Chat")
    finally:
        c.close()
    return rr.compute_file_sha256(conv_path)


def _create_external_preservation_backup(
    backup_dir: Path,
    source_files: list[Path],
) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    manifest_lines: list[str] = []
    for src in sorted(source_files, key=lambda p: p.name):
        dst = backup_dir / src.name
        shutil.copy2(src, dst)
        if os.name != "nt":
            os.chmod(dst, 0o600)
        digest = rr.compute_file_sha256(dst)
        manifest_lines.append(f"{digest}  {src.name}")
    manifest_path = backup_dir / "MANIFEST.sha256"
    manifest_path.write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(manifest_path, 0o600)
        os.chmod(backup_dir, 0o700)
    return manifest_path


def _expected_hashes_for_dir(db_path: Path, conv_path: Path) -> rr.ExpectedIncidentHashes:
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    return rr.ExpectedIncidentHashes(
        db_sha256=rr.compute_file_sha256(db_path),
        wal_sha256=rr.compute_file_sha256(wal_path) if wal_path.exists() else rr.SIDECAR_ABSENT,
        shm_sha256=rr.compute_file_sha256(shm_path) if shm_path.exists() else rr.SIDECAR_ABSENT,
        conversations_sha256=rr.compute_file_sha256(conv_path),
    )


def _backup_existing_files(backup_dir: Path, db_path: Path, conv_path: Path) -> Path:
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    files = [p for p in (db_path, wal_path, shm_path, conv_path) if p.exists()]
    return _create_external_preservation_backup(backup_dir, files)


class SyntheticRecoveryRehearsalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._prod_before = capture_production_file_hashes()
        self.root_tmp = tempfile.TemporaryDirectory(prefix="omh_rehearsal_")
        self.root = Path(self.root_tmp.name)
        self.data_dir = self.root / "synthetic_data"
        self.data_dir.mkdir()
        self.backup_root = self.root / "external_backups"
        self.backup_root.mkdir()
        if os.name != "nt":
            os.chmod(self.backup_root, 0o700)

    def tearDown(self) -> None:
        try:
            self.root_tmp.cleanup()
        except OSError:
            shutil.rmtree(self.root, ignore_errors=True)
        verify_production_files_unchanged(self._prod_before)

    # 1 & 2 & 3. Mandatory preconditions fail closed when WAL, SHM, or conversations verification omitted
    def test_missing_wal_shm_or_conversations_verification_fails_closed_before_sqlite_open(self) -> None:
        db_path = self.data_dir / "model_registry.db"
        conv_path = self.data_dir / "conversations.db"
        _create_synthetic_conversations_db(conv_path)
        _create_synthetic_wal_registry(db_path, populate_wal=False, leave_open=False)

        backup_dir = self.backup_root / "backup_missing_args"
        _backup_existing_files(backup_dir, db_path, conv_path)
        db_hash = rr.compute_file_sha256(db_path)
        conv_hash = rr.compute_file_sha256(conv_path)

        bad_specs = [
            rr.ExpectedIncidentHashes(db_sha256=db_hash, wal_sha256=None, shm_sha256=rr.SIDECAR_ABSENT, conversations_sha256=conv_hash),
            rr.ExpectedIncidentHashes(db_sha256=db_hash, wal_sha256=rr.SIDECAR_ABSENT, shm_sha256=None, conversations_sha256=conv_hash),
            rr.ExpectedIncidentHashes(db_sha256=db_hash, wal_sha256=rr.SIDECAR_ABSENT, shm_sha256=rr.SIDECAR_ABSENT, conversations_sha256=None),
        ]

        with patch("registry_recovery.sqlite3.connect", side_effect=AssertionError("SQLite must not open on precondition failure")):
            for spec in bad_specs:
                with self.assertRaises(rr.RecoverySafetyError):
                    rr.recover_registry_option_b(
                        db_path=db_path,
                        expected_hashes=spec,
                        conversations_db_path=conv_path,
                        backup_dir=backup_dir,
                    )

            # None conversations_db_path fails closed
            with self.assertRaises(rr.RecoverySafetyError):
                rr.recover_registry_option_b(
                    db_path=db_path,
                    expected_hashes=_expected_hashes_for_dir(db_path, conv_path),
                    conversations_db_path=None,  # type: ignore[arg-type]
                    backup_dir=backup_dir,
                )

            # CLI missing mandatory arguments fails cleanly before touching SQLite
            for omitted_flag in (
                "--expected-wal-sha256",
                "--expected-shm-sha256",
                "--conversations-db-path",
                "--expected-conversations-sha256",
                "--backup-dir",
            ):
                base_cli = {
                    "--mode": "option-b",
                    "--db-path": str(db_path),
                    "--expected-db-sha256": db_hash,
                    "--expected-wal-sha256": rr.SIDECAR_ABSENT,
                    "--expected-shm-sha256": rr.SIDECAR_ABSENT,
                    "--conversations-db-path": str(conv_path),
                    "--expected-conversations-sha256": conv_hash,
                    "--backup-dir": str(backup_dir),
                }
                base_cli.pop(omitted_flag)
                cli_args = [item for kv in base_cli.items() for item in kv]
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as sys_exit:
                        rr.main(cli_args)
                    self.assertEqual(sys_exit.exception.code, 2)

    # 4 & 5. Tri-state sidecars: explicit ABSENT succeeds when absent, rejects unexpected existing sidecar
    def test_explicit_absent_and_unexpected_sidecar_enforcement(self) -> None:
        db_path = self.data_dir / "model_registry.db"
        conv_path = self.data_dir / "conversations.db"
        conv_hash = _create_synthetic_conversations_db(conv_path)
        _create_synthetic_wal_registry(db_path, populate_wal=False, leave_open=False)

        # Case 5: Explicitly expected ABSENT succeeds cleanly when sidecars are absent
        backup_absent = self.backup_root / "backup_absent"
        _backup_existing_files(backup_absent, db_path, conv_path)
        expected_absent = rr.ExpectedIncidentHashes(
            db_sha256=rr.compute_file_sha256(db_path),
            wal_sha256=rr.SIDECAR_ABSENT,
            shm_sha256=rr.SIDECAR_ABSENT,
            conversations_sha256=conv_hash,
        )
        res = rr.recover_registry_option_b(
            db_path=db_path,
            expected_hashes=expected_absent,
            conversations_db_path=conv_path,
            backup_dir=backup_absent,
        )
        self.assertTrue(res.integrity.integrity_ok)
        self.assertEqual(res.owner_summary.table_counts["models"], 1)

        # Case 4: Stage a real empty WAL & SHM residue from an idle SQLite connection while asserting ABSENT
        stage = self.root / "unexpected_sidecar_stage"
        stage.mkdir()
        shutil.copy2(conv_path, stage / "conversations.db")
        open_src = self.root / "open_src"
        open_src.mkdir()
        conn = _create_synthetic_wal_registry(open_src / "model_registry.db", leave_open=True)
        assert conn is not None
        try:
            shutil.copy2(open_src / "model_registry.db", stage / "model_registry.db")
            shutil.copy2(open_src / "model_registry.db-wal", stage / "model_registry.db-wal")
            shutil.copy2(open_src / "model_registry.db-shm", stage / "model_registry.db-shm")
        finally:
            conn.close()

        stage_db = stage / "model_registry.db"
        stage_conv = stage / "conversations.db"
        stage_backup = self.backup_root / "backup_unexpected_sidecar"
        _create_external_preservation_backup(stage_backup, [stage_db, stage_conv])

        with patch("registry_recovery.sqlite3.connect", side_effect=AssertionError("SQLite must not open")):
            # Unexpected WAL when expected ABSENT
            with self.assertRaises(rr.HashVerificationError) as ctx_wal:
                rr.recover_registry_option_b(
                    db_path=stage_db,
                    expected_hashes=rr.ExpectedIncidentHashes(
                        db_sha256=rr.compute_file_sha256(stage_db),
                        wal_sha256=rr.SIDECAR_ABSENT,
                        shm_sha256=rr.compute_file_sha256(Path(f"{stage_db}-shm")),
                        conversations_sha256=conv_hash,
                    ),
                    conversations_db_path=stage_conv,
                    backup_dir=stage_backup,
                )
            self.assertIn("Unexpected WAL sidecar", str(ctx_wal.exception))

            # Unexpected SHM when WAL hash matches and SHM expected ABSENT
            with self.assertRaises(rr.HashVerificationError) as ctx_shm:
                rr.recover_registry_option_b(
                    db_path=stage_db,
                    expected_hashes=rr.ExpectedIncidentHashes(
                        db_sha256=rr.compute_file_sha256(stage_db),
                        wal_sha256=rr.compute_file_sha256(Path(f"{stage_db}-wal")),
                        shm_sha256=rr.SIDECAR_ABSENT,
                        conversations_sha256=conv_hash,
                    ),
                    conversations_db_path=stage_conv,
                    backup_dir=stage_backup,
                )
            self.assertIn("Unexpected SHM sidecar", str(ctx_shm.exception))

    # 6 & 7 & 8 & 9 & 10. Hardened manifest validation (traversal, duplicates, extras, ACLs, symlinks/reparse)
    def test_hardened_manifest_validation_rejects_traversal_duplicates_extras_acl_and_links(self) -> None:
        db_path = self.data_dir / "model_registry.db"
        conv_path = self.data_dir / "conversations.db"
        conv_hash = _create_synthetic_conversations_db(conv_path)
        _create_synthetic_wal_registry(db_path, populate_wal=False, leave_open=False)

        db_hash = rr.compute_file_sha256(db_path)
        expected = _expected_hashes_for_dir(db_path, conv_path)

        backup_dir = self.backup_root / "backup_manifest_sec"
        manifest = _backup_existing_files(backup_dir, db_path, conv_path)
        valid_manifest_text = manifest.read_text(encoding="utf-8")

        # 6. Absolute path, drive-qualified, backslash, dot, and traversal manifest entries
        bad_manifest_payloads = [
            f"{conv_hash}  /etc/passwd\n{db_hash}  model_registry.db\n",
            f"{conv_hash}  C:/temp/conversations.db\n{db_hash}  model_registry.db\n",
            f"{conv_hash}  ..\\conversations.db\n{db_hash}  model_registry.db\n",
            f"{conv_hash}  ../conversations.db\n{db_hash}  model_registry.db\n",
            f"{conv_hash}  ./conversations.db\n{db_hash}  model_registry.db\n",
            f"{conv_hash}  conversations.db\n{db_hash}  subdir/../model_registry.db\n",
        ]
        for payload in bad_manifest_payloads:
            manifest.write_text(payload, encoding="utf-8")
            with self.assertRaises(rr.BackupVerificationError):
                rr.recover_registry_option_b(
                    db_path=db_path,
                    expected_hashes=expected,
                    conversations_db_path=conv_path,
                    backup_dir=backup_dir,
                )

        # 7. Duplicate manifest entries rejected fail closed
        manifest.write_text(
            f"{conv_hash}  conversations.db\n{db_hash}  model_registry.db\n{db_hash}  model_registry.db\n",
            encoding="utf-8",
        )
        with self.assertRaises(rr.BackupVerificationError) as dup_ctx:
            rr.recover_registry_option_b(
                db_path=db_path,
                expected_hashes=expected,
                conversations_db_path=conv_path,
                backup_dir=backup_dir,
            )
        self.assertIn("Duplicate", str(dup_ctx.exception))

        # 8. Unexpected manifest entry rejected fail closed
        extra_file = backup_dir / "unexpected.txt"
        extra_file.write_text("extra", encoding="utf-8")
        extra_h = rr.compute_file_sha256(extra_file)
        manifest.write_text(valid_manifest_text + f"{extra_h}  unexpected.txt\n", encoding="utf-8")
        with self.assertRaises(rr.BackupVerificationError) as extra_ctx:
            rr.recover_registry_option_b(
                db_path=db_path,
                expected_hashes=expected,
                conversations_db_path=conv_path,
                backup_dir=backup_dir,
            )
        self.assertIn("Unexpected or unauthorized", str(extra_ctx.exception))
        extra_file.unlink()
        manifest.write_text(valid_manifest_text, encoding="utf-8")

        # Manifest never rewritten during verification failures
        self.assertEqual(manifest.read_text(encoding="utf-8"), valid_manifest_text)

        # 9. Unsafe / broad backup permissions rejected fail closed
        if os.name == "nt":
            for bad_principal in ("BUILTIN\\Users:(R)", "Everyone:(F)"):
                fake_icacls = MagicMock(
                    returncode=0,
                    stdout=f"{backup_dir} {bad_principal}\nSuccessfully processed 1 files.\n",
                    stderr="",
                )
                with patch("registry_recovery.subprocess.run", return_value=fake_icacls):
                    with self.assertRaises(rr.BackupVerificationError):
                        rr.recover_registry_option_b(
                            db_path=db_path,
                            expected_hashes=expected,
                            conversations_db_path=conv_path,
                            backup_dir=backup_dir,
                        )
        else:
            os.chmod(manifest, 0o644)
            with self.assertRaises(rr.BackupVerificationError):
                rr.recover_registry_option_b(
                    db_path=db_path,
                    expected_hashes=expected,
                    conversations_db_path=conv_path,
                    backup_dir=backup_dir,
                )
            os.chmod(manifest, 0o600)

        # 10. Symlink / NTFS reparse-point rejection on backup_dir, MANIFEST.sha256, and backup files
        real_lstat = os.lstat

        class FakeReparseStat:
            def __init__(self, base: os.stat_result) -> None:
                self.st_mode = base.st_mode
                self.st_file_attributes = (getattr(base, "st_file_attributes", 0) or 0) | getattr(
                    stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
                )

        for flagged_path in (backup_dir, manifest, backup_dir / "model_registry.db"):
            def patched_lstat(path_arg, *args, target=flagged_path, **kwargs):
                res = real_lstat(path_arg, *args, **kwargs)
                if Path(path_arg) == target:
                    return FakeReparseStat(res)
                return res

            with patch("os.lstat", side_effect=patched_lstat):
                with self.assertRaises((config.DataDirConfigError, rr.BackupVerificationError, rr.RecoverySafetyError)):
                    rr.recover_registry_option_b(
                        db_path=db_path,
                        expected_hashes=expected,
                        conversations_db_path=conv_path,
                        backup_dir=backup_dir,
                    )

        # Real OS symlink backup dir rejection when OS privilege permits
        sym_backup = self.backup_root / "symlink_backup_dir"
        try:
            os.symlink(backup_dir, sym_backup, target_is_directory=True)
        except (OSError, NotImplementedError):
            pass
        else:
            with self.assertRaises((config.DataDirConfigError, rr.BackupVerificationError, rr.RecoverySafetyError)):
                rr.recover_registry_option_b(
                    db_path=db_path,
                    expected_hashes=expected,
                    conversations_db_path=conv_path,
                    backup_dir=sym_backup,
                )

    # 11 & 12. Option A rejects incompatible sidecars and mismatched backup hashes
    def test_option_a_rejects_incompatible_sidecars_and_wrong_hash_then_restores_cleanly(self) -> None:
        orig_dir = self.root / "orig_clean"
        orig_dir.mkdir()
        orig_db = orig_dir / "model_registry.db"
        model_registry.initialize_registry(orig_db)
        orig_hash = rr.compute_file_sha256(orig_db)

        # Case 11: Stage target directory containing 0-byte -wal & -shm sidecars
        stage_dir = self.root / "opt_a_sidecar_conflict"
        stage_dir.mkdir()
        conv_path = stage_dir / "conversations.db"
        conv_hash = _create_synthetic_conversations_db(conv_path)

        open_src = self.root / "opt_a_src"
        open_src.mkdir()
        c = _create_synthetic_wal_registry(open_src / "model_registry.db", leave_open=True)
        assert c is not None
        try:
            shutil.copy2(open_src / "model_registry.db", stage_dir / "model_registry.db")
            shutil.copy2(open_src / "model_registry.db-wal", stage_dir / "model_registry.db-wal")
            shutil.copy2(open_src / "model_registry.db-shm", stage_dir / "model_registry.db-shm")
        finally:
            c.close()

        stage_db = stage_dir / "model_registry.db"
        pres_backup = self.backup_root / "opt_a_pres"
        _backup_existing_files(pres_backup, stage_db, conv_path)
        expected_inc = _expected_hashes_for_dir(stage_db, conv_path)

        # Case 12: Wrong original backup hash rejected cleanly
        with self.assertRaises(rr.HashVerificationError):
            rr.restore_registry_option_a(
                db_path=stage_db,
                verified_original_backup_file=orig_db,
                expected_original_sha256="F" * 64,
                expected_incident_hashes=expected_inc,
                preservation_backup_dir=pres_backup,
                conversations_db_path=conv_path,
            )

        # Case 11: Incompatible WAL/SHM sidecars rejected without unlinking them
        with self.assertRaises(rr.RecoverySafetyError) as opt_a_ctx:
            rr.restore_registry_option_a(
                db_path=stage_db,
                verified_original_backup_file=orig_db,
                expected_original_sha256=orig_hash,
                expected_incident_hashes=expected_inc,
                preservation_backup_dir=pres_backup,
                conversations_db_path=conv_path,
            )
        self.assertIn("Incompatible", str(opt_a_ctx.exception))
        self.assertTrue(Path(f"{stage_db}-wal").exists())
        self.assertTrue(Path(f"{stage_db}-shm").exists())

        # Clean sidecar-free target restores Option A cleanly with full verification & summary
        clean_target_dir = self.root / "opt_a_clean_target"
        clean_target_dir.mkdir()
        clean_db = clean_target_dir / "model_registry.db"
        clean_conv = clean_target_dir / "conversations.db"
        clean_conv_hash = _create_synthetic_conversations_db(clean_conv)
        _create_synthetic_wal_registry(clean_db, populate_wal=False, leave_open=False)
        clean_pres = self.backup_root / "opt_a_clean_pres"
        _backup_existing_files(clean_pres, clean_db, clean_conv)

        restored = rr.restore_registry_option_a(
            db_path=clean_db,
            verified_original_backup_file=orig_db,
            expected_original_sha256=orig_hash,
            expected_incident_hashes=_expected_hashes_for_dir(clean_db, clean_conv),
            preservation_backup_dir=clean_pres,
            conversations_db_path=clean_conv,
        )
        self.assertEqual(restored.post_db_sha256, orig_hash)
        self.assertEqual(rr.compute_file_sha256(clean_db), orig_hash)
        self.assertEqual(rr.compute_file_sha256(clean_conv), clean_conv_hash)
        self.assertTrue(restored.integrity.integrity_ok)
        self.assertEqual(restored.owner_summary.resulting_db_sha256, orig_hash)
        self.assertTrue(restored.conversations_unchanged)

    # 13 & 14. Complete synthetic WAL + owner-readable redacted logical summary verification
    def test_populated_wal_recovery_produces_complete_redacted_owner_summary(self) -> None:
        src_dir = self.root / "pop_wal_src"
        src_dir.mkdir()
        src_db = src_dir / "model_registry.db"
        secret_sentinel = "DO_NOT_EXPOSE_INTERNAL_PATH_OR_ERROR_TEXT"
        conn = _create_synthetic_wal_registry(
            src_db,
            populate_wal=True,
            leave_open=True,
            secret_marker=secret_sentinel,
        )
        assert conn is not None
        try:
            shutil.copy2(src_db, self.data_dir / "model_registry.db")
            shutil.copy2(f"{src_db}-wal", self.data_dir / "model_registry.db-wal")
            shutil.copy2(f"{src_db}-shm", self.data_dir / "model_registry.db-shm")
        finally:
            conn.close()

        conv_path = self.data_dir / "conversations.db"
        conv_hash = _create_synthetic_conversations_db(conv_path)

        target_db = self.data_dir / "model_registry.db"
        target_wal = Path(f"{target_db}-wal")
        target_shm = Path(f"{target_db}-shm")
        self.assertGreater(target_wal.stat().st_size, 0)
        self.assertTrue(target_shm.exists())

        backup_dir = self.backup_root / "backup_pop_wal"
        _backup_existing_files(backup_dir, target_db, conv_path)
        expected = _expected_hashes_for_dir(target_db, conv_path)

        # Ensure manual os.unlink is never used for WAL/SHM management
        real_unlink = os.unlink
        unlink_calls: list[str] = []

        def guarded_unlink(path_arg, *args, **kwargs):
            unlink_calls.append(str(path_arg))
            return real_unlink(path_arg, *args, **kwargs)

        with patch("os.unlink", side_effect=guarded_unlink):
            res = rr.recover_registry_option_b(
                db_path=target_db,
                expected_hashes=expected,
                conversations_db_path=conv_path,
                backup_dir=backup_dir,
            )

        self.assertEqual(unlink_calls, [])
        self.assertEqual(res.checkpoint.busy, 0)
        self.assertGreater(res.checkpoint.log_frames, 0)
        self.assertEqual(res.checkpoint.checkpointed_frames, res.checkpoint.log_frames)
        self.assertEqual(res.checkpoint.truncate_busy, 0)
        self.assertEqual(res.wal_size_after, 0)
        self.assertTrue(res.conversations_unchanged)
        self.assertEqual(rr.compute_file_sha256(conv_path), conv_hash)
        self.assertEqual(rr.compute_file_sha256(target_db), res.post_db_sha256)

        # 14. Validate complete owner-readable redacted logical summary
        summary = res.owner_summary
        self.assertEqual(summary.schema_version, 1)
        self.assertEqual(summary.journal_mode, "wal")
        self.assertTrue(summary.integrity_ok)
        self.assertTrue(summary.quick_check_ok)
        self.assertEqual(summary.foreign_key_violations, 0)
        self.assertEqual(summary.table_counts, {"models": 2, "model_installations": 1, "model_pull_jobs": 2})
        self.assertEqual(summary.resulting_db_sha256, res.post_db_sha256)
        self.assertEqual(res.pre_checkpoint_logical_digest_sha256, res.integrity.logical_digest_sha256)
        self.assertEqual(summary.logical_digest_sha256, res.integrity.logical_digest_sha256)
        self.assertEqual([m["canonical_name"] for m in summary.models], ["llama3.2:latest", "qwen2.5:7b"])
        self.assertEqual(len(summary.installations), 1)
        self.assertEqual(summary.installations[0]["runtime_model_id"], "llama3.2:latest")
        self.assertEqual(summary.pull_job_status_counts, {"completed": 1, "interrupted": 1})
        self.assertIn("do not establish pre-incident historical row equivalence", summary.provenance_note)

        serialized_summary = json.dumps(summary.__dict__)
        self.assertNotIn(secret_sentinel, serialized_summary)
        self.assertNotIn("install_path", serialized_summary)
        self.assertNotIn("metadata_json", serialized_summary)
        self.assertNotIn("error_message", serialized_summary)

        # CLI --mode option-b succeeds cleanly when all mandatory preconditions are supplied
        cli_dir = self.root / "cli_full"
        cli_dir.mkdir()
        cli_db = cli_dir / "model_registry.db"
        cli_conv = cli_dir / "conversations.db"
        _create_synthetic_wal_registry(cli_db, leave_open=False)
        _create_synthetic_conversations_db(cli_conv)
        cli_backup = self.backup_root / "cli_backup_ok"
        _backup_existing_files(cli_backup, cli_db, cli_conv)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rr.main([
                "--mode",
                "option-b",
                "--db-path",
                str(cli_db),
                "--expected-db-sha256",
                rr.compute_file_sha256(cli_db),
                "--expected-wal-sha256",
                rr.SIDECAR_ABSENT,
                "--expected-shm-sha256",
                rr.SIDECAR_ABSENT,
                "--conversations-db-path",
                str(cli_conv),
                "--expected-conversations-sha256",
                rr.compute_file_sha256(cli_conv),
                "--backup-dir",
                str(cli_backup),
            ])
        self.assertEqual(rc, 0)
        cli_json = json.loads(buf.getvalue())
        self.assertEqual(cli_json["owner_summary"]["resulting_db_sha256"], rr.compute_file_sha256(cli_db))
        self.assertEqual(
            cli_json["pre_checkpoint_logical_digest_sha256"],
            cli_json["owner_summary"]["logical_digest_sha256"],
        )

    # 15. Active blocking reader, corruption, failed checkpoints, and interrupted recovery
    def test_blocked_reader_corrupt_db_failed_checkpoint_and_interrupted_recovery(self) -> None:
        db_path = self.data_dir / "model_registry.db"
        conv_path = self.data_dir / "conversations.db"
        _create_synthetic_conversations_db(conv_path)
        _create_synthetic_wal_registry(db_path, populate_wal=False, leave_open=False)

        # Active reader blocking WAL checkpoint (busy=1)
        reader = sqlite3.connect(db_path.resolve().as_uri(), uri=True, isolation_level=None)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM models").fetchone()

        writer = sqlite3.connect(db_path.resolve().as_uri(), uri=True, isolation_level=None)
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO models (canonical_name, display_name, source) VALUES ('mistral:7b', 'Mistral 7B', 'ollama')")
        writer.execute("COMMIT")
        writer.close()

        wal_path = Path(f"{db_path}-wal")
        self.assertGreater(wal_path.stat().st_size, 0)
        blocked_backup = self.backup_root / "backup_blocked"
        _backup_existing_files(blocked_backup, db_path, conv_path)

        try:
            with self.assertRaises(rr.CheckpointFailedError) as ctx_block:
                rr.recover_registry_option_b(
                    db_path=db_path,
                    expected_hashes=_expected_hashes_for_dir(db_path, conv_path),
                    conversations_db_path=conv_path,
                    backup_dir=blocked_backup,
                )
            self.assertIn("busy=1", str(ctx_block.exception))
            self.assertGreater(wal_path.stat().st_size, 0)
        finally:
            reader.execute("ROLLBACK")
            reader.close()

        # Blocked checkpoint left OPTION_B_PENDING fail-closed marker; blind retry is refused
        blocked_marker = inspect_maintenance_marker(db_path.parent)
        assert blocked_marker is not None
        self.assertEqual(blocked_marker.state, OPTION_B_PENDING)
        retry_blocked_backup = self.backup_root / "backup_retry_blocked"
        _backup_existing_files(retry_blocked_backup, db_path, conv_path)
        with self.assertRaises(MaintenanceIncompleteError):
            rr.recover_registry_option_b(
                db_path=db_path,
                expected_hashes=_expected_hashes_for_dir(db_path, conv_path),
                conversations_db_path=conv_path,
                backup_dir=retry_blocked_backup,
            )
        rr.rollback_registry_crash_safe(
            db_path=db_path,
            conversations_db_path=conv_path,
            archive_dir=blocked_backup,
            expected_manifest_sha256=rr.compute_file_sha256(blocked_backup / "MANIFEST.sha256"),
            expected_live_hashes=_expected_hashes_for_dir(db_path, conv_path),
            expected_operation_id=blocked_marker.operation_id,
        )

        # Re-run cleanly after reader closes & rollback resolves interrupted state
        unblocked_backup = self.backup_root / "backup_unblocked"
        _backup_existing_files(unblocked_backup, db_path, conv_path)
        ok_res = rr.recover_registry_option_b(
            db_path=db_path,
            expected_hashes=_expected_hashes_for_dir(db_path, conv_path),
            conversations_db_path=conv_path,
            backup_dir=unblocked_backup,
        )
        self.assertEqual(ok_res.checkpoint.busy, 0)
        self.assertEqual(ok_res.owner_summary.table_counts["models"], 2)

        # Checkpoint failure tuple validation
        class FakeConn:
            def __init__(self, rows: list[object]) -> None:
                self._rows = list(rows)
                self._current: object = None

            def execute(self, sql: str):
                self._current = self._rows.pop(0)
                return self

            def fetchone(self):
                return self._current

        for bad_row in ((-1, -1, -1), (1, 5, 2), (0, 5, 3), None, (0, 1)):
            with self.assertRaises(rr.CheckpointFailedError):
                rr.execute_wal_checkpoint_truncate(FakeConn([bad_row]))  # type: ignore[arg-type]
            with self.assertRaises(rr.CheckpointFailedError):
                rr.execute_wal_checkpoint_truncate(FakeConn([(0, 2, 2), bad_row]))  # type: ignore[arg-type]

        # Finalize prior Option B run explicitly before preparing fresh retry fixture
        ok_fin = rr.finalize_option_b_recovery(
            db_path=db_path,
            conversations_db_path=conv_path,
            backup_dir=unblocked_backup,
            expected_manifest_sha256=rr.compute_file_sha256(unblocked_backup / "MANIFEST.sha256"),
            expected_post_hashes=_expected_hashes_for_dir(db_path, conv_path),
            expected_operation_id=ok_res.operation_id,
            expected_logical_digest_sha256=ok_res.integrity.logical_digest_sha256,
        )
        self.assertTrue(ok_fin.marker_cleared)

        # Interrupted mid-recovery after SQLite open retains OPTION_B_PENDING marker (fail-closed)
        retry_backup = self.backup_root / "backup_interrupt"
        _backup_existing_files(retry_backup, db_path, conv_path)
        retry_msha = rr.compute_file_sha256(retry_backup / "MANIFEST.sha256")
        with patch.object(rr, "inspect_sqlite_integrity", side_effect=RuntimeError("Interrupted mid-check")):
            with self.assertRaises(RuntimeError):
                rr.recover_registry_option_b(
                    db_path=db_path,
                    expected_hashes=_expected_hashes_for_dir(db_path, conv_path),
                    conversations_db_path=conv_path,
                    backup_dir=retry_backup,
                )

        interrupted_marker = inspect_maintenance_marker(db_path.parent)
        assert interrupted_marker is not None
        self.assertEqual(interrupted_marker.state, OPTION_B_PENDING)
        # Blind re-run of Option B is refused while marker exists
        with self.assertRaises(MaintenanceIncompleteError):
            rr.recover_registry_option_b(
                db_path=db_path,
                expected_hashes=_expected_hashes_for_dir(db_path, conv_path),
                conversations_db_path=conv_path,
                backup_dir=retry_backup,
            )
        # Owner-controlled rollback cleanly resolves interrupted OPTION_B_PENDING state
        rb_res = rr.rollback_registry_crash_safe(
            db_path=db_path,
            conversations_db_path=conv_path,
            archive_dir=retry_backup,
            expected_manifest_sha256=retry_msha,
            expected_live_hashes=_expected_hashes_for_dir(db_path, conv_path),
            expected_operation_id=interrupted_marker.operation_id,
        )
        self.assertTrue(rb_res.marker_cleared)

        # Corrupted non-SQLite database & broken foreign keys rejected cleanly
        bad_dir = self.root / "corrupt_dir"
        bad_dir.mkdir()
        bad_db = bad_dir / "model_registry.db"
        bad_conv = bad_dir / "conversations.db"
        bad_db.write_bytes(b"GARBAGE_NOT_SQLITE")
        _create_synthetic_conversations_db(bad_conv)
        bad_backup = self.backup_root / "backup_bad_bytes"
        _backup_existing_files(bad_backup, bad_db, bad_conv)
        with self.assertRaises((rr.CheckpointFailedError, rr.IntegrityVerificationError)):
            rr.recover_registry_option_b(
                db_path=bad_db,
                expected_hashes=_expected_hashes_for_dir(bad_db, bad_conv),
                conversations_db_path=bad_conv,
                backup_dir=bad_backup,
            )

        fk_dir = self.root / "fk_dir"
        fk_dir.mkdir()
        fk_db = fk_dir / "model_registry.db"
        fk_conv = fk_dir / "conversations.db"
        _create_synthetic_conversations_db(fk_conv)
        c_fk = sqlite3.connect(str(fk_db))
        c_fk.execute("PRAGMA journal_mode = WAL")
        c_fk.execute("PRAGMA foreign_keys = OFF")
        model_registry.run_migrations(c_fk)
        c_fk.execute(
            "INSERT INTO model_installations (model_id, runtime, runtime_model_id, status) "
            "VALUES (9999, 'ollama', 'orphan:1', 'installed')"
        )
        c_fk.commit()
        c_fk.close()
        fk_backup = self.backup_root / "backup_fk_bad"
        _backup_existing_files(fk_backup, fk_db, fk_conv)
        with self.assertRaises(rr.IntegrityVerificationError):
            rr.recover_registry_option_b(
                db_path=fk_db,
                expected_hashes=_expected_hashes_for_dir(fk_db, fk_conv),
                conversations_db_path=fk_conv,
                backup_dir=fk_backup,
            )

    # 16. Production isolation & zero production reads/opens/lockfile when preconditions fail
    def test_no_production_access_and_cross_dir_pairing_rejected(self) -> None:
        db_path = self.data_dir / "model_registry.db"
        conv_path = self.data_dir / "conversations.db"
        _create_synthetic_conversations_db(conv_path)
        _create_synthetic_wal_registry(db_path, leave_open=False)
        backup_dir = self.backup_root / "backup_iso"
        _backup_existing_files(backup_dir, db_path, conv_path)

        other_dir = self.root / "other_conv_dir"
        other_dir.mkdir()
        other_conv = other_dir / "conversations.db"
        _create_synthetic_conversations_db(other_conv)

        nested_backup = self.data_dir / "nested_bad"
        _backup_existing_files(nested_backup, db_path, conv_path)

        prod_reg = PRODUCTION_DATA_DIR / "model_registry.db"
        prod_conv = PRODUCTION_DATA_DIR / "conversations.db"

        with patch("registry_recovery.sqlite3.connect", side_effect=AssertionError("SQLite must not open production")):
            # Isolation blocks production paths even if allow_production_maintenance=True
            with self.assertRaises(IsolationViolationError):
                rr.recover_registry_option_b(
                    db_path=prod_reg,
                    expected_hashes=_expected_hashes_for_dir(db_path, conv_path),
                    conversations_db_path=prod_conv,
                    backup_dir=backup_dir,
                    allow_production_maintenance=True,
                )

            # Even if isolation mode were disabled, missing --authorize-production-maintenance rejects production
            with patch.object(config, "is_isolation_required", return_value=False):
                with self.assertRaises(rr.RecoverySafetyError):
                    rr.validate_recovery_target(prod_reg, allow_production_maintenance=False)

            # Mixing a synthetic DB with a conversations.db from a different directory is rejected
            with self.assertRaises(rr.RecoverySafetyError):
                rr.recover_registry_option_b(
                    db_path=db_path,
                    expected_hashes=_expected_hashes_for_dir(db_path, other_conv),
                    conversations_db_path=other_conv,
                    backup_dir=backup_dir,
                )

            # Backup inside repo or target data dir rejected
            with self.assertRaises(rr.BackupVerificationError):
                rr.recover_registry_option_b(
                    db_path=db_path,
                    expected_hashes=_expected_hashes_for_dir(db_path, conv_path),
                    conversations_db_path=conv_path,
                    backup_dir=nested_backup,
                )

        verify_production_files_unchanged(self._prod_before)

    # 17. Pre-checkpoint fingerprint ordering, transaction-free checkpointing, and divergence rejection
    def test_pre_checkpoint_fingerprint_ordering_transaction_safety_and_divergence_rejection(self) -> None:
        from services.instance_lock import DataDirInstanceLock

        src_dir = self.root / "fp_src"
        src_dir.mkdir()
        src_db = src_dir / "model_registry.db"
        conn = _create_synthetic_wal_registry(src_db, populate_wal=True, leave_open=True)
        assert conn is not None
        try:
            shutil.copy2(src_db, self.data_dir / "model_registry.db")
            shutil.copy2(f"{src_db}-wal", self.data_dir / "model_registry.db-wal")
            shutil.copy2(f"{src_db}-shm", self.data_dir / "model_registry.db-shm")
        finally:
            conn.close()

        db_path = self.data_dir / "model_registry.db"
        conv_path = self.data_dir / "conversations.db"
        _create_synthetic_conversations_db(conv_path)

        # Case A: Strict ordering + zero open read transaction at checkpoint entry
        b_order = self.backup_root / "backup_fp_order"
        _backup_existing_files(b_order, db_path, conv_path)
        events: list[str] = []
        in_tx_at_checkpoint: list[bool] = []
        orig_snapshot = rr.capture_logical_registry_snapshot
        orig_cp = rr.execute_wal_checkpoint_truncate
        orig_inspect = rr.inspect_sqlite_integrity
        orig_summary = rr.build_owner_logical_summary

        def spy_snapshot(c, **kwargs):
            # Capture only pre-checkpoint direct calls vs inspect_sqlite_integrity calls
            events.append("snapshot")
            return orig_snapshot(c, **kwargs)

        def spy_cp(c):
            events.append("checkpoint")
            in_tx_at_checkpoint.append(bool(c.in_transaction))
            return orig_cp(c)

        def spy_inspect(c, **kwargs):
            events.append("inspect")
            return orig_inspect(c, **kwargs)

        def spy_summary(*args, **kwargs):
            events.append("summary")
            return orig_summary(*args, **kwargs)

        with (
            patch("registry_recovery.capture_logical_registry_snapshot", side_effect=spy_snapshot),
            patch("registry_recovery.execute_wal_checkpoint_truncate", side_effect=spy_cp),
            patch("registry_recovery.inspect_sqlite_integrity", side_effect=spy_inspect),
            patch("registry_recovery.build_owner_logical_summary", side_effect=spy_summary),
        ):
            res_ok = rr.recover_registry_option_b(
                db_path=db_path,
                expected_hashes=_expected_hashes_for_dir(db_path, conv_path),
                conversations_db_path=conv_path,
                backup_dir=b_order,
                checkpoint_fn=spy_cp,
            )

        self.assertEqual(in_tx_at_checkpoint, [False])
        self.assertLess(events.index("snapshot"), events.index("checkpoint"))
        self.assertLess(events.index("checkpoint"), events.index("inspect"))
        self.assertLess(events.index("inspect"), events.index("summary"))
        self.assertEqual(res_ok.checkpoint.busy, 0)
        self.assertEqual(res_ok.wal_size_after, 0)
        self.assertEqual(res_ok.pre_checkpoint_logical_digest_sha256, res_ok.integrity.logical_digest_sha256)
        self.assertEqual(res_ok.owner_summary.logical_digest_sha256, res_ok.integrity.logical_digest_sha256)
        self.assertEqual(res_ok.maintenance_marker_state, OPTION_B_AWAITING_OWNER_REVIEW)
        self.assertTrue(res_ok.marker_retained_for_owner_review)
        rr.finalize_option_b_recovery(
            db_path=db_path,
            conversations_db_path=conv_path,
            backup_dir=b_order,
            expected_manifest_sha256=rr.compute_file_sha256(b_order / "MANIFEST.sha256"),
            expected_post_hashes=_expected_hashes_for_dir(db_path, conv_path),
            expected_operation_id=res_ok.operation_id,
            expected_logical_digest_sha256=res_ok.integrity.logical_digest_sha256,
        )

        def _make_clean_pop_dir(label: str) -> tuple[Path, Path, Path]:
            src_tmp = self.root / f"fp_{label}_src"
            src_tmp.mkdir()
            c2 = _create_synthetic_wal_registry(src_tmp / "model_registry.db", populate_wal=True, leave_open=True)
            assert c2 is not None
            d = self.root / f"fp_{label}"
            d.mkdir()
            sub_db = d / "model_registry.db"
            sub_conv = d / "conversations.db"
            try:
                shutil.copy2(src_tmp / "model_registry.db", sub_db)
                shutil.copy2(src_tmp / "model_registry.db-wal", Path(f"{sub_db}-wal"))
                shutil.copy2(src_tmp / "model_registry.db-shm", Path(f"{sub_db}-shm"))
            finally:
                c2.close()
            _create_synthetic_conversations_db(sub_conv)
            b_dir = self.backup_root / f"backup_fp_{label}"
            _backup_existing_files(b_dir, sub_db, sub_conv)
            return sub_db, sub_conv, b_dir

        # Case B: Altered post-checkpoint fingerprint causes fail-closed IntegrityVerificationError & lock cleanup
        db_b, conv_b, b_post_cp = _make_clean_pop_dir("post_cp")
        summary_called = False

        def tampered_post_cp_inspect(c, **kwargs):
            rep = orig_inspect(c, **kwargs)
            return rr.IntegrityReport(
                journal_mode=rep.journal_mode,
                user_version=rep.user_version,
                quick_check_ok=rep.quick_check_ok,
                integrity_ok=rep.integrity_ok,
                foreign_key_violations=rep.foreign_key_violations,
                table_counts=rep.table_counts,
                logical_digest_sha256="0" * 64,
            )

        def fail_if_summary_called(*args, **kwargs):
            nonlocal summary_called
            summary_called = True
            return orig_summary(*args, **kwargs)

        with (
            patch("registry_recovery.inspect_sqlite_integrity", side_effect=tampered_post_cp_inspect),
            patch("registry_recovery.build_owner_logical_summary", side_effect=fail_if_summary_called),
        ):
            with self.assertRaises(rr.IntegrityVerificationError) as ctx_cp:
                rr.recover_registry_option_b(
                    db_path=db_b,
                    expected_hashes=_expected_hashes_for_dir(db_b, conv_b),
                    conversations_db_path=conv_b,
                    backup_dir=b_post_cp,
                )
        self.assertIn("Post-checkpoint logical registry fingerprint diverged", str(ctx_cp.exception))
        self.assertFalse(summary_called)
        self.assertEqual(inspect_maintenance_marker(db_b.parent).state, OPTION_B_PENDING)  # type: ignore[union-attr]
        # Lock released cleanly after failure
        with DataDirInstanceLock(data_dir=db_b.parent) as lock_after_cp:
            self.assertTrue(lock_after_cp.is_locked)

        # Case C: Altered post-close immutable fingerprint causes fail-closed IntegrityVerificationError & lock cleanup
        db_c, conv_c, b_post_close = _make_clean_pop_dir("post_close")
        call_idx = 0

        def tampered_post_close_only(c, **kwargs):
            nonlocal call_idx
            call_idx += 1
            rep = orig_inspect(c, **kwargs)
            if call_idx == 2:  # second call happens inside build_owner_logical_summary on ?mode=ro&immutable=1
                return rr.IntegrityReport(
                    journal_mode=rep.journal_mode,
                    user_version=rep.user_version,
                    quick_check_ok=rep.quick_check_ok,
                    integrity_ok=rep.integrity_ok,
                    foreign_key_violations=rep.foreign_key_violations,
                    table_counts=rep.table_counts,
                    logical_digest_sha256="F" * 64,
                )
            return rep

        with patch("registry_recovery.inspect_sqlite_integrity", side_effect=tampered_post_close_only):
            with self.assertRaises(rr.IntegrityVerificationError) as ctx_ro:
                rr.recover_registry_option_b(
                    db_path=db_c,
                    expected_hashes=_expected_hashes_for_dir(db_c, conv_c),
                    conversations_db_path=conv_c,
                    backup_dir=b_post_close,
                )
        self.assertIn("Post-close immutable verification logical digest diverged", str(ctx_ro.exception))
        self.assertEqual(inspect_maintenance_marker(db_c.parent).state, OPTION_B_PENDING)  # type: ignore[union-attr]
        with DataDirInstanceLock(data_dir=db_c.parent) as lock_after_ro:
            self.assertTrue(lock_after_ro.is_locked)

        # Case D: SQLite DatabaseError during pre-checkpoint fingerprint collection fails cleanly & releases lock
        db_d, conv_d, b_db_err = _make_clean_pop_dir("dberr")
        with patch.object(
            rr,
            "capture_logical_registry_snapshot",
            side_effect=sqlite3.DatabaseError("Simulated SQLite read failure"),
        ):
            with self.assertRaises(rr.IntegrityVerificationError):
                rr.recover_registry_option_b(
                    db_path=db_d,
                    expected_hashes=_expected_hashes_for_dir(db_d, conv_d),
                    conversations_db_path=conv_d,
                    backup_dir=b_db_err,
                )
        with DataDirInstanceLock(data_dir=db_d.parent) as lock_after_err:
            self.assertTrue(lock_after_err.is_locked)

    def _assert_startup_refused(
        self,
        work_dir: Path,
        *,
        expected_lifespan_exc: type[Exception] | tuple[type[Exception], ...] = MaintenanceIncompleteError,
    ) -> None:
        old_env = os.environ.get(ENV_DATA_DIR)
        os.environ[ENV_DATA_DIR] = str(work_dir)
        main.app.state.instance_lock = None
        main.app.state.storage_paths = None
        try:
            async def _boot() -> None:
                async with main.lifespan(main.app):
                    raise AssertionError("App started unexpectedly despite maintenance marker!")
            with self.assertRaises(expected_lifespan_exc):
                asyncio.run(_boot())
            with self.assertRaises(MaintenanceIncompleteError):
                model_registry.get_connection(work_dir / "model_registry.db")
            with self.assertRaises(MaintenanceIncompleteError):
                conversation_storage.get_connection(work_dir / "conversations.db")
        finally:
            if old_env is None:
                os.environ.pop(ENV_DATA_DIR, None)
            else:
                os.environ[ENV_DATA_DIR] = old_env

    def _assert_startup_ok(self, work_dir: Path) -> None:
        old_env = os.environ.get(ENV_DATA_DIR)
        os.environ[ENV_DATA_DIR] = str(work_dir)
        main.app.state.instance_lock = None
        main.app.state.storage_paths = None
        try:
            async def _boot() -> None:
                async with main.lifespan(main.app):
                    pass
            asyncio.run(_boot())
        finally:
            if old_env is None:
                os.environ.pop(ENV_DATA_DIR, None)
            else:
                os.environ[ENV_DATA_DIR] = old_env

    def _build_live_fixture(
        self,
        name: str,
        *,
        populate_wal: bool = True,
    ) -> tuple[Path, Path, Path, Path, str]:
        w_dir = self.root / name
        w_dir.mkdir()
        db_p = w_dir / "model_registry.db"
        conv_p = w_dir / "conversations.db"
        _create_synthetic_conversations_db(conv_p)
        src_tmp = self.root / f"{name}_src"
        src_tmp.mkdir()
        c = _create_synthetic_wal_registry(src_tmp / "model_registry.db", populate_wal=populate_wal, leave_open=True)
        assert c is not None
        try:
            shutil.copy2(src_tmp / "model_registry.db", db_p)
            if (src_tmp / "model_registry.db-wal").exists():
                shutil.copy2(src_tmp / "model_registry.db-wal", Path(f"{db_p}-wal"))
            if (src_tmp / "model_registry.db-shm").exists():
                shutil.copy2(src_tmp / "model_registry.db-shm", Path(f"{db_p}-shm"))
        finally:
            c.close()
        b_dir = self.backup_root / f"bak_{name}"
        m_path = _backup_existing_files(b_dir, db_p, conv_p)
        return w_dir, db_p, conv_p, b_dir, rr.compute_file_sha256(m_path)

    def _write_synthetic_marker(
        self,
        work_dir: Path,
        *,
        db_path: Path,
        conv_path: Path,
        backup_dir: Path,
        manifest_sha256: str,
        operation_id: str,
        operation_type: str,
        state: str,
        verification_started: bool = False,
        expected_logical_digest_sha256: str | None = None,
        expected_table_counts: dict[str, int] | None = None,
    ) -> MaintenanceMarker:
        pre_exp = _expected_hashes_for_dir(db_path, conv_path)
        hash_map = {
            "model_registry.db": pre_exp.db_sha256,
            "model_registry.db-wal": str(pre_exp.wal_sha256),
            "model_registry.db-shm": str(pre_exp.shm_sha256),
            "conversations.db": str(pre_exp.conversations_sha256),
        }
        prefix = ".rollback" if operation_type == ROLLBACK_OPERATION_TYPE else ".option_b"
        return write_maintenance_marker_atomic(
            work_dir,
            MaintenanceMarker(
                schema_version=1,
                operation_id=operation_id,
                operation_type=operation_type,
                state=state,
                data_dir=str(work_dir),
                archive_dir=str(backup_dir),
                archive_manifest_sha256=manifest_sha256,
                stage_dir_name=f"{prefix}_stage.{operation_id}",
                quarantine_dir_name=f"{prefix}_quarantine.{operation_id}",
                expected_target_hashes=dict(hash_map),
                expected_pre_incident_hashes=dict(hash_map),
                conversations_action="preserve_unchanged",
                wal_mode_expected="zero_byte_wal",
                verification_started=verification_started,
                expected_logical_digest_sha256=expected_logical_digest_sha256,
                expected_table_counts=expected_table_counts,
                created_at_utc="2026-12-04T00:00:00Z",
                updated_at_utc="2026-12-04T00:00:00Z",
            ),
        )

    # 18. Maintenance marker gate, conv sidecars, interrupted Option B fail-closed & owner disposition (Phase 113S-5A1)
    def test_option_b_maintenance_gate_conv_sidecars_and_owner_disposition(self) -> None:
        _assert_startup_refused = self._assert_startup_refused
        _assert_startup_ok = self._assert_startup_ok
        _build_live_fixture = self._build_live_fixture

        # 18a. Existing valid, corrupt, and symlink/reparse markers reject Option B BEFORE sqlite3.connect & release lock
        for marker_case in ("valid_rollback", "valid_option_b_review", "corrupt_json", "reparse_stat"):
            with self.subTest(marker_case=marker_case):
                w_dir, db_p, conv_p, b_dir, m_sha = _build_live_fixture(f"m_{marker_case}", populate_wal=False)
                pre_exp = _expected_hashes_for_dir(db_p, conv_p)
                m_path = w_dir / MAINTENANCE_MARKER_FILENAME
                real_lstat = os.lstat

                if marker_case == "valid_rollback":
                    self._write_synthetic_marker(
                        w_dir,
                        db_path=db_p,
                        conv_path=conv_p,
                        backup_dir=b_dir,
                        manifest_sha256=m_sha,
                        operation_id="rollblock1234",
                        operation_type=ROLLBACK_OPERATION_TYPE,
                        state="STAGED_VERIFIED",
                    )
                elif marker_case == "valid_option_b_review":
                    self._write_synthetic_marker(
                        w_dir,
                        db_path=db_p,
                        conv_path=conv_p,
                        backup_dir=b_dir,
                        manifest_sha256=m_sha,
                        operation_id="optbblock1234",
                        operation_type=OPTION_B_OPERATION_TYPE,
                        state=OPTION_B_AWAITING_OWNER_REVIEW,
                        verification_started=True,
                        expected_logical_digest_sha256="A" * 64,
                        expected_table_counts={"models": 1},
                    )
                elif marker_case == "corrupt_json":
                    m_path.write_text("{corrupt_marker", encoding="utf-8")
                    rr.apply_and_verify_owner_acl(m_path)
                else:
                    m_path.write_text("{}", encoding="utf-8")
                    rr.apply_and_verify_owner_acl(m_path)

                class _FakeReparse:
                    def __init__(self, base: os.stat_result) -> None:
                        self.st_mode = base.st_mode
                        self.st_size = base.st_size
                        self.st_file_attributes = (getattr(base, "st_file_attributes", 0) or 0) | 0x400

                def _fake_lstat(p_arg, *a, **kw):
                    st = real_lstat(p_arg, *a, **kw)
                    if marker_case == "reparse_stat" and Path(p_arg) == m_path:
                        return _FakeReparse(st)
                    return st

                with (
                    patch("os.lstat", side_effect=_fake_lstat),
                    patch("registry_recovery.sqlite3.connect", side_effect=AssertionError("SQLite opened despite marker!")),
                ):
                    with self.assertRaises(MaintenanceIncompleteError):
                        rr.recover_registry_option_b(
                            db_path=db_p,
                            expected_hashes=pre_exp,
                            conversations_db_path=conv_p,
                            backup_dir=b_dir,
                        )
                # Lock was released cleanly despite failure
                with DataDirInstanceLock(data_dir=w_dir) as check_lock:
                    self.assertTrue(check_lock.is_locked)

        # 18b. Unexpected conversations.db-wal / -shm rejects Option B BEFORE sqlite3.connect & releases lock
        for sidecar_suffix in ("-wal", "-shm"):
            with self.subTest(conv_sidecar=sidecar_suffix):
                w_dir, db_p, conv_p, b_dir, _ = _build_live_fixture(f"cs_{sidecar_suffix[1:]}", populate_wal=False)
                pre_exp = _expected_hashes_for_dir(db_p, conv_p)
                side_p = Path(f"{conv_p}{sidecar_suffix}")
                side_p.write_bytes(b"WAL_OR_SHM_DATA" if sidecar_suffix == "-wal" else b"\x00" * 32768)
                with patch("registry_recovery.sqlite3.connect", side_effect=AssertionError("SQLite opened despite conv sidecar!")):
                    with self.assertRaises(rr.RecoverySafetyError):
                        rr.recover_registry_option_b(
                            db_path=db_p,
                            expected_hashes=pre_exp,
                            conversations_db_path=conv_p,
                            backup_dir=b_dir,
                        )
                self.assertFalse((w_dir / MAINTENANCE_MARKER_FILENAME).exists())
                with DataDirInstanceLock(data_dir=w_dir) as check_lock:
                    self.assertTrue(check_lock.is_locked)

        # 18c. Successful Option B retains logical parity & blocks startup until owner-controlled finalize-option-b CLI
        w_ok, db_ok, conv_ok, b_ok, m_sha_ok = _build_live_fixture("optb_finalize", populate_wal=True)
        pre_ok = _expected_hashes_for_dir(db_ok, conv_ok)
        res_ok = rr.recover_registry_option_b(
            db_path=db_ok,
            expected_hashes=pre_ok,
            conversations_db_path=conv_ok,
            backup_dir=b_ok,
        )
        self.assertEqual(res_ok.pre_checkpoint_logical_digest_sha256, res_ok.integrity.logical_digest_sha256)
        self.assertEqual(res_ok.owner_summary.logical_digest_sha256, res_ok.integrity.logical_digest_sha256)
        self.assertEqual(res_ok.maintenance_marker_state, OPTION_B_AWAITING_OWNER_REVIEW)
        self.assertTrue(res_ok.marker_retained_for_owner_review)
        # Normal startup & DB opens stay blocked until explicit owner disposition
        _assert_startup_refused(w_ok)

        # Missing/wrong operation_id or digest fails finalization safely without clearing marker
        post_ok = _expected_hashes_for_dir(db_ok, conv_ok)
        with self.assertRaises(rr.RecoverySafetyError):
            rr.finalize_option_b_recovery(
                db_path=db_ok,
                conversations_db_path=conv_ok,
                backup_dir=b_ok,
                expected_manifest_sha256=m_sha_ok,
                expected_post_hashes=post_ok,
                expected_operation_id="wrongopid1234",
                expected_logical_digest_sha256=res_ok.integrity.logical_digest_sha256,
            )
        self.assertIsNotNone(inspect_maintenance_marker(w_ok))

        # Owner-controlled completion via CLI `--mode finalize-option-b` succeeds and clears marker
        env_ok = isolated_subprocess_env(data_dir=w_ok, require_isolated="1")
        fin_cli = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "registry_recovery.py"),
                "--mode",
                "finalize-option-b",
                "--db-path",
                str(db_ok),
                "--expected-db-sha256",
                post_ok.db_sha256,
                "--expected-wal-sha256",
                str(post_ok.wal_sha256),
                "--expected-shm-sha256",
                str(post_ok.shm_sha256),
                "--conversations-db-path",
                str(conv_ok),
                "--expected-conversations-sha256",
                str(post_ok.conversations_sha256),
                "--backup-dir",
                str(b_ok),
                "--expected-manifest-sha256",
                m_sha_ok,
                "--expected-operation-id",
                res_ok.operation_id,
                "--expected-logical-digest-sha256",
                res_ok.integrity.logical_digest_sha256,
            ],
            cwd=str(BACKEND_DIR),
            env=env_ok,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(fin_cli.returncode, 0, fin_cli.stderr)
        fin_payload = json.loads(fin_cli.stdout)
        self.assertTrue(fin_payload["marker_cleared"])
        self.assertEqual(fin_payload["previous_marker_state"], OPTION_B_AWAITING_OWNER_REVIEW)
        self.assertFalse((w_ok / MAINTENANCE_MARKER_FILENAME).exists())
        _assert_startup_ok(w_ok)

        # 18d. Interrupted Option B AFTER SQLite checkpoint mutates live DB cannot be finalized, blocks startup, and resolves via rollback
        w_int, db_int, conv_int, b_int, m_sha_int = _build_live_fixture("optb_interrupt_rb", populate_wal=True)
        pre_int = _expected_hashes_for_dir(db_int, conv_int)

        class _CrashOptB(RuntimeError):
            pass

        with self.assertRaises(_CrashOptB):
            rr.recover_registry_option_b(
                db_path=db_int,
                expected_hashes=pre_int,
                conversations_db_path=conv_int,
                backup_dir=b_int,
                fault_hook=lambda p: (_ for _ in ()).throw(_CrashOptB(p)) if p == "after_option_b_checkpoint_before_verify" else None,
            )

        # Marker persists in OPTION_B_PENDING even though checkpoint mutated live SQLite bytes
        m_int = inspect_maintenance_marker(w_int)
        assert m_int is not None
        self.assertEqual(m_int.state, OPTION_B_PENDING)
        _assert_startup_refused(w_int)

        # Cannot clear OPTION_B_PENDING via finalize-option-b even if caller guesses current post-hashes
        live_after_crash = _expected_hashes_for_dir(db_int, conv_int)
        with self.assertRaises(rr.RecoverySafetyError):
            rr.finalize_option_b_recovery(
                db_path=db_int,
                conversations_db_path=conv_int,
                backup_dir=b_int,
                expected_manifest_sha256=m_sha_int,
                expected_post_hashes=live_after_crash,
                expected_operation_id=m_int.operation_id,
                expected_logical_digest_sha256="A" * 64,
            )
        self.assertEqual(inspect_maintenance_marker(w_int).state, OPTION_B_PENDING)  # type: ignore[union-attr]

        # Authorized rollback cleanly restores interrupted Option B back to preserved incident bytes & WAL
        env_int = isolated_subprocess_env(data_dir=w_int, require_isolated="1")
        rb_cli = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "registry_recovery.py"),
                "--mode",
                "rollback",
                "--db-path",
                str(db_int),
                "--expected-db-sha256",
                live_after_crash.db_sha256,
                "--expected-wal-sha256",
                str(live_after_crash.wal_sha256),
                "--expected-shm-sha256",
                str(live_after_crash.shm_sha256),
                "--conversations-db-path",
                str(conv_int),
                "--expected-conversations-sha256",
                str(live_after_crash.conversations_sha256),
                "--backup-dir",
                str(b_int),
                "--expected-manifest-sha256",
                m_sha_int,
                "--expected-operation-id",
                m_int.operation_id,
            ],
            cwd=str(BACKEND_DIR),
            env=env_int,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(rb_cli.returncode, 0, rb_cli.stderr)
        rb_payload = json.loads(rb_cli.stdout)
        self.assertTrue(rb_payload["marker_cleared"])
        self.assertEqual(rb_payload["recovered_from_state"], OPTION_B_PENDING)
        self.assertTrue(rb_payload["conversations_unchanged"])
        self.assertFalse((w_int / MAINTENANCE_MARKER_FILENAME).exists())
        _assert_startup_ok(w_int)

        # 18e. Completed Option B awaiting review can ALSO be rejected and rolled back cleanly by owner
        w_rej, db_rej, conv_rej, b_rej, m_sha_rej = _build_live_fixture("optb_reject_rb", populate_wal=True)
        pre_rej = _expected_hashes_for_dir(db_rej, conv_rej)
        res_rej = rr.recover_registry_option_b(
            db_path=db_rej,
            expected_hashes=pre_rej,
            conversations_db_path=conv_rej,
            backup_dir=b_rej,
        )
        self.assertEqual(res_rej.maintenance_marker_state, OPTION_B_AWAITING_OWNER_REVIEW)
        live_rej = _expected_hashes_for_dir(db_rej, conv_rej)
        rb_rej = rr.rollback_registry_crash_safe(
            db_path=db_rej,
            conversations_db_path=conv_rej,
            archive_dir=b_rej,
            expected_manifest_sha256=m_sha_rej,
            expected_live_hashes=live_rej,
            expected_operation_id=res_rej.operation_id,
        )
        self.assertTrue(rb_rej.marker_cleared)
        self.assertEqual(rb_rej.recovered_from_state, OPTION_B_AWAITING_OWNER_REVIEW)
        _assert_startup_ok(w_rej)

    def _assert_lock_released(self, work_dir: Path) -> None:
        with DataDirInstanceLock(data_dir=work_dir) as check_lock:
            self.assertTrue(check_lock.is_locked)

    def _run_recovery_cli(
        self,
        *,
        data_dir: Path,
        args: list[str],
    ) -> subprocess.CompletedProcess[str]:
        env = isolated_subprocess_env(data_dir=data_dir, require_isolated="1")
        return subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "registry_recovery.py"), *args],
            cwd=str(BACKEND_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def _reparse_lstat_patch(self, target_path: Path):
        real_lstat = os.lstat

        class _FakeReparse:
            def __init__(self, base: os.stat_result) -> None:
                self.st_mode = base.st_mode
                self.st_size = base.st_size
                self.st_file_attributes = (getattr(base, "st_file_attributes", 0) or 0) | 0x400

        def _fake_lstat(p_arg, *a, **kw):
            st = real_lstat(p_arg, *a, **kw)
            if os.path.normcase(os.path.abspath(str(p_arg))) == os.path.normcase(os.path.abspath(str(target_path))):
                return _FakeReparse(st)
            return st

        return patch("os.lstat", side_effect=_fake_lstat)

    def _build_option_b_review_fixture(
        self,
        name: str,
    ) -> tuple[Path, Path, Path, Path, str, rr.OptionBRecoveryResult, rr.ExpectedIncidentHashes]:
        w_dir, db_p, conv_p, b_dir, m_sha = self._build_live_fixture(name, populate_wal=True)
        pre_hashes = _expected_hashes_for_dir(db_p, conv_p)
        res = rr.recover_registry_option_b(
            db_path=db_p,
            expected_hashes=pre_hashes,
            conversations_db_path=conv_p,
            backup_dir=b_dir,
        )
        self.assertEqual(res.maintenance_marker_state, OPTION_B_AWAITING_OWNER_REVIEW)
        return w_dir, db_p, conv_p, b_dir, m_sha, res, _expected_hashes_for_dir(db_p, conv_p)

    def _build_sidecar_free_fixture(
        self,
        name: str,
    ) -> tuple[Path, Path, Path, Path, str]:
        w_dir = self.root / name
        w_dir.mkdir()
        db_p = w_dir / "model_registry.db"
        conv_p = w_dir / "conversations.db"
        _create_synthetic_conversations_db(conv_p)
        _create_synthetic_wal_registry(db_p, populate_wal=False, leave_open=False)
        self.assertFalse(Path(f"{db_p}-wal").exists())
        self.assertFalse(Path(f"{db_p}-shm").exists())
        b_dir = self.backup_root / f"bak_{name}"
        m_path = _backup_existing_files(b_dir, db_p, conv_p)
        return w_dir, db_p, conv_p, b_dir, rr.compute_file_sha256(m_path)

    def _expected_archive_integrity(self, name: str, b_dir: Path) -> rr.IntegrityReport:
        ref_dir = self.root / f"ref_int_{name}"
        ref_dir.mkdir(exist_ok=True)
        for fname in ("model_registry.db", "model_registry.db-wal", "model_registry.db-shm"):
            src = b_dir / fname
            if src.exists():
                shutil.copy2(src, ref_dir / fname)
        integrity, wal_after, _ = rr._run_wal_aware_live_integrity(
            ref_dir / "model_registry.db",
            expected_user_version=1,
            verify_registry_tables=True,
        )
        self.assertEqual(wal_after, 0)
        return integrity

    # 19. Option A enforces assert_no_incomplete_maintenance before mutation and under DataDirInstanceLock (Phase 113S-5A3)
    def test_option_a_enforces_maintenance_gate_before_and_under_lock(self) -> None:
        orig_dir = self.root / "opt_a_gate_orig"
        orig_dir.mkdir()
        orig_db = orig_dir / "model_registry.db"
        model_registry.initialize_registry(orig_db)
        orig_hash = rr.compute_file_sha256(orig_db)

        marker_cases = (
            "option_b_pending",
            "option_b_review",
            "rollback_incomplete",
            "corrupt_json",
            "reparse_stat",
        )
        for marker_case in marker_cases:
            with self.subTest(marker_case=marker_case):
                w_dir, db_p, conv_p, b_dir, m_sha = self._build_sidecar_free_fixture(
                    f"opt_a_gate_{marker_case}",
                )
                self.assertFalse(Path(f"{db_p}-wal").exists())
                self.assertFalse(Path(f"{db_p}-shm").exists())
                pre_inc = _expected_hashes_for_dir(db_p, conv_p)
                m_path = w_dir / MAINTENANCE_MARKER_FILENAME

                if marker_case == "option_b_pending":
                    self._write_synthetic_marker(
                        w_dir,
                        db_path=db_p,
                        conv_path=conv_p,
                        backup_dir=b_dir,
                        manifest_sha256=m_sha,
                        operation_id="optapend1234",
                        operation_type=OPTION_B_OPERATION_TYPE,
                        state=OPTION_B_PENDING,
                    )
                elif marker_case == "option_b_review":
                    self._write_synthetic_marker(
                        w_dir,
                        db_path=db_p,
                        conv_path=conv_p,
                        backup_dir=b_dir,
                        manifest_sha256=m_sha,
                        operation_id="optarev12345",
                        operation_type=OPTION_B_OPERATION_TYPE,
                        state=OPTION_B_AWAITING_OWNER_REVIEW,
                        verification_started=True,
                        expected_logical_digest_sha256="A" * 64,
                        expected_table_counts={"models": 1},
                    )
                elif marker_case == "rollback_incomplete":
                    self._write_synthetic_marker(
                        w_dir,
                        db_path=db_p,
                        conv_path=conv_p,
                        backup_dir=b_dir,
                        manifest_sha256=m_sha,
                        operation_id="optaroll1234",
                        operation_type=ROLLBACK_OPERATION_TYPE,
                        state="STAGED_VERIFIED",
                    )
                elif marker_case == "corrupt_json":
                    m_path.write_text("{corrupt_option_a_marker", encoding="utf-8")
                    rr.apply_and_verify_owner_acl(m_path)
                else:
                    self._write_synthetic_marker(
                        w_dir,
                        db_path=db_p,
                        conv_path=conv_p,
                        backup_dir=b_dir,
                        manifest_sha256=m_sha,
                        operation_id="optarep12345",
                        operation_type=OPTION_B_OPERATION_TYPE,
                        state=OPTION_B_PENDING,
                    )

                db_before = rr.compute_file_sha256(db_p)
                conv_before = rr.compute_file_sha256(conv_p)
                marker_before = m_path.read_bytes()

                lstat_ctx = (
                    self._reparse_lstat_patch(m_path)
                    if marker_case == "reparse_stat"
                    else contextlib.nullcontext()
                )
                with (
                    lstat_ctx,
                    patch("registry_recovery.sqlite3.connect", side_effect=AssertionError("Option A opened SQLite despite marker!")),
                ):
                    with self.assertRaises(MaintenanceIncompleteError):
                        rr.restore_registry_option_a(
                            db_path=db_p,
                            verified_original_backup_file=orig_db,
                            expected_original_sha256=orig_hash,
                            expected_incident_hashes=pre_inc,
                            preservation_backup_dir=b_dir,
                            conversations_db_path=conv_p,
                        )
                    self._assert_startup_refused(
                        w_dir,
                        expected_lifespan_exc=(
                            (MaintenanceIncompleteError, config.DataDirConfigError)
                            if marker_case == "reparse_stat"
                            else MaintenanceIncompleteError
                        ),
                    )

                self.assertEqual(rr.compute_file_sha256(db_p), db_before)
                self.assertEqual(rr.compute_file_sha256(conv_p), conv_before)
                self.assertEqual(m_path.read_bytes(), marker_before)
                self._assert_lock_released(w_dir)

        # Boundary 2: Marker appearing concurrently right before lock hold is caught under lock BEFORE staging/replacing
        w_toctou, db_toctou, conv_toctou, b_toctou, m_sha_toctou = self._build_sidecar_free_fixture(
            "opt_a_toctou",
        )
        pre_toctou = _expected_hashes_for_dir(db_toctou, conv_toctou)
        db_toctou_before = rr.compute_file_sha256(db_toctou)
        conv_toctou_before = rr.compute_file_sha256(conv_toctou)
        orig_acquire = DataDirInstanceLock.acquire
        orig_replace = os.replace
        orig_connect = sqlite3.connect
        injected = False
        marker_written = False

        def _acquire_then_inject_marker(lock_self: DataDirInstanceLock) -> DataDirInstanceLock:
            nonlocal injected, marker_written
            acquired = orig_acquire(lock_self)
            if not injected and lock_self.data_dir == config.validate_storage_path(
                w_toctou, allow_memory=False, expect_dir=True
            ):
                injected = True
                self._write_synthetic_marker(
                    w_toctou,
                    db_path=db_toctou,
                    conv_path=conv_toctou,
                    backup_dir=b_toctou,
                    manifest_sha256=m_sha_toctou,
                    operation_id="toctouoptb12",
                    operation_type=OPTION_B_OPERATION_TYPE,
                    state=OPTION_B_PENDING,
                )
                marker_written = True
            return acquired

        def _forbid_replace_after_marker(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
            if marker_written:
                raise AssertionError("Must not replace under-lock marker!")
            orig_replace(src, dst)

        def _forbid_connect_after_marker(*args, **kwargs):
            if marker_written:
                raise AssertionError("Must not open SQLite after under-lock marker!")
            return orig_connect(*args, **kwargs)

        with (
            patch.object(DataDirInstanceLock, "acquire", autospec=True, side_effect=_acquire_then_inject_marker),
            patch("registry_recovery.shutil.copyfile", side_effect=AssertionError("Must not stage under-lock marker!")),
            patch("registry_recovery.os.replace", side_effect=_forbid_replace_after_marker),
            patch("registry_recovery.sqlite3.connect", side_effect=_forbid_connect_after_marker),
        ):
            with self.assertRaises(MaintenanceIncompleteError):
                rr.restore_registry_option_a(
                    db_path=db_toctou,
                    verified_original_backup_file=orig_db,
                    expected_original_sha256=orig_hash,
                    expected_incident_hashes=pre_toctou,
                    preservation_backup_dir=b_toctou,
                    conversations_db_path=conv_toctou,
                )
        self.assertTrue(injected)
        self.assertTrue(marker_written)
        m_toctou = inspect_maintenance_marker(w_toctou)
        assert m_toctou is not None
        self.assertEqual(m_toctou.state, OPTION_B_PENDING)
        self.assertEqual(rr.compute_file_sha256(db_toctou), db_toctou_before)
        self.assertEqual(rr.compute_file_sha256(conv_toctou), conv_toctou_before)
        self._assert_lock_released(w_toctou)
        self._assert_startup_refused(w_toctou)

        # CLI `--mode option-a` also enforces marker rejection & preserves marker/DB/lock
        w_cli, db_cli, conv_cli, b_cli, m_sha_cli = self._build_sidecar_free_fixture("opt_a_cli_gate")
        pre_cli = _expected_hashes_for_dir(db_cli, conv_cli)
        self._write_synthetic_marker(
            w_cli,
            db_path=db_cli,
            conv_path=conv_cli,
            backup_dir=b_cli,
            manifest_sha256=m_sha_cli,
            operation_id="optacli12345",
            operation_type=OPTION_B_OPERATION_TYPE,
            state=OPTION_B_AWAITING_OWNER_REVIEW,
            verification_started=True,
            expected_logical_digest_sha256="A" * 64,
            expected_table_counts={"models": 1},
        )
        m_cli_bytes = (w_cli / MAINTENANCE_MARKER_FILENAME).read_bytes()
        cli_proc = self._run_recovery_cli(
            data_dir=w_cli,
            args=[
                "--mode",
                "option-a",
                "--db-path",
                str(db_cli),
                "--expected-db-sha256",
                pre_cli.db_sha256,
                "--expected-wal-sha256",
                str(pre_cli.wal_sha256),
                "--expected-shm-sha256",
                str(pre_cli.shm_sha256),
                "--conversations-db-path",
                str(conv_cli),
                "--expected-conversations-sha256",
                str(pre_cli.conversations_sha256),
                "--backup-dir",
                str(b_cli),
                "--original-backup-file",
                str(orig_db),
                "--expected-original-sha256",
                orig_hash,
            ],
        )
        self.assertNotEqual(cli_proc.returncode, 0)
        self.assertIn("MaintenanceIncompleteError", cli_proc.stderr)
        self.assertEqual((w_cli / MAINTENANCE_MARKER_FILENAME).read_bytes(), m_cli_bytes)
        self.assertEqual(rr.compute_file_sha256(db_cli), pre_cli.db_sha256)
        self.assertEqual(rr.compute_file_sha256(conv_cli), pre_cli.conversations_sha256)
        self._assert_lock_released(w_cli)
        self._assert_startup_refused(w_cli)

    # 20. Finalize Option B negative contracts, tamper detection, altered markers, and CLI flag checks (Phase 113S-5A3)
    def test_finalize_option_b_negative_contracts_and_cli_errors(self) -> None:
        w_ok, db_ok, conv_ok, b_ok, m_sha_ok, res_ok, post_ok = self._build_option_b_review_fixture("fin_neg_ok")
        self.assertEqual(post_ok.wal_sha256, rr.SIDECAR_ABSENT)
        m_bytes_ok = (w_ok / MAINTENANCE_MARKER_FILENAME).read_bytes()
        alt_b_dir = self.backup_root / "fin_neg_alt_backup"
        alt_m_sha = rr.compute_file_sha256(_backup_existing_files(alt_b_dir, db_ok, conv_ok))

        api_rejections: list[tuple[str, type[Exception], dict[str, object]]] = [
            (
                "wrong_operation_id",
                rr.RecoverySafetyError,
                {"expected_operation_id": "wrongopid1234"},
            ),
            (
                "wrong_logical_digest",
                rr.IntegrityVerificationError,
                {"expected_logical_digest_sha256": "A" * 64},
            ),
            (
                "wrong_post_db_hash",
                rr.HashVerificationError,
                {
                    "expected_post_hashes": rr.ExpectedIncidentHashes(
                        db_sha256="B" * 64,
                        wal_sha256=post_ok.wal_sha256,
                        shm_sha256=post_ok.shm_sha256,
                        conversations_sha256=post_ok.conversations_sha256,
                    )
                },
            ),
            (
                "wrong_post_wal_expectation",
                rr.HashVerificationError,
                {
                    "expected_post_hashes": rr.ExpectedIncidentHashes(
                        db_sha256=post_ok.db_sha256,
                        wal_sha256="E" * 64,
                        shm_sha256=post_ok.shm_sha256,
                        conversations_sha256=post_ok.conversations_sha256,
                    )
                },
            ),
            (
                "wrong_post_shm_expectation",
                rr.HashVerificationError,
                {
                    "expected_post_hashes": rr.ExpectedIncidentHashes(
                        db_sha256=post_ok.db_sha256,
                        wal_sha256=post_ok.wal_sha256,
                        shm_sha256="C" * 64,
                        conversations_sha256=post_ok.conversations_sha256,
                    )
                },
            ),
            (
                "wrong_backup_dir",
                rr.BackupVerificationError,
                {"backup_dir": alt_b_dir, "expected_manifest_sha256": alt_m_sha},
            ),
            (
                "wrong_manifest_sha",
                rr.BackupVerificationError,
                {"expected_manifest_sha256": "D" * 64},
            ),
        ]

        for label, exc_cls, overrides in api_rejections:
            with self.subTest(api_rejection=label):
                kwargs: dict[str, object] = {
                    "db_path": db_ok,
                    "conversations_db_path": conv_ok,
                    "backup_dir": b_ok,
                    "expected_manifest_sha256": m_sha_ok,
                    "expected_post_hashes": post_ok,
                    "expected_operation_id": res_ok.operation_id,
                    "expected_logical_digest_sha256": res_ok.integrity.logical_digest_sha256,
                }
                kwargs.update(overrides)
                with self.assertRaises(exc_cls):
                    rr.finalize_option_b_recovery(**kwargs)  # type: ignore[arg-type]
                self.assertEqual((w_ok / MAINTENANCE_MARKER_FILENAME).read_bytes(), m_bytes_ok)
                self._assert_lock_released(w_ok)
                self._assert_startup_refused(w_ok)
                verify_production_files_unchanged(self._prod_before)

        # Missing required CLI flags rejected cleanly without clearing marker
        base_cli_flags = {
            "--db-path": str(db_ok),
            "--expected-db-sha256": post_ok.db_sha256,
            "--expected-wal-sha256": str(post_ok.wal_sha256),
            "--expected-shm-sha256": str(post_ok.shm_sha256),
            "--conversations-db-path": str(conv_ok),
            "--expected-conversations-sha256": str(post_ok.conversations_sha256),
            "--backup-dir": str(b_ok),
            "--expected-manifest-sha256": m_sha_ok,
            "--expected-operation-id": res_ok.operation_id,
            "--expected-logical-digest-sha256": res_ok.integrity.logical_digest_sha256,
        }
        for omitted_flag in ("--expected-operation-id", "--expected-logical-digest-sha256", "--expected-db-sha256"):
            with self.subTest(omitted_cli_flag=omitted_flag):
                cli_args = ["--mode", "finalize-option-b"]
                for flag_name, flag_val in base_cli_flags.items():
                    if flag_name != omitted_flag:
                        cli_args.extend([flag_name, flag_val])
                proc = self._run_recovery_cli(data_dir=w_ok, args=cli_args)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("requires explicit flags", proc.stderr)
                self.assertEqual((w_ok / MAINTENANCE_MARKER_FILENAME).read_bytes(), m_bytes_ok)
                self._assert_lock_released(w_ok)
                self._assert_startup_refused(w_ok)

        # Valid CLI invocation clears the untouched reviewed marker afterward
        valid_cli_args = ["--mode", "finalize-option-b"]
        for flag_name, flag_val in base_cli_flags.items():
            valid_cli_args.extend([flag_name, flag_val])
        ok_proc = self._run_recovery_cli(data_dir=w_ok, args=valid_cli_args)
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
        self.assertFalse((w_ok / MAINTENANCE_MARKER_FILENAME).exists())
        self._assert_startup_ok(w_ok)

        # Modified live registry bytes after review are rejected regardless of caller hash input
        w_t, db_t, conv_t, b_t, m_sha_t, res_t, post_t = self._build_option_b_review_fixture("fin_live_tamper")
        with open(db_t, "ab") as tf:
            tf.write(b"LIVE_TAMPER_BYTES")
        tampered_hashes = _expected_hashes_for_dir(db_t, conv_t)
        m_bytes_t = (w_t / MAINTENANCE_MARKER_FILENAME).read_bytes()
        for supplied_hashes in (post_t, tampered_hashes):
            with self.assertRaises(rr.HashVerificationError):
                rr.finalize_option_b_recovery(
                    db_path=db_t,
                    conversations_db_path=conv_t,
                    backup_dir=b_t,
                    expected_manifest_sha256=m_sha_t,
                    expected_post_hashes=supplied_hashes,
                    expected_operation_id=res_t.operation_id,
                    expected_logical_digest_sha256=res_t.integrity.logical_digest_sha256,
                )
        self.assertEqual((w_t / MAINTENANCE_MARKER_FILENAME).read_bytes(), m_bytes_t)
        self._assert_lock_released(w_t)
        self._assert_startup_refused(w_t)

        # Non-empty WAL delta after review is rejected cleanly
        w_w, db_w, conv_w, b_w, m_sha_w, res_w, post_w = self._build_option_b_review_fixture("fin_wal_tamper")
        wal_stage_dir = self.root / "fin_wal_stage"
        wal_stage_dir.mkdir()
        conn_w = _create_synthetic_wal_registry(wal_stage_dir / "model_registry.db", populate_wal=True, leave_open=True)
        assert conn_w is not None
        try:
            shutil.copy2(wal_stage_dir / "model_registry.db-wal", Path(f"{db_w}-wal"))
            shutil.copy2(wal_stage_dir / "model_registry.db-shm", Path(f"{db_w}-shm"))
        finally:
            conn_w.close()
        with self.assertRaises(rr.HashVerificationError):
            rr.finalize_option_b_recovery(
                db_path=db_w,
                conversations_db_path=conv_w,
                backup_dir=b_w,
                expected_manifest_sha256=m_sha_w,
                expected_post_hashes=post_w,
                expected_operation_id=res_w.operation_id,
                expected_logical_digest_sha256=res_w.integrity.logical_digest_sha256,
            )
        self.assertIsNotNone(inspect_maintenance_marker(w_w))
        self._assert_lock_released(w_w)
        self._assert_startup_refused(w_w)

        # OPTION_B_PENDING rejected via both API and real CLI `--mode finalize-option-b`
        w_p, db_p, conv_p, b_p, m_sha_p = self._build_live_fixture("fin_pending_cli", populate_wal=True)
        pre_p = _expected_hashes_for_dir(db_p, conv_p)

        class _CrashPending(RuntimeError):
            pass

        with self.assertRaises(_CrashPending):
            rr.recover_registry_option_b(
                db_path=db_p,
                expected_hashes=pre_p,
                conversations_db_path=conv_p,
                backup_dir=b_p,
                fault_hook=lambda p: (_ for _ in ()).throw(_CrashPending(p))
                if p == "after_option_b_checkpoint_before_verify"
                else None,
            )
        m_pending = inspect_maintenance_marker(w_p)
        assert m_pending is not None
        self.assertEqual(m_pending.state, OPTION_B_PENDING)
        post_p = _expected_hashes_for_dir(db_p, conv_p)
        pend_cli = self._run_recovery_cli(
            data_dir=w_p,
            args=[
                "--mode",
                "finalize-option-b",
                "--db-path",
                str(db_p),
                "--expected-db-sha256",
                post_p.db_sha256,
                "--expected-wal-sha256",
                str(post_p.wal_sha256),
                "--expected-shm-sha256",
                str(post_p.shm_sha256),
                "--conversations-db-path",
                str(conv_p),
                "--expected-conversations-sha256",
                str(post_p.conversations_sha256),
                "--backup-dir",
                str(b_p),
                "--expected-manifest-sha256",
                m_sha_p,
                "--expected-operation-id",
                m_pending.operation_id,
                "--expected-logical-digest-sha256",
                "F" * 64,
            ],
        )
        self.assertNotEqual(pend_cli.returncode, 0)
        self.assertIn("unverified state", pend_cli.stderr)
        self.assertEqual(inspect_maintenance_marker(w_p).state, OPTION_B_PENDING)  # type: ignore[union-attr]
        self._assert_lock_released(w_p)
        self._assert_startup_refused(w_p)

        # Invalid, altered, missing, wrong-type, and reparse maintenance markers fail closed before clearance
        w_clean, db_clean, conv_clean, b_clean, m_sha_clean = self._build_live_fixture("fin_no_marker", populate_wal=False)
        clean_post = _expected_hashes_for_dir(db_clean, conv_clean)
        with self.assertRaises(rr.RecoverySafetyError):
            rr.finalize_option_b_recovery(
                db_path=db_clean,
                conversations_db_path=conv_clean,
                backup_dir=b_clean,
                expected_manifest_sha256=m_sha_clean,
                expected_post_hashes=clean_post,
                expected_operation_id="missingmarker1",
                expected_logical_digest_sha256="A" * 64,
            )
        self._assert_lock_released(w_clean)

        # Rollback marker instead of Option B marker rejected cleanly
        self._write_synthetic_marker(
            w_clean,
            db_path=db_clean,
            conv_path=conv_clean,
            backup_dir=b_clean,
            manifest_sha256=m_sha_clean,
            operation_id="rbmarkeronly12",
            operation_type=ROLLBACK_OPERATION_TYPE,
            state="STAGED_VERIFIED",
        )
        with self.assertRaises(rr.RecoverySafetyError):
            rr.finalize_option_b_recovery(
                db_path=db_clean,
                conversations_db_path=conv_clean,
                backup_dir=b_clean,
                expected_manifest_sha256=m_sha_clean,
                expected_post_hashes=clean_post,
                expected_operation_id="rbmarkeronly12",
                expected_logical_digest_sha256="A" * 64,
            )
        self._assert_lock_released(w_clean)
        self._assert_startup_refused(w_clean)

        # Altered digest inside marker JSON on disk rejected cleanly against live DB digest
        w_alt_m, db_alt_m, conv_alt_m, b_alt_m, m_sha_alt_m, res_alt_m, post_alt_m = self._build_option_b_review_fixture(
            "fin_altered_marker"
        )
        m_path_alt = w_alt_m / MAINTENANCE_MARKER_FILENAME
        payload_alt = json.loads(m_path_alt.read_text(encoding="utf-8"))
        payload_alt["expected_logical_digest_sha256"] = "E" * 64
        m_path_alt.write_text(json.dumps(payload_alt, indent=2), encoding="utf-8")
        rr.apply_and_verify_owner_acl(m_path_alt)
        with self.assertRaises(rr.IntegrityVerificationError):
            rr.finalize_option_b_recovery(
                db_path=db_alt_m,
                conversations_db_path=conv_alt_m,
                backup_dir=b_alt_m,
                expected_manifest_sha256=m_sha_alt_m,
                expected_post_hashes=post_alt_m,
                expected_operation_id=res_alt_m.operation_id,
                expected_logical_digest_sha256=res_alt_m.integrity.logical_digest_sha256,
            )
        self.assertTrue(m_path_alt.exists())
        self._assert_lock_released(w_alt_m)
        self._assert_startup_refused(w_alt_m)

        # Corrupt JSON marker and simulated reparse marker fail closed
        m_path_alt.write_text("{corrupt_finalize_marker", encoding="utf-8")
        rr.apply_and_verify_owner_acl(m_path_alt)
        with self.assertRaises(MaintenanceIncompleteError):
            rr.finalize_option_b_recovery(
                db_path=db_alt_m,
                conversations_db_path=conv_alt_m,
                backup_dir=b_alt_m,
                expected_manifest_sha256=m_sha_alt_m,
                expected_post_hashes=post_alt_m,
                expected_operation_id=res_alt_m.operation_id,
                expected_logical_digest_sha256=res_alt_m.integrity.logical_digest_sha256,
            )
        self._assert_lock_released(w_alt_m)
        self._assert_startup_refused(w_alt_m)

        self._write_synthetic_marker(
            w_alt_m,
            db_path=db_alt_m,
            conv_path=conv_alt_m,
            backup_dir=b_alt_m,
            manifest_sha256=m_sha_alt_m,
            operation_id=res_alt_m.operation_id,
            operation_type=OPTION_B_OPERATION_TYPE,
            state=OPTION_B_AWAITING_OWNER_REVIEW,
            verification_started=True,
            expected_logical_digest_sha256=res_alt_m.integrity.logical_digest_sha256,
            expected_table_counts=res_alt_m.integrity.table_counts,
        )
        with self._reparse_lstat_patch(m_path_alt):
            with self.assertRaises(MaintenanceIncompleteError):
                rr.finalize_option_b_recovery(
                    db_path=db_alt_m,
                    conversations_db_path=conv_alt_m,
                    backup_dir=b_alt_m,
                    expected_manifest_sha256=m_sha_alt_m,
                    expected_post_hashes=post_alt_m,
                    expected_operation_id=res_alt_m.operation_id,
                    expected_logical_digest_sha256=res_alt_m.integrity.logical_digest_sha256,
                )
        self._assert_lock_released(w_alt_m)

    # 21. Deterministic Option B marker-transition crashes stay fail-closed and allow rollback (Phase 113S-5A3)
    def test_option_b_fault_hooks_persist_pending_and_allow_rollback(self) -> None:
        class _CrashOptBHook(RuntimeError):
            pass

        for hook_name in (
            "after_option_b_marker_before_sqlite",
            "after_option_b_checkpoint_before_verify",
            "after_option_b_verify_before_review_marker",
        ):
            with self.subTest(fault_hook=hook_name):
                w_dir, db_p, conv_p, b_dir, m_sha = self._build_live_fixture(f"optb_hook_{hook_name}", populate_wal=True)
                orig_hashes = _expected_hashes_for_dir(db_p, conv_p)
                expected_orig_int = self._expected_archive_integrity(f"optb_hook_{hook_name}", b_dir)
                conv_sha = str(orig_hashes.conversations_sha256)

                with self.assertRaises(_CrashOptBHook):
                    rr.recover_registry_option_b(
                        db_path=db_p,
                        expected_hashes=orig_hashes,
                        conversations_db_path=conv_p,
                        backup_dir=b_dir,
                        fault_hook=lambda p, target=hook_name: (_ for _ in ()).throw(_CrashOptBHook(p))
                        if p == target
                        else None,
                    )

                marker = inspect_maintenance_marker(w_dir)
                assert marker is not None
                self.assertEqual(marker.operation_type, OPTION_B_OPERATION_TYPE)
                self.assertEqual(marker.state, OPTION_B_PENDING)
                self._assert_lock_released(w_dir)
                self._assert_startup_refused(w_dir)

                # No automatic baseline acceptance: blind re-run refused
                live_after_crash = _expected_hashes_for_dir(db_p, conv_p)
                with self.assertRaises(MaintenanceIncompleteError):
                    rr.recover_registry_option_b(
                        db_path=db_p,
                        expected_hashes=live_after_crash,
                        conversations_db_path=conv_p,
                        backup_dir=b_dir,
                    )

                # Finalize refused on OPTION_B_PENDING
                with self.assertRaises(rr.RecoverySafetyError):
                    rr.finalize_option_b_recovery(
                        db_path=db_p,
                        conversations_db_path=conv_p,
                        backup_dir=b_dir,
                        expected_manifest_sha256=m_sha,
                        expected_post_hashes=live_after_crash,
                        expected_operation_id=marker.operation_id,
                        expected_logical_digest_sha256="A" * 64,
                    )
                self.assertEqual(inspect_maintenance_marker(w_dir).state, OPTION_B_PENDING)  # type: ignore[union-attr]

                # Authorized rollback restores pre-Option-B baseline & unlocks startup
                rb = rr.rollback_registry_crash_safe(
                    db_path=db_p,
                    conversations_db_path=conv_p,
                    archive_dir=b_dir,
                    expected_manifest_sha256=m_sha,
                    expected_live_hashes=live_after_crash,
                    expected_operation_id=marker.operation_id,
                )
                self.assertTrue(rb.marker_cleared)
                self.assertEqual(rb.recovered_from_state, OPTION_B_PENDING)
                self.assertTrue(rb.conversations_unchanged)
                self.assertEqual(rb.integrity.logical_digest_sha256, expected_orig_int.logical_digest_sha256)
                self.assertEqual(rb.integrity.table_counts, expected_orig_int.table_counts)
                self.assertEqual(rb.post_wal_size, 0)
                self.assertEqual(rr.compute_file_sha256(conv_p), conv_sha)
                self.assertFalse((w_dir / MAINTENANCE_MARKER_FILENAME).exists())
                self._assert_lock_released(w_dir)
                self._assert_startup_ok(w_dir)

    # 22. Rollback transitions from OPTION_B_PENDING and OPTION_B_AWAITING_OWNER_REVIEW survive before/after_marker_creation crashes (Phase 113S-5A3)
    def test_option_b_to_rollback_transition_crashes_resume_and_fail_closed(self) -> None:
        class _TransitionCrash(RuntimeError):
            pass

        def _prepare_opt_b_source(label: str, source_state: str) -> tuple[Path, Path, Path, Path, str, rr.ExpectedIncidentHashes, str]:
            w_dir, db_p, conv_p, b_dir, m_sha = self._build_live_fixture(label, populate_wal=True)
            orig_hashes = _expected_hashes_for_dir(db_p, conv_p)
            if source_state == OPTION_B_PENDING:
                with self.assertRaises(_TransitionCrash):
                    rr.recover_registry_option_b(
                        db_path=db_p,
                        expected_hashes=orig_hashes,
                        conversations_db_path=conv_p,
                        backup_dir=b_dir,
                        fault_hook=lambda p: (_ for _ in ()).throw(_TransitionCrash(p))
                        if p == "after_option_b_checkpoint_before_verify"
                        else None,
                    )
                m_src = inspect_maintenance_marker(w_dir)
                assert m_src is not None
                opt_b_op_id = m_src.operation_id
            else:
                res = rr.recover_registry_option_b(
                    db_path=db_p,
                    expected_hashes=orig_hashes,
                    conversations_db_path=conv_p,
                    backup_dir=b_dir,
                )
                opt_b_op_id = res.operation_id
            return w_dir, db_p, conv_p, b_dir, m_sha, orig_hashes, opt_b_op_id

        for source_state in (OPTION_B_PENDING, OPTION_B_AWAITING_OWNER_REVIEW):
            for fault_point in ("before_marker_creation", "after_marker_creation"):
                with self.subTest(source_state=source_state, fault_point=fault_point):
                    w_dir, db_p, conv_p, b_dir, m_sha, orig_hashes, opt_b_op_id = _prepare_opt_b_source(
                        f"trans_{source_state}_{fault_point}",
                        source_state,
                    )
                    expected_orig_int = self._expected_archive_integrity(
                        f"trans_{source_state}_{fault_point}",
                        b_dir,
                    )
                    live_hashes = _expected_hashes_for_dir(db_p, conv_p)
                    conv_sha = str(orig_hashes.conversations_sha256)

                    with self.assertRaises(_TransitionCrash):
                        rr.rollback_registry_crash_safe(
                            db_path=db_p,
                            conversations_db_path=conv_p,
                            archive_dir=b_dir,
                            expected_manifest_sha256=m_sha,
                            expected_live_hashes=live_hashes,
                            expected_operation_id=opt_b_op_id,
                            fault_hook=lambda p, target=fault_point: (_ for _ in ()).throw(_TransitionCrash(p))
                            if p == target
                            else None,
                        )

                    # Zero marker-free window & startup stays blocked regardless of crash point
                    self.assertTrue((w_dir / MAINTENANCE_MARKER_FILENAME).exists())
                    m_after = inspect_maintenance_marker(w_dir)
                    assert m_after is not None
                    self._assert_lock_released(w_dir)
                    self._assert_startup_refused(w_dir)
                    self.assertEqual(rr.compute_file_sha256(conv_p), conv_sha)

                    if fault_point == "before_marker_creation":
                        self.assertEqual(m_after.operation_type, OPTION_B_OPERATION_TYPE)
                        self.assertEqual(m_after.state, source_state)
                        self.assertEqual(m_after.operation_id, opt_b_op_id)

                        res_rb = rr.rollback_registry_crash_safe(
                            db_path=db_p,
                            conversations_db_path=conv_p,
                            archive_dir=b_dir,
                            expected_manifest_sha256=m_sha,
                            expected_live_hashes=live_hashes,
                            expected_operation_id=opt_b_op_id,
                        )
                        self.assertTrue(res_rb.resumed)
                        self.assertEqual(res_rb.recovered_from_state, source_state)
                        self.assertNotEqual(res_rb.operation_id, opt_b_op_id)
                    else:
                        self.assertEqual(m_after.operation_type, ROLLBACK_OPERATION_TYPE)
                        self.assertEqual(m_after.state, "MARKER_INIT")
                        self.assertNotEqual(m_after.operation_id, opt_b_op_id)
                        self.assertEqual(m_after.archive_manifest_sha256, m_sha)
                        self.assertEqual(m_after.conversations_action, "preserve_unchanged")

                        # Stale Option B operation_id refused cleanly after transition commit
                        with self.assertRaises(rr.RecoverySafetyError):
                            rr.rollback_registry_crash_safe(
                                db_path=db_p,
                                conversations_db_path=conv_p,
                                archive_dir=b_dir,
                                expected_manifest_sha256=m_sha,
                                expected_live_hashes=live_hashes,
                                expected_operation_id=opt_b_op_id,
                            )
                        self.assertIsNotNone(inspect_maintenance_marker(w_dir))

                        res_rb = rr.rollback_registry_crash_safe(
                            db_path=db_p,
                            conversations_db_path=conv_p,
                            archive_dir=b_dir,
                            expected_manifest_sha256=m_sha,
                            expected_live_hashes=live_hashes,
                            expected_operation_id=m_after.operation_id,
                        )
                        self.assertTrue(res_rb.resumed)
                        self.assertEqual(res_rb.operation_id, m_after.operation_id)

                    self.assertTrue(res_rb.marker_cleared)
                    self.assertTrue(res_rb.conversations_unchanged)
                    self.assertEqual(res_rb.integrity.logical_digest_sha256, expected_orig_int.logical_digest_sha256)
                    self.assertEqual(res_rb.integrity.table_counts, expected_orig_int.table_counts)
                    self.assertEqual(res_rb.post_wal_size, 0)
                    self.assertEqual(rr.compute_file_sha256(conv_p), conv_sha)
                    self.assertFalse((w_dir / MAINTENANCE_MARKER_FILENAME).exists())
                    self._assert_lock_released(w_dir)
                    self._assert_startup_ok(w_dir)

        # Unsupported or mismatched bindings / ambiguous states fail closed without deleting marker or altering conversations.db
        w_fc, db_fc, conv_fc, b_fc, m_sha_fc, _, opt_b_fc_id = _prepare_opt_b_source(
            "trans_fail_closed",
            OPTION_B_AWAITING_OWNER_REVIEW,
        )
        live_fc = _expected_hashes_for_dir(db_fc, conv_fc)
        conv_sha_fc = rr.compute_file_sha256(conv_fc)
        m_path_fc = w_fc / MAINTENANCE_MARKER_FILENAME
        m_bytes_fc = m_path_fc.read_bytes()

        alt_b_fc = self.backup_root / "trans_fail_alt_bak"
        alt_m_fc = rr.compute_file_sha256(_backup_existing_files(alt_b_fc, db_fc, conv_fc))

        with self.assertRaises(rr.RecoverySafetyError):
            rr.rollback_registry_crash_safe(
                db_path=db_fc,
                conversations_db_path=conv_fc,
                archive_dir=b_fc,
                expected_manifest_sha256=m_sha_fc,
                expected_live_hashes=live_fc,
                expected_operation_id="wrongoptbid99",
            )
        with self.assertRaises(rr.BackupVerificationError):
            rr.rollback_registry_crash_safe(
                db_path=db_fc,
                conversations_db_path=conv_fc,
                archive_dir=alt_b_fc,
                expected_manifest_sha256=alt_m_fc,
                expected_live_hashes=live_fc,
                expected_operation_id=opt_b_fc_id,
            )
        with self.assertRaises(rr.HashVerificationError):
            rr.rollback_registry_crash_safe(
                db_path=db_fc,
                conversations_db_path=conv_fc,
                archive_dir=b_fc,
                expected_manifest_sha256=m_sha_fc,
                expected_live_hashes=rr.ExpectedIncidentHashes(
                    db_sha256="1" * 64,
                    wal_sha256=live_fc.wal_sha256,
                    shm_sha256=live_fc.shm_sha256,
                    conversations_sha256=live_fc.conversations_sha256,
                ),
                expected_operation_id=opt_b_fc_id,
            )
        with self.assertRaises(rr.RecoverySafetyError):
            rr.rollback_registry_crash_safe(
                db_path=db_fc,
                conversations_db_path=conv_fc,
                archive_dir=b_fc,
                expected_manifest_sha256=m_sha_fc,
                expected_live_hashes=None,
                expected_operation_id=opt_b_fc_id,
            )
        self.assertEqual(m_path_fc.read_bytes(), m_bytes_fc)
        self.assertEqual(rr.compute_file_sha256(conv_fc), conv_sha_fc)
        self._assert_lock_released(w_fc)

        # Unsupported conversations_action or ambiguous state in persisted marker fails closed cleanly
        for bad_field, bad_val in (("conversations_action", "wipe_conversations"), ("state", "AMBIGUOUS_STATE")):
            bad_payload = json.loads(m_bytes_fc.decode("utf-8"))
            bad_payload[bad_field] = bad_val
            m_path_fc.write_text(json.dumps(bad_payload, indent=2), encoding="utf-8")
            rr.apply_and_verify_owner_acl(m_path_fc)
            with self.assertRaises(MaintenanceIncompleteError):
                rr.rollback_registry_crash_safe(
                    db_path=db_fc,
                    conversations_db_path=conv_fc,
                    archive_dir=b_fc,
                    expected_manifest_sha256=m_sha_fc,
                    expected_live_hashes=live_fc,
                    expected_operation_id=opt_b_fc_id,
                )
            self.assertTrue(m_path_fc.exists())
            self._assert_lock_released(w_fc)

        # Restore valid marker and confirm diverged conversations.db also refuses transition
        m_path_fc.write_bytes(m_bytes_fc)
        rr.apply_and_verify_owner_acl(m_path_fc)
        with open(conv_fc, "ab") as cf:
            cf.write(b"CONV_DIVERGED")
        div_live = _expected_hashes_for_dir(db_fc, conv_fc)
        with self.assertRaises(rr.RecoverySafetyError):
            rr.rollback_registry_crash_safe(
                db_path=db_fc,
                conversations_db_path=conv_fc,
                archive_dir=b_fc,
                expected_manifest_sha256=m_sha_fc,
                expected_live_hashes=div_live,
                expected_operation_id=opt_b_fc_id,
            )
        self.assertEqual(m_path_fc.read_bytes(), m_bytes_fc)
        self._assert_lock_released(w_fc)

    # 23. Finalization & Option A API + CLI refuse production targets when OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR=1 (Phase 113S-5A3)
    def test_finalize_option_b_and_option_a_production_isolation_api_and_cli(self) -> None:
        self.assertEqual(os.environ.get(config.ENV_REQUIRE_ISOLATED_DATA_DIR), "1")
        w_iso, db_iso, conv_iso, b_iso, m_sha_iso, res_iso, post_iso = self._build_option_b_review_fixture("iso_cli")
        orig_iso_dir = self.root / "iso_orig"
        orig_iso_dir.mkdir()
        orig_iso_db = orig_iso_dir / "model_registry.db"
        model_registry.initialize_registry(orig_iso_db)
        orig_iso_sha = rr.compute_file_sha256(orig_iso_db)

        prod_reg = PRODUCTION_DATA_DIR / "model_registry.db"
        prod_conv = PRODUCTION_DATA_DIR / "conversations.db"

        with patch("registry_recovery.sqlite3.connect", side_effect=AssertionError("SQLite must not open production")):
            with self.assertRaises(IsolationViolationError):
                rr.finalize_option_b_recovery(
                    db_path=prod_reg,
                    conversations_db_path=prod_conv,
                    backup_dir=b_iso,
                    expected_manifest_sha256=m_sha_iso,
                    expected_post_hashes=post_iso,
                    expected_operation_id=res_iso.operation_id,
                    expected_logical_digest_sha256=res_iso.integrity.logical_digest_sha256,
                    allow_production_maintenance=True,
                )
            with self.assertRaises(IsolationViolationError):
                rr.restore_registry_option_a(
                    db_path=prod_reg,
                    verified_original_backup_file=orig_iso_db,
                    expected_original_sha256=orig_iso_sha,
                    expected_incident_hashes=post_iso,
                    preservation_backup_dir=b_iso,
                    conversations_db_path=prod_conv,
                    allow_production_maintenance=True,
                )

        fin_iso_cli = self._run_recovery_cli(
            data_dir=w_iso,
            args=[
                "--mode",
                "finalize-option-b",
                "--db-path",
                str(prod_reg),
                "--expected-db-sha256",
                post_iso.db_sha256,
                "--expected-wal-sha256",
                str(post_iso.wal_sha256),
                "--expected-shm-sha256",
                str(post_iso.shm_sha256),
                "--conversations-db-path",
                str(prod_conv),
                "--expected-conversations-sha256",
                str(post_iso.conversations_sha256),
                "--backup-dir",
                str(b_iso),
                "--expected-manifest-sha256",
                m_sha_iso,
                "--expected-operation-id",
                res_iso.operation_id,
                "--expected-logical-digest-sha256",
                res_iso.integrity.logical_digest_sha256,
                "--authorize-production-maintenance",
            ],
        )
        self.assertNotEqual(fin_iso_cli.returncode, 0)
        self.assertIn("IsolationViolationError", fin_iso_cli.stderr)

        opta_iso_cli = self._run_recovery_cli(
            data_dir=w_iso,
            args=[
                "--mode",
                "option-a",
                "--db-path",
                str(prod_reg),
                "--expected-db-sha256",
                post_iso.db_sha256,
                "--expected-wal-sha256",
                str(post_iso.wal_sha256),
                "--expected-shm-sha256",
                str(post_iso.shm_sha256),
                "--conversations-db-path",
                str(prod_conv),
                "--expected-conversations-sha256",
                str(post_iso.conversations_sha256),
                "--backup-dir",
                str(b_iso),
                "--original-backup-file",
                str(orig_iso_db),
                "--expected-original-sha256",
                orig_iso_sha,
                "--authorize-production-maintenance",
            ],
        )
        self.assertNotEqual(opta_iso_cli.returncode, 0)
        self.assertIn("IsolationViolationError", opta_iso_cli.stderr)

        self.assertFalse((PRODUCTION_DATA_DIR / MAINTENANCE_MARKER_FILENAME).exists())
        verify_production_files_unchanged(self._prod_before)


if __name__ == "__main__":
    unittest.main()
