"""
OpenModelHub - Crash-Safe Rollback Implementation & Security Verification Tests
(Milestone 113 Phase 113S-4C2D)

Verifies durable `.maintenance_rollback.json` markers, FastAPI lifespan fail-closed
gating (post-lock / pre-activation / pre-SQLite), connection-entrypoint defense-in-depth,
8-state resumable disk-reconciled rollback across all 12 crash/interruption points, real
`os._exit` subprocess crashes and repeated interrupted resumes, populated and zero-byte
WAL verification, tampered stage/quarantine/marker/WAL rejection, concurrent rollback &
external handle contention rejection, and strict production isolation.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import queue
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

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
from services.instance_lock import DataDirInstanceLock, InstanceLockError
from services.maintenance_state import (
    MAINTENANCE_MARKER_FILENAME,
    MaintenanceIncompleteError,
    assert_no_incomplete_maintenance,
    inspect_maintenance_marker,
    remove_maintenance_marker,
    write_maintenance_marker_atomic,
)


class SimulatedCrashError(RuntimeError):
    """Synthetic deterministic crash injected between rollback filesystem operations."""


def _build_registry_db(
    db_path: Path,
    *,
    populate_wal: bool = False,
    extra_model_suffix: str | None = None,
) -> dict[str, str]:
    """Create a synthetic WAL-mode model_registry.db (+ optional populated WAL) without keeping handles open."""
    if db_path.exists():
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{db_path}{suffix}")
            if p.exists():
                p.unlink()

    model_registry.initialize_registry(db_path)
    conn = model_registry.get_connection(db_path)
    try:
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        conn.execute(
            """
            INSERT INTO models (canonical_name, display_name, source, model_format, description, metadata_json)
            VALUES ('llama3.2:latest', 'Llama 3.2 Latest', 'ollama', 'gguf', 'Baseline model', '{"k":"v"}')
            """
        )
        m_id = int(conn.execute("SELECT id FROM models WHERE canonical_name = 'llama3.2:latest'").fetchone()[0])
        conn.execute(
            """
            INSERT INTO model_installations (model_id, runtime, runtime_model_id, install_path, status)
            VALUES (?, 'ollama', 'llama3.2:latest', 'synthetic/path', 'installed')
            """,
            (m_id,),
        )
        conn.execute(
            """
            INSERT INTO model_pull_jobs (id, runtime, model, status, progress, completed_bytes)
            VALUES ('job-base-1', 'ollama', 'llama3.2:latest', 'completed', 1.0, 4096)
            """
        )
        if extra_model_suffix is not None:
            conn.execute(
                """
                INSERT INTO models (canonical_name, display_name, source, model_format, description)
                VALUES (?, ?, 'ollama', 'gguf', 'Diverged live row')
                """,
                (f"diverged:{extra_model_suffix}", f"Diverged {extra_model_suffix}"),
            )
        conn.commit()
        cp = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        assert tuple(cp)[0] == 0 and cp[1] == cp[2]

        if populate_wal:
            conn.execute(
                """
                INSERT INTO models (canonical_name, display_name, source, model_format, description)
                VALUES ('qwen2.5:7b', 'Qwen 2.5 7B', 'ollama', 'gguf', 'Committed WAL row')
                """
            )
            conn.execute(
                """
                INSERT INTO model_pull_jobs (id, runtime, model, status, progress, completed_bytes)
                VALUES ('job-wal-2', 'ollama', 'qwen2.5:7b', 'interrupted', 0.5, 512)
                """
            )
            conn.commit()
    finally:
        if not populate_wal:
            conn.close()

    # For populated WAL fixtures, snapshot sidecars BEFORE closing (which auto-checkpoints WAL)
    wal_p = Path(f"{db_path}-wal")
    shm_p = Path(f"{db_path}-shm")
    stage_copy_dir = db_path.parent / f".snap_{db_path.stem}"
    if populate_wal:
        stage_copy_dir.mkdir(exist_ok=True)
        shutil.copy2(db_path, stage_copy_dir / db_path.name)
        shutil.copy2(wal_p, stage_copy_dir / wal_p.name)
        shutil.copy2(shm_p, stage_copy_dir / shm_p.name)
        conn.close()
        for src_snap in stage_copy_dir.iterdir():
            shutil.copy2(src_snap, db_path.parent / src_snap.name)
        shutil.rmtree(stage_copy_dir)

    hashes = {
        "model_registry.db": rr.compute_file_sha256(db_path),
        "model_registry.db-wal": rr.compute_file_sha256(wal_p) if wal_p.exists() else rr.SIDECAR_ABSENT,
        "model_registry.db-shm": rr.compute_file_sha256(shm_p) if shm_p.exists() else rr.SIDECAR_ABSENT,
    }
    return hashes


def _build_conversations_db(conv_path: Path, *, title: str = "Baseline Chat") -> str:
    if conv_path.exists():
        conv_path.unlink()
    conversation_storage.initialize_database(conv_path)
    conn = conversation_storage.get_connection(conv_path)
    try:
        conversation_storage.create_conversation(conn, model="llama3.2:latest", title=title)
    finally:
        conn.close()
    for s in ("-wal", "-shm"):
        p = Path(f"{conv_path}{s}")
        if p.exists():
            p.unlink()
    return rr.compute_file_sha256(conv_path)


def _write_archive_from_dir(
    archive_dir: Path,
    src_dir: Path,
    *,
    include_wal: bool = True,
    zero_byte_wal: bool = False,
    include_shm: bool = False,
) -> tuple[str, dict[str, str]]:
    archive_dir.mkdir(parents=True, exist_ok=True)
    files_to_copy = [src_dir / "conversations.db", src_dir / "model_registry.db"]
    for src in files_to_copy:
        dst = archive_dir / src.name
        shutil.copy2(src, dst)
        rr.apply_and_verify_owner_acl(dst)

    if include_wal:
        wal_dst = archive_dir / "model_registry.db-wal"
        if zero_byte_wal:
            wal_dst.write_bytes(b"")
        else:
            wal_src = src_dir / "model_registry.db-wal"
            assert wal_src.exists() and wal_src.stat().st_size > 0
            shutil.copy2(wal_src, wal_dst)
        rr.apply_and_verify_owner_acl(wal_dst)

    if include_shm:
        shm_dst = archive_dir / "model_registry.db-shm"
        shm_src = src_dir / "model_registry.db-shm"
        if shm_src.exists():
            shutil.copy2(shm_src, shm_dst)
        else:
            shm_dst.write_bytes(b"\x00" * 32768)
        rr.apply_and_verify_owner_acl(shm_dst)

    manifest_lines: list[str] = []
    entry_hashes: dict[str, str] = {
        "model_registry.db-wal": rr.SIDECAR_ABSENT,
        "model_registry.db-shm": rr.SIDECAR_ABSENT,
    }
    for f in sorted(p for p in archive_dir.iterdir() if p.is_file() and p.name != "MANIFEST.sha256"):
        digest = rr.compute_file_sha256(f)
        manifest_lines.append(f"{digest}  {f.name}")
        entry_hashes[f.name] = digest

    manifest_path = archive_dir / "MANIFEST.sha256"
    manifest_path.write_text("\n".join(manifest_lines) + "\n", encoding="utf-8", newline="\n")
    rr.apply_and_verify_owner_acl(manifest_path)
    if os.name != "nt":
        os.chmod(archive_dir, 0o700)
    return rr.compute_file_sha256(manifest_path), entry_hashes


def _snapshot_tree_hashes(directory: Path) -> dict[str, str]:
    return {
        p.relative_to(directory).as_posix(): rr.compute_file_sha256(p)
        for p in sorted(directory.rglob("*"))
        if p.is_file()
    }


def _read_model_names_wal_aware(db_path: Path) -> list[str]:
    conn = sqlite3.connect(db_path.resolve().as_uri(), uri=True)
    try:
        rows = conn.execute("SELECT canonical_name FROM models ORDER BY id ASC").fetchall()
        return [str(r[0]) for r in rows]
    finally:
        conn.close()


def _capture_live_expected(work_dir: Path) -> rr.ExpectedIncidentHashes:
    db_p = work_dir / "model_registry.db"
    conv_p = work_dir / "conversations.db"
    wal_p = Path(f"{db_p}-wal")
    shm_p = Path(f"{db_p}-shm")
    return rr.ExpectedIncidentHashes(
        db_sha256=rr.compute_file_sha256(db_p),
        wal_sha256=rr.compute_file_sha256(wal_p) if wal_p.exists() else rr.SIDECAR_ABSENT,
        shm_sha256=rr.compute_file_sha256(shm_p) if shm_p.exists() else rr.SIDECAR_ABSENT,
        conversations_sha256=rr.compute_file_sha256(conv_p),
    )


def _full_cli_rollback_args(
    *,
    live_db: Path,
    live_conv: Path,
    archive_dir: Path,
    manifest_sha: str,
    live_expected: rr.ExpectedIncidentHashes,
    operation_id: str | None = None,
    authorize_prod: bool = False,
) -> list[str]:
    cmd = [
        "--mode",
        "rollback",
        "--db-path",
        str(live_db),
        "--conversations-db-path",
        str(live_conv),
        "--backup-dir",
        str(archive_dir),
        "--expected-manifest-sha256",
        manifest_sha,
        "--expected-db-sha256",
        live_expected.db_sha256,
        "--expected-wal-sha256",
        str(live_expected.wal_sha256),
        "--expected-shm-sha256",
        str(live_expected.shm_sha256),
        "--expected-conversations-sha256",
        str(live_expected.conversations_sha256),
    ]
    if operation_id is not None:
        cmd.extend(["--expected-operation-id", operation_id])
    if authorize_prod:
        cmd.append("--authorize-production-maintenance")
    return cmd


def _assert_startup_fails_closed(data_dir: Path, test_case: unittest.TestCase) -> None:
    """Confirm FastAPI lifespan rejects startup BEFORE storage activation or SQLite opens and releases lock."""
    old_env = os.environ.get(ENV_DATA_DIR)
    os.environ[ENV_DATA_DIR] = str(data_dir)
    main.app.state.instance_lock = None
    main.app.state.storage_paths = None

    async def _attempt() -> None:
        async with main.lifespan(main.app):
            raise AssertionError("Startup unexpectedly succeeded while maintenance marker blocked directory.")

    try:
        with (
            patch.object(main, "initialize_registry", side_effect=AssertionError("SQLite registry opened!")),
            patch.object(
                main.conversation_storage,
                "initialize_database",
                side_effect=AssertionError("SQLite conversations opened!"),
            ),
        ):
            with test_case.assertRaises(MaintenanceIncompleteError):
                asyncio.run(_attempt())
        test_case.assertIsNone(config.get_active_storage_paths())
        test_case.assertIsNone(main.app.state.storage_paths)
        test_case.assertIsNone(main.app.state.instance_lock)
        # Verify DataDirInstanceLock was released cleanly despite startup abort
        with DataDirInstanceLock(data_dir=data_dir) as check_lock:
            test_case.assertTrue(check_lock.is_locked)
    finally:
        if old_env is None:
            os.environ.pop(ENV_DATA_DIR, None)
        else:
            os.environ[ENV_DATA_DIR] = old_env


def _run_normal_lifespan(data_dir: Path, test_case: unittest.TestCase) -> None:
    old_env = os.environ.get(ENV_DATA_DIR)
    os.environ[ENV_DATA_DIR] = str(data_dir)

    async def _boot_and_exit() -> None:
        async with main.lifespan(main.app):
            test_case.assertIsNotNone(config.get_active_storage_paths())
            test_case.assertEqual(
                os.path.normcase(str(main.app.state.storage_paths.data_dir)),
                os.path.normcase(str(data_dir)),
            )

    try:
        asyncio.run(_boot_and_exit())
        test_case.assertIsNone(config.get_active_storage_paths())
    finally:
        if old_env is None:
            os.environ.pop(ENV_DATA_DIR, None)
        else:
            os.environ[ENV_DATA_DIR] = old_env


class CrashSafeRollbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self._prod_before = capture_production_file_hashes()
        self.root_tmp = tempfile.TemporaryDirectory(prefix="omh_rollback_")
        self.root = Path(self.root_tmp.name)
        self.backup_root = self.root / "external_archives"
        self.backup_root.mkdir()
        if os.name != "nt":
            os.chmod(self.backup_root, 0o700)

    def tearDown(self) -> None:
        try:
            self.root_tmp.cleanup()
        except OSError:
            shutil.rmtree(self.root, ignore_errors=True)
        verify_production_files_unchanged(self._prod_before)

    # 1. All 12 deterministic crash points on zero-byte WAL incident archive + safe resumption + conversations preservation
    def test_all_12_crash_points_block_startup_and_resume_cleanly_on_zero_byte_wal(self) -> None:
        src_seed = self.root / "seed_zero_wal"
        src_seed.mkdir()
        _build_registry_db(src_seed / "model_registry.db", populate_wal=False)
        conv_sha = _build_conversations_db(src_seed / "conversations.db")

        archive_dir = self.backup_root / "zero_wal_archive"
        manifest_sha, archive_hashes = _write_archive_from_dir(
            archive_dir,
            src_seed,
            include_wal=True,
            zero_byte_wal=True,
            include_shm=True,
        )
        archive_snapshot_before = _snapshot_tree_hashes(archive_dir)

        crash_points = (
            "before_marker_creation",
            "after_marker_creation",
            "during_staging",
            "after_staging",
            "during_quarantine",
            "after_partial_quarantine_before_marker",
            "after_db_replace_before_marker",
            "after_db_replacement",
            "before_wal_reconciliation",
            "during_wal_reconciliation",
            "before_integrity_verification",
            "after_live_integrity_before_verified_marker",
            "after_verification_before_marker_removal",
            "during_cleanup",
        )

        for idx, point in enumerate(crash_points):
            with self.subTest(crash_point=point):
                work_dir = self.root / f"case_{idx}_{point}"
                work_dir.mkdir()
                live_db = work_dir / "model_registry.db"
                live_conv = work_dir / "conversations.db"
                # Copy exact conversations.db so conversations stays unchanged and should NOT be rewritten
                shutil.copy2(archive_dir / "conversations.db", live_conv)
                conv_stat_before = os.stat(live_conv)
                _build_registry_db(live_db, populate_wal=False, extra_model_suffix=f"crash{idx}")
                # Seed stale zero-byte WAL and SHM matching real incident state
                Path(f"{live_db}-wal").write_bytes(b"")
                Path(f"{live_db}-shm").write_bytes(b"\x00" * 32768)
                live_expected = _capture_live_expected(work_dir)

                def _inject(hook_name: str) -> None:
                    if hook_name == point:
                        raise SimulatedCrashError(f"Injected crash at {hook_name}")

                with self.assertRaises(SimulatedCrashError):
                    rr.rollback_registry_crash_safe(
                        db_path=live_db,
                        conversations_db_path=live_conv,
                        archive_dir=archive_dir,
                        expected_manifest_sha256=manifest_sha,
                        expected_live_hashes=live_expected,
                        fault_hook=_inject,
                    )

                if point == "before_marker_creation":
                    self.assertFalse((work_dir / MAINTENANCE_MARKER_FILENAME).exists())
                else:
                    marker_obj = inspect_maintenance_marker(work_dir)
                    self.assertIsNotNone(marker_obj)
                    _assert_startup_fails_closed(work_dir, self)
                    # Connection-level defense-in-depth must block SQLite opens too
                    with self.assertRaises(MaintenanceIncompleteError):
                        model_registry.get_connection(live_db)
                    with self.assertRaises(MaintenanceIncompleteError):
                        conversation_storage.get_connection(live_conv)

                # Resume (or start cleanly for before_marker_creation)
                res = rr.rollback_registry_crash_safe(
                    db_path=live_db,
                    conversations_db_path=live_conv,
                    archive_dir=archive_dir,
                    expected_manifest_sha256=manifest_sha,
                    expected_live_hashes=live_expected,
                )
                self.assertEqual(res.resumed, point != "before_marker_creation")
                self.assertTrue(res.marker_cleared)
                self.assertFalse((work_dir / MAINTENANCE_MARKER_FILENAME).exists())
                self.assertEqual(res.conversations_action, "preserve_unchanged")
                self.assertTrue(res.conversations_unchanged)
                self.assertTrue(res.byte_identical_to_backup_db)
                self.assertFalse(res.logically_equivalent_only)
                self.assertEqual(res.post_db_sha256, archive_hashes["model_registry.db"])
                self.assertEqual(_read_model_names_wal_aware(live_db), ["llama3.2:latest"])

                # Confirm conversations.db untouched (same SHA-256, inode, and mtime)
                conv_stat_after = os.stat(live_conv)
                self.assertEqual(rr.compute_file_sha256(live_conv), conv_sha)
                self.assertEqual(conv_stat_after.st_ino, conv_stat_before.st_ino)
                self.assertEqual(conv_stat_after.st_mtime_ns, conv_stat_before.st_mtime_ns)

                # Confirm external archive untouched
                self.assertEqual(_snapshot_tree_hashes(archive_dir), archive_snapshot_before)

                # Confirm FastAPI startup succeeds cleanly now
                _run_normal_lifespan(work_dir, self)

    # 2. Populated WAL recovery: WAL-aware validation + interruption + logical-vs-byte classification
    def test_populated_wal_rollback_wal_aware_and_interrupted_resume(self) -> None:
        src_pop = self.root / "seed_pop_wal"
        src_pop.mkdir()
        _build_registry_db(src_pop / "model_registry.db", populate_wal=True)
        _build_conversations_db(src_pop / "conversations.db")

        archive_dir = self.backup_root / "populated_wal_archive"
        manifest_sha, archive_hashes = _write_archive_from_dir(
            archive_dir,
            src_pop,
            include_wal=True,
            zero_byte_wal=False,
            include_shm=True,
        )
        archive_snapshot_before = _snapshot_tree_hashes(archive_dir)

        # Demonstrate immutable mode alone misses uncheckpointed WAL row 'qwen2.5:7b'
        imm_conn = sqlite3.connect(f"{(archive_dir / 'model_registry.db').resolve().as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            imm_models = [r[0] for r in imm_conn.execute("SELECT canonical_name FROM models ORDER BY id ASC").fetchall()]
            self.assertEqual(imm_models, ["llama3.2:latest"])
        finally:
            imm_conn.close()

        for point in (
            "after_db_replace_before_marker",
            "during_wal_reconciliation",
            "before_integrity_verification",
            "after_live_integrity_before_verified_marker",
            "after_verification_before_marker_removal",
        ):
            with self.subTest(populated_crash_point=point):
                work_dir = self.root / f"pop_{point}"
                work_dir.mkdir()
                live_db = work_dir / "model_registry.db"
                live_conv = work_dir / "conversations.db"
                shutil.copy2(archive_dir / "conversations.db", live_conv)
                _build_registry_db(live_db, populate_wal=False, extra_model_suffix="stale_live")
                live_expected = _capture_live_expected(work_dir)

                with self.assertRaises(SimulatedCrashError):
                    rr.rollback_registry_crash_safe(
                        db_path=live_db,
                        conversations_db_path=live_conv,
                        archive_dir=archive_dir,
                        expected_manifest_sha256=manifest_sha,
                        expected_live_hashes=live_expected,
                        fault_hook=lambda h: (_ for _ in ()).throw(SimulatedCrashError(h)) if h == point else None,
                    )

                _assert_startup_fails_closed(work_dir, self)
                res = rr.rollback_registry_crash_safe(
                    db_path=live_db,
                    conversations_db_path=live_conv,
                    archive_dir=archive_dir,
                    expected_manifest_sha256=manifest_sha,
                    expected_live_hashes=live_expected,
                )
                self.assertTrue(res.resumed)
                self.assertEqual(res.wal_mode_reconciled, "populated_wal")
                self.assertTrue(res.marker_cleared)
                # Populated WAL checkpointed into DB during live WAL-aware verification
                self.assertFalse(res.byte_identical_to_backup_db)
                self.assertTrue(res.logically_equivalent_only)
                self.assertEqual(res.equivalence_classification, "LOGICAL_WAL_CHECKPOINT_EQUIVALENT")
                self.assertTrue(any("model_registry.db-wal" in item for item in res.sidecar_changes))
                self.assertEqual(_read_model_names_wal_aware(live_db), ["llama3.2:latest", "qwen2.5:7b"])
                self.assertEqual(res.integrity.table_counts["model_pull_jobs"], 2)
                self.assertEqual(res.backup_wal_sha256, archive_hashes["model_registry.db-wal"])
                self.assertEqual(_snapshot_tree_hashes(archive_dir), archive_snapshot_before)
                _run_normal_lifespan(work_dir, self)

    # 3. Real subprocess os._exit crash + repeated interrupted resumes + CLI rollback invocation
    def test_subprocess_os_exit_and_repeated_interrupted_resumes(self) -> None:
        seed_dir = self.root / "seed_subproc"
        seed_dir.mkdir()
        _build_registry_db(seed_dir / "model_registry.db", populate_wal=True)
        _build_conversations_db(seed_dir / "conversations.db")
        archive_dir = self.backup_root / "subproc_archive"
        manifest_sha, _ = _write_archive_from_dir(archive_dir, seed_dir, include_wal=True, zero_byte_wal=False)

        work_dir = self.root / "subproc_live"
        work_dir.mkdir()
        live_db = work_dir / "model_registry.db"
        live_conv = work_dir / "conversations.db"
        shutil.copy2(archive_dir / "conversations.db", live_conv)
        _build_registry_db(live_db, populate_wal=False, extra_model_suffix="live_before")
        live_expected = _capture_live_expected(work_dir)

        child_template = """
import os, sys
from pathlib import Path
sys.path.insert(0, str(Path({scripts!r})))
import registry_recovery as rr

fault = {fault!r}
def _kill_at(point):
    if point == fault:
        os._exit(99)

rr.rollback_registry_crash_safe(
    db_path=Path({db!r}),
    conversations_db_path=Path({conv!r}),
    archive_dir=Path({arch!r}),
    expected_manifest_sha256={msha!r},
    expected_live_hashes=rr.ExpectedIncidentHashes(
        db_sha256={live_db!r},
        wal_sha256={live_wal!r},
        shm_sha256={live_shm!r},
        conversations_sha256={live_conv!r},
    ),
    fault_hook=_kill_at if fault else None,
)
"""
        env = isolated_subprocess_env(data_dir=work_dir, require_isolated="1")

        # Repeatedly crash subprocess via os._exit(99) at three progressive phases
        for fault in ("during_staging", "after_partial_quarantine_before_marker", "after_verification_before_marker_removal"):
            code = child_template.format(
                scripts=str(SCRIPTS_DIR),
                fault=fault,
                db=str(live_db),
                conv=str(live_conv),
                arch=str(archive_dir),
                msha=manifest_sha,
                live_db=live_expected.db_sha256,
                live_wal=live_expected.wal_sha256,
                live_shm=live_expected.shm_sha256,
                live_conv=live_expected.conversations_sha256,
            )
            proc = subprocess.run(
                [sys.executable, "-c", code],
                cwd=str(BACKEND_DIR),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 99, proc.stderr)
            self.assertIsNotNone(inspect_maintenance_marker(work_dir))
            _assert_startup_fails_closed(work_dir, self)

        active_marker = inspect_maintenance_marker(work_dir)
        assert active_marker is not None

        # Finalize via CLI `--mode rollback` in subprocess cleanly with complete pin set + operation binding
        cli_cmd = [
            sys.executable,
            str(SCRIPTS_DIR / "registry_recovery.py"),
            *_full_cli_rollback_args(
                live_db=live_db,
                live_conv=live_conv,
                archive_dir=archive_dir,
                manifest_sha=manifest_sha,
                live_expected=live_expected,
                operation_id=active_marker.operation_id,
            ),
        ]
        cli_res = subprocess.run(
            cli_cmd,
            cwd=str(BACKEND_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(cli_res.returncode, 0, cli_res.stderr)
        payload = json.loads(cli_res.stdout)
        self.assertTrue(payload["resumed"])
        self.assertTrue(payload["marker_cleared"])
        self.assertEqual(_read_model_names_wal_aware(live_db), ["llama3.2:latest", "qwen2.5:7b"])
        _run_normal_lifespan(work_dir, self)

    # 4. Corrupt/symlink markers, tampered stage/quarantine/archive files, unexpected WAL, no env bypass
    def test_security_rejections_corrupt_symlink_tampered_files_and_unexpected_wal(self) -> None:
        seed_dir = self.root / "seed_sec"
        seed_dir.mkdir()
        _build_registry_db(seed_dir / "model_registry.db", populate_wal=False)
        _build_conversations_db(seed_dir / "conversations.db")

        archive_dir = self.backup_root / "sec_archive"
        manifest_sha, archive_hashes = _write_archive_from_dir(archive_dir, seed_dir, include_wal=False)

        # 4a. Corrupt JSON / unexpected state marker fails closed without deleting marker or opening DB
        bad_dir = self.root / "bad_marker_dir"
        bad_dir.mkdir()
        marker_path = bad_dir / MAINTENANCE_MARKER_FILENAME
        marker_path.write_text("{broken json", encoding="utf-8")
        rr.apply_and_verify_owner_acl(marker_path)
        _assert_startup_fails_closed(bad_dir, self)
        self.assertTrue(marker_path.exists())
        with self.assertRaises(MaintenanceIncompleteError):
            model_registry.get_connection(bad_dir / "model_registry.db")

        # 4b. Non-existent directory check does NOT create directory or database
        nonexist = self.root / "never_created" / "sub"
        assert_no_incomplete_maintenance(nonexist)
        self.assertFalse(nonexist.exists())

        # 4c. Env var bypass attempts must be ignored cleanly
        marker_payload = rr.MaintenanceMarker(
            schema_version=1,
            operation_id="op12345678",
            operation_type="registry_rollback",
            state="VERIFIED",
            data_dir=str(bad_dir),
            archive_dir=str(archive_dir),
            archive_manifest_sha256=manifest_sha,
            stage_dir_name=".rollback_stage.op12345678",
            quarantine_dir_name=".rollback_quarantine.op12345678",
            expected_target_hashes=archive_hashes,
            expected_pre_incident_hashes=archive_hashes,
            conversations_action="preserve_unchanged",
            wal_mode_expected="absent_wal",
            verification_started=True,
            expected_logical_digest_sha256=None,
            expected_table_counts=None,
            created_at_utc="2026-12-03T00:00:00Z",
            updated_at_utc="2026-12-03T00:00:00Z",
        )
        write_maintenance_marker_atomic(bad_dir, marker_payload)
        with patch.dict(
            os.environ,
            {
                "OPENMODELHUB_BYPASS_MAINTENANCE": "1",
                "OPENMODELHUB_SKIP_MAINTENANCE_CHECK": "true",
                "OPENMODELHUB_FORCE_STARTUP": "1",
            },
        ):
            _assert_startup_fails_closed(bad_dir, self)

        # Cannot remove marker with wrong operation_id or unverified state
        with self.assertRaises(Exception):
            remove_maintenance_marker(bad_dir, expected_operation_id="wrong_op_id")

        # 4d. Symlink / NTFS reparse point marker fails closed (deterministic stat probe + real link when OS permits)
        sym_dir = self.root / "sym_marker_dir"
        sym_dir.mkdir()
        real_target = self.root / "decoy_target"
        real_target.mkdir()
        sym_marker = sym_dir / MAINTENANCE_MARKER_FILENAME
        sym_marker.write_text("{}", encoding="utf-8")

        real_lstat = os.lstat

        class FakeReparseStat:
            def __init__(self, base: os.stat_result) -> None:
                self.st_mode = base.st_mode
                self.st_ino = base.st_ino
                self.st_dev = base.st_dev
                self.st_nlink = base.st_nlink
                self.st_uid = base.st_uid
                self.st_gid = base.st_gid
                self.st_size = base.st_size
                self.st_atime = base.st_atime
                self.st_mtime = base.st_mtime
                self.st_ctime = base.st_ctime
                self.st_file_attributes = (getattr(base, "st_file_attributes", 0) or 0) | 0x400

        def fake_lstat(path_arg, *args, **kwargs):
            st = real_lstat(path_arg, *args, **kwargs)
            if Path(path_arg) == sym_marker:
                return FakeReparseStat(st)
            return st

        with patch("os.lstat", side_effect=fake_lstat):
            with self.assertRaises(MaintenanceIncompleteError):
                assert_no_incomplete_maintenance(sym_dir)
            with self.assertRaises(MaintenanceIncompleteError):
                model_registry.get_connection(sym_dir / "model_registry.db")
            with self.assertRaises(MaintenanceIncompleteError):
                conversation_storage.get_connection(sym_dir / "conversations.db")

        sym_marker.unlink()
        try:
            os.symlink(real_target / "decoy.json", sym_marker)
        except (OSError, NotImplementedError):
            pass
        else:
            with self.assertRaises(MaintenanceIncompleteError):
                assert_no_incomplete_maintenance(sym_dir)

        # 4e. Wrong archive hash refuses cleanly before creating marker
        work_wrong = self.root / "wrong_archive_hash"
        work_wrong.mkdir()
        shutil.copy2(archive_dir / "conversations.db", work_wrong / "conversations.db")
        _build_registry_db(work_wrong / "model_registry.db", populate_wal=False, extra_model_suffix="wrong_hash")
        wrong_live = _capture_live_expected(work_wrong)
        with self.assertRaises(rr.BackupVerificationError):
            rr.rollback_registry_crash_safe(
                db_path=work_wrong / "model_registry.db",
                conversations_db_path=work_wrong / "conversations.db",
                archive_dir=archive_dir,
                expected_manifest_sha256="A" * 64,
                expected_live_hashes=wrong_live,
            )
        self.assertFalse((work_wrong / MAINTENANCE_MARKER_FILENAME).exists())

        # 4f. Tampered staged file after STAGED_VERIFIED stops cleanly & retains marker
        work_tamper_stage = self.root / "tamper_stage"
        work_tamper_stage.mkdir()
        shutil.copy2(archive_dir / "conversations.db", work_tamper_stage / "conversations.db")
        _build_registry_db(work_tamper_stage / "model_registry.db", populate_wal=False, extra_model_suffix="stage_t")
        stage_live = _capture_live_expected(work_tamper_stage)
        with self.assertRaises(SimulatedCrashError):
            rr.rollback_registry_crash_safe(
                db_path=work_tamper_stage / "model_registry.db",
                conversations_db_path=work_tamper_stage / "conversations.db",
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=stage_live,
                fault_hook=lambda p: (_ for _ in ()).throw(SimulatedCrashError(p)) if p == "after_staging" else None,
            )
        m_stage = inspect_maintenance_marker(work_tamper_stage)
        assert m_stage is not None
        staged_db = work_tamper_stage / m_stage.stage_dir_name / "model_registry.db"
        staged_db.write_bytes(staged_db.read_bytes() + b"TAMPER")
        with self.assertRaises(rr.HashVerificationError):
            rr.rollback_registry_crash_safe(
                db_path=work_tamper_stage / "model_registry.db",
                conversations_db_path=work_tamper_stage / "conversations.db",
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=stage_live,
            )
        self.assertIsNotNone(inspect_maintenance_marker(work_tamper_stage))

        # 4g. Tampered quarantined file stops cleanly & retains marker (both DB_REPLACED and CLEANUP_AND_RELEASE)
        work_tamper_q = self.root / "tamper_quarantine"
        work_tamper_q.mkdir()
        shutil.copy2(archive_dir / "conversations.db", work_tamper_q / "conversations.db")
        _build_registry_db(work_tamper_q / "model_registry.db", populate_wal=False, extra_model_suffix="q_t")
        q_live = _capture_live_expected(work_tamper_q)
        with self.assertRaises(SimulatedCrashError):
            rr.rollback_registry_crash_safe(
                db_path=work_tamper_q / "model_registry.db",
                conversations_db_path=work_tamper_q / "conversations.db",
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=q_live,
                fault_hook=lambda p: (_ for _ in ()).throw(SimulatedCrashError(p)) if p == "after_db_replacement" else None,
            )
        m_q = inspect_maintenance_marker(work_tamper_q)
        assert m_q is not None
        q_db = work_tamper_q / m_q.quarantine_dir_name / "model_registry.db"
        q_db.write_bytes(q_db.read_bytes() + b"TAMPER")
        with self.assertRaises(rr.HashVerificationError):
            rr.rollback_registry_crash_safe(
                db_path=work_tamper_q / "model_registry.db",
                conversations_db_path=work_tamper_q / "conversations.db",
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=q_live,
            )
        self.assertIsNotNone(inspect_maintenance_marker(work_tamper_q))

        work_cleanup_q = self.root / "tamper_quarantine_cleanup"
        work_cleanup_q.mkdir()
        shutil.copy2(archive_dir / "conversations.db", work_cleanup_q / "conversations.db")
        _build_registry_db(work_cleanup_q / "model_registry.db", populate_wal=False, extra_model_suffix="q_clean_t")
        qc_live = _capture_live_expected(work_cleanup_q)
        with self.assertRaises(SimulatedCrashError):
            rr.rollback_registry_crash_safe(
                db_path=work_cleanup_q / "model_registry.db",
                conversations_db_path=work_cleanup_q / "conversations.db",
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=qc_live,
                fault_hook=lambda p: (_ for _ in ()).throw(SimulatedCrashError(p)) if p == "during_cleanup" else None,
            )
        m_qc = inspect_maintenance_marker(work_cleanup_q)
        assert m_qc is not None and m_qc.state == "CLEANUP_AND_RELEASE"
        qc_db = work_cleanup_q / m_qc.quarantine_dir_name / "model_registry.db"
        qc_db.write_bytes(qc_db.read_bytes() + b"TAMPER_CLEANUP")
        with self.assertRaises(rr.HashVerificationError):
            rr.rollback_registry_crash_safe(
                db_path=work_cleanup_q / "model_registry.db",
                conversations_db_path=work_cleanup_q / "conversations.db",
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=qc_live,
            )
        self.assertIsNotNone(inspect_maintenance_marker(work_cleanup_q))

        # 4h. Unexpected existing WAL injected during interruption stops cleanly & retains marker
        work_unexp_wal = self.root / "unexpected_wal"
        work_unexp_wal.mkdir()
        shutil.copy2(archive_dir / "conversations.db", work_unexp_wal / "conversations.db")
        _build_registry_db(work_unexp_wal / "model_registry.db", populate_wal=False, extra_model_suffix="wal_u")
        uw_live = _capture_live_expected(work_unexp_wal)
        with self.assertRaises(SimulatedCrashError):
            rr.rollback_registry_crash_safe(
                db_path=work_unexp_wal / "model_registry.db",
                conversations_db_path=work_unexp_wal / "conversations.db",
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=uw_live,
                fault_hook=lambda p: (_ for _ in ()).throw(SimulatedCrashError(p)) if p == "before_wal_reconciliation" else None,
            )
        (work_unexp_wal / "model_registry.db-wal").write_bytes(b"ROGUE_WAL_BYTES")
        with self.assertRaises(rr.AmbiguousRecoveryStateError):
            rr.rollback_registry_crash_safe(
                db_path=work_unexp_wal / "model_registry.db",
                conversations_db_path=work_unexp_wal / "conversations.db",
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=uw_live,
            )
        self.assertIsNotNone(inspect_maintenance_marker(work_unexp_wal))

        # 4i. Unexpected/invalid marker states fail closed cleanly without deleting marker
        for bad_state in ("PRECHECK_AND_LOCK", "COMPLETED", "UNKNOWN_STATE"):
            st_dir = self.root / f"bad_state_{bad_state}"
            st_dir.mkdir()
            shutil.copy2(archive_dir / "conversations.db", st_dir / "conversations.db")
            _build_registry_db(st_dir / "model_registry.db", populate_wal=False, extra_model_suffix=f"st_{bad_state}")
            st_live = _capture_live_expected(st_dir)
            bad_marker = marker_payload.to_dict()
            bad_marker["state"] = bad_state
            bad_marker["data_dir"] = str(st_dir)
            bad_m_path = st_dir / MAINTENANCE_MARKER_FILENAME
            bad_m_path.write_text(json.dumps(bad_marker), encoding="utf-8")
            rr.apply_and_verify_owner_acl(bad_m_path)
            with self.assertRaises(MaintenanceIncompleteError):
                assert_no_incomplete_maintenance(st_dir)
            with self.assertRaises(MaintenanceIncompleteError):
                rr.rollback_registry_crash_safe(
                    db_path=st_dir / "model_registry.db",
                    conversations_db_path=st_dir / "conversations.db",
                    archive_dir=archive_dir,
                    expected_manifest_sha256=manifest_sha,
                    expected_live_hashes=st_live,
                )
            self.assertTrue(bad_m_path.exists())

    # 5. Concurrent rollback lock, external SQLite handle detection, and production isolation
    def test_concurrent_rollback_external_handle_and_production_isolation(self) -> None:
        seed_dir = self.root / "seed_lock"
        seed_dir.mkdir()
        _build_registry_db(seed_dir / "model_registry.db", populate_wal=False)
        _build_conversations_db(seed_dir / "conversations.db")
        archive_dir = self.backup_root / "lock_archive"
        manifest_sha, _ = _write_archive_from_dir(archive_dir, seed_dir, include_wal=False)

        work_dir = self.root / "lock_live"
        work_dir.mkdir()
        live_db = work_dir / "model_registry.db"
        live_conv = work_dir / "conversations.db"
        shutil.copy2(archive_dir / "conversations.db", live_conv)
        _build_registry_db(live_db, populate_wal=False, extra_model_suffix="lock_t")
        live_expected = _capture_live_expected(work_dir)

        # 5a. Production path rejected unconditionally under isolation mode (even with --authorize-production-maintenance)
        prod_expected = rr.ExpectedIncidentHashes(
            db_sha256="A" * 64,
            wal_sha256=rr.SIDECAR_ABSENT,
            shm_sha256=rr.SIDECAR_ABSENT,
            conversations_sha256="B" * 64,
        )
        with self.assertRaises((IsolationViolationError, rr.RecoverySafetyError)):
            rr.rollback_registry_crash_safe(
                db_path=PRODUCTION_DATA_DIR / "model_registry.db",
                conversations_db_path=PRODUCTION_DATA_DIR / "conversations.db",
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=prod_expected,
            )
        with self.assertRaises((IsolationViolationError, rr.RecoverySafetyError)):
            rr.rollback_registry_crash_safe(
                db_path=PRODUCTION_DATA_DIR / "model_registry.db",
                conversations_db_path=PRODUCTION_DATA_DIR / "conversations.db",
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=prod_expected,
                allow_production_maintenance=True,
            )
        with self.assertRaises((IsolationViolationError, rr.RecoverySafetyError)):
            rr.main(
                _full_cli_rollback_args(
                    live_db=PRODUCTION_DATA_DIR / "model_registry.db",
                    live_conv=PRODUCTION_DATA_DIR / "conversations.db",
                    archive_dir=archive_dir,
                    manifest_sha=manifest_sha,
                    live_expected=prod_expected,
                    authorize_prod=True,
                )
            )

        # 5a-ii. POSIX external handle probe unavailable refuses production maintenance cleanly
        with patch.object(rr.shutil, "which", return_value=None):
            with self.assertRaises(rr.RecoverySafetyError):
                rr._assert_no_external_file_handles(
                    [live_db],
                    require_posix_tools=True,
                    _os_name="posix",
                )
            self.assertFalse(
                rr._assert_no_external_file_handles(
                    [live_db],
                    require_posix_tools=False,
                    _os_name="posix",
                )
            )

        # 5b. Concurrent rollback blocked by DataDirInstanceLock
        holder_code = """
import json, sys
from services.instance_lock import DataDirInstanceLock
with DataDirInstanceLock() as lock:
    print(json.dumps({"status": "LOCKED"}), flush=True)
    sys.stdin.readline()
"""
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_code],
            cwd=str(BACKEND_DIR),
            env=isolated_subprocess_env(data_dir=work_dir, require_isolated="1"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout is not None
            line = holder.stdout.readline()
            self.assertEqual(json.loads(line)["status"], "LOCKED")
            with self.assertRaises(InstanceLockError):
                rr.rollback_registry_crash_safe(
                    db_path=live_db,
                    conversations_db_path=live_conv,
                    archive_dir=archive_dir,
                    expected_manifest_sha256=manifest_sha,
                    expected_live_hashes=live_expected,
                )
            self.assertFalse((work_dir / MAINTENANCE_MARKER_FILENAME).exists())
        finally:
            if holder.stdin:
                try:
                    holder.stdin.write("\n")
                    holder.stdin.flush()
                except OSError:
                    pass
            holder.wait(timeout=10)

        # 5c. External non-OpenModelHub SQLite process handle detected cleanly before marker creation
        ext_code = f"""
import json, sqlite3, sys
conn = sqlite3.connect({str(live_db)!r})
conn.execute("SELECT count(*) FROM models").fetchone()
print(json.dumps({{"status": "OPEN"}}), flush=True)
sys.stdin.readline()
conn.close()
"""
        ext_proc = subprocess.Popen(
            [sys.executable, "-c", ext_code],
            cwd=str(BACKEND_DIR),
            env=isolated_subprocess_env(data_dir=work_dir, require_isolated="1"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert ext_proc.stdout is not None
            ext_line = ext_proc.stdout.readline()
            self.assertEqual(json.loads(ext_line)["status"], "OPEN")
            with self.assertRaises(rr.ExternalProcessContentionError):
                rr.rollback_registry_crash_safe(
                    db_path=live_db,
                    conversations_db_path=live_conv,
                    archive_dir=archive_dir,
                    expected_manifest_sha256=manifest_sha,
                    expected_live_hashes=live_expected,
                )
            self.assertFalse((work_dir / MAINTENANCE_MARKER_FILENAME).exists())
        finally:
            if ext_proc.stdin:
                try:
                    ext_proc.stdin.write("\n")
                    ext_proc.stdin.flush()
                except OSError:
                    pass
            ext_proc.wait(timeout=10)

    # 6. Conversations database strict preservation & replace-mode blocking (Phase 113S-4C2F)
    def test_conversations_preservation_and_replace_restrictions(self) -> None:
        seed_dir = self.root / "seed_conv_sec"
        seed_dir.mkdir()
        _build_registry_db(seed_dir / "model_registry.db", populate_wal=False)
        _build_conversations_db(seed_dir / "conversations.db", title="Archive Chat")
        archive_dir = self.backup_root / "conv_sec_archive"
        manifest_sha, archive_hashes = _write_archive_from_dir(archive_dir, seed_dir, include_wal=False)

        # 6a. Changed conversations.db causes fail-closed rejection without marker or DB edits
        w_changed = self.root / "conv_changed"
        w_changed.mkdir()
        _build_conversations_db(w_changed / "conversations.db", title="Different Chat")
        _build_registry_db(w_changed / "model_registry.db", populate_wal=False, extra_model_suffix="c_diff")
        live_exp_changed = _capture_live_expected(w_changed)
        pre_reg_sha = live_exp_changed.db_sha256
        pre_conv_sha = live_exp_changed.conversations_sha256

        with self.assertRaises(rr.RecoverySafetyError):
            rr.rollback_registry_crash_safe(
                db_path=w_changed / "model_registry.db",
                conversations_db_path=w_changed / "conversations.db",
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=live_exp_changed,
            )
        cli_changed = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "registry_recovery.py"),
                *_full_cli_rollback_args(
                    live_db=w_changed / "model_registry.db",
                    live_conv=w_changed / "conversations.db",
                    archive_dir=archive_dir,
                    manifest_sha=manifest_sha,
                    live_expected=live_exp_changed,
                ),
            ],
            cwd=str(BACKEND_DIR),
            env=isolated_subprocess_env(data_dir=w_changed, require_isolated="1"),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertNotEqual(cli_changed.returncode, 0)
        self.assertFalse((w_changed / MAINTENANCE_MARKER_FILENAME).exists())
        self.assertEqual(rr.compute_file_sha256(w_changed / "model_registry.db"), pre_reg_sha)
        self.assertEqual(rr.compute_file_sha256(w_changed / "conversations.db"), pre_conv_sha)

        # 6b. Existing conversations.db-wal (zero-byte and populated) causes rejection
        for wal_kind, wal_bytes in (("zero", b""), ("populated", b"SQLITE_WAL_FRAME_DATA")):
            with self.subTest(conv_wal=wal_kind):
                w_wal = self.root / f"conv_wal_{wal_kind}"
                w_wal.mkdir()
                shutil.copy2(archive_dir / "conversations.db", w_wal / "conversations.db")
                _build_registry_db(w_wal / "model_registry.db", populate_wal=False, extra_model_suffix=f"cw_{wal_kind}")
                live_exp = _capture_live_expected(w_wal)
                (w_wal / "conversations.db-wal").write_bytes(wal_bytes)
                with self.assertRaises(rr.RecoverySafetyError):
                    rr.rollback_registry_crash_safe(
                        db_path=w_wal / "model_registry.db",
                        conversations_db_path=w_wal / "conversations.db",
                        archive_dir=archive_dir,
                        expected_manifest_sha256=manifest_sha,
                        expected_live_hashes=live_exp,
                    )
                self.assertFalse((w_wal / MAINTENANCE_MARKER_FILENAME).exists())
                self.assertEqual(rr.compute_file_sha256(w_wal / "model_registry.db"), live_exp.db_sha256)

        # 6c. Existing conversations.db-shm causes rejection
        w_shm = self.root / "conv_shm"
        w_shm.mkdir()
        shutil.copy2(archive_dir / "conversations.db", w_shm / "conversations.db")
        _build_registry_db(w_shm / "model_registry.db", populate_wal=False, extra_model_suffix="c_shm")
        live_exp_shm = _capture_live_expected(w_shm)
        (w_shm / "conversations.db-shm").write_bytes(b"\x00" * 32768)
        with self.assertRaises(rr.RecoverySafetyError):
            rr.rollback_registry_crash_safe(
                db_path=w_shm / "model_registry.db",
                conversations_db_path=w_shm / "conversations.db",
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=live_exp_shm,
            )
        self.assertFalse((w_shm / MAINTENANCE_MARKER_FILENAME).exists())

        # 6d. Populated conversation WAL cannot be ignored via SQLite immutable mode
        w_pop_conv = self.root / "conv_pop_wal_direct"
        w_pop_conv.mkdir()
        conv_pop = w_pop_conv / "conversations.db"
        conversation_storage.initialize_database(conv_pop)
        c_conn = conversation_storage.get_connection(conv_pop)
        try:
            c_conn.execute("PRAGMA wal_autocheckpoint = 0")
            conversation_storage.create_conversation(c_conn, model="llama3.2:latest", title="Base Conv")
            c_conn.commit()
            c_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conversation_storage.create_conversation(c_conn, model="llama3.2:latest", title="Uncheckpointed WAL Conv")
            c_conn.commit()
            wal_p = Path(f"{conv_pop}-wal")
            shm_p = Path(f"{conv_pop}-shm")
            snap_wal = wal_p.read_bytes()
            snap_shm = shm_p.read_bytes()
        finally:
            c_conn.close()
        wal_p.write_bytes(snap_wal)
        shm_p.write_bytes(snap_shm)
        with self.assertRaises(rr.IntegrityVerificationError):
            rr._verify_conversations_integrity_ro(conv_pop)

        # 6e. Existing marker with conversations_action='replace' cannot bypass via Python API, CLI, or marker removal
        w_legacy = self.root / "legacy_replace_marker"
        w_legacy.mkdir()
        shutil.copy2(archive_dir / "conversations.db", w_legacy / "conversations.db")
        _build_registry_db(w_legacy / "model_registry.db", populate_wal=False, extra_model_suffix="leg_rep")
        live_exp_leg = _capture_live_expected(w_legacy)
        pre_leg_db = live_exp_leg.db_sha256
        pre_leg_conv = live_exp_leg.conversations_sha256
        replace_marker_dict = rr.MaintenanceMarker(
            schema_version=1,
            operation_id="legacyrep123456",
            operation_type="registry_rollback",
            state="VERIFIED",
            data_dir=str(w_legacy),
            archive_dir=str(archive_dir),
            archive_manifest_sha256=manifest_sha,
            stage_dir_name=".rollback_stage.legacyrep123456",
            quarantine_dir_name=".rollback_quarantine.legacyrep123456",
            expected_target_hashes=archive_hashes,
            expected_pre_incident_hashes={
                "model_registry.db": live_exp_leg.db_sha256,
                "model_registry.db-wal": str(live_exp_leg.wal_sha256),
                "model_registry.db-shm": str(live_exp_leg.shm_sha256),
                "conversations.db": pre_leg_conv,
            },
            conversations_action="replace",
            wal_mode_expected="absent_wal",
            verification_started=True,
            expected_logical_digest_sha256=None,
            expected_table_counts=None,
            created_at_utc="2026-12-03T00:00:00Z",
            updated_at_utc="2026-12-03T00:00:00Z",
        )
        # Writing new replace-action marker via Python API is refused cleanly
        with self.assertRaises(rr.MaintenanceStateError):
            write_maintenance_marker_atomic(w_legacy, replace_marker_dict)

        legacy_m_path = w_legacy / MAINTENANCE_MARKER_FILENAME
        legacy_m_path.write_text(json.dumps(replace_marker_dict.to_dict(), indent=2), encoding="utf-8")
        rr.apply_and_verify_owner_acl(legacy_m_path)
        _assert_startup_fails_closed(w_legacy, self)

        with self.assertRaises(rr.RecoverySafetyError):
            rr.rollback_registry_crash_safe(
                db_path=w_legacy / "model_registry.db",
                conversations_db_path=w_legacy / "conversations.db",
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=live_exp_leg,
            )
        cli_rep = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "registry_recovery.py"),
                *_full_cli_rollback_args(
                    live_db=w_legacy / "model_registry.db",
                    live_conv=w_legacy / "conversations.db",
                    archive_dir=archive_dir,
                    manifest_sha=manifest_sha,
                    live_expected=live_exp_leg,
                    operation_id="legacyrep123456",
                ),
            ],
            cwd=str(BACKEND_DIR),
            env=isolated_subprocess_env(data_dir=w_legacy, require_isolated="1"),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertNotEqual(cli_rep.returncode, 0)
        with self.assertRaises(rr.MaintenanceStateError):
            remove_maintenance_marker(w_legacy, expected_operation_id="legacyrep123456")
        self.assertTrue(legacy_m_path.exists())
        self.assertEqual(rr.compute_file_sha256(w_legacy / "model_registry.db"), pre_leg_db)
        self.assertEqual(rr.compute_file_sha256(w_legacy / "conversations.db"), pre_leg_conv)

    # 7. CLI & Python API strict hash-pinning, sidecar expectations, and resume binding (Phase 113S-4C2F)
    def test_cli_and_api_hash_pinning_sidecars_and_resume_binding(self) -> None:
        seed_dir = self.root / "seed_pins"
        seed_dir.mkdir()
        _build_registry_db(seed_dir / "model_registry.db", populate_wal=False)
        _build_conversations_db(seed_dir / "conversations.db")
        archive_dir = self.backup_root / "pins_archive"
        manifest_sha, _ = _write_archive_from_dir(archive_dir, seed_dir, include_wal=False)

        alt_seed = self.root / "alt_seed_pins"
        alt_seed.mkdir()
        _build_registry_db(alt_seed / "model_registry.db", populate_wal=False, extra_model_suffix="alt")
        shutil.copy2(archive_dir / "conversations.db", alt_seed / "conversations.db")
        alt_archive = self.backup_root / "alt_pins_archive"
        alt_manifest_sha, _ = _write_archive_from_dir(alt_archive, alt_seed, include_wal=False)

        work_dir = self.root / "pins_live"
        work_dir.mkdir()
        live_db = work_dir / "model_registry.db"
        live_conv = work_dir / "conversations.db"
        shutil.copy2(archive_dir / "conversations.db", live_conv)
        conv_stat_before = os.stat(live_conv)
        _build_registry_db(live_db, populate_wal=False, extra_model_suffix="pins_live")
        (work_dir / "model_registry.db-wal").write_bytes(b"")
        live_exp = _capture_live_expected(work_dir)

        def _assert_live_untouched() -> None:
            self.assertFalse((work_dir / MAINTENANCE_MARKER_FILENAME).exists())
            self.assertEqual(rr.compute_file_sha256(live_db), live_exp.db_sha256)
            self.assertEqual(rr.compute_file_sha256(live_conv), str(live_exp.conversations_sha256))

        # 7a. Python API rejects missing expected_manifest_sha256 and missing expected_live_hashes
        with self.assertRaises(rr.RecoverySafetyError):
            rr.rollback_registry_crash_safe(
                db_path=live_db,
                conversations_db_path=live_conv,
                archive_dir=archive_dir,
                expected_manifest_sha256=None,
                expected_live_hashes=live_exp,
            )
        _assert_live_untouched()

        with self.assertRaises(rr.RecoverySafetyError):
            rr.rollback_registry_crash_safe(
                db_path=live_db,
                conversations_db_path=live_conv,
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=None,
            )
        _assert_live_untouched()

        # 7b. CLI rejects omitting any mandatory pinning flag before touching live files
        base_args = _full_cli_rollback_args(
            live_db=live_db,
            live_conv=live_conv,
            archive_dir=archive_dir,
            manifest_sha=manifest_sha,
            live_expected=live_exp,
        )
        for omit_flag in (
            "--expected-manifest-sha256",
            "--expected-db-sha256",
            "--expected-wal-sha256",
            "--expected-shm-sha256",
            "--expected-conversations-sha256",
        ):
            idx = base_args.index(omit_flag)
            trimmed = base_args[:idx] + base_args[idx + 2 :]
            with self.subTest(omitted_flag=omit_flag):
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                    rr.main(trimmed)
                self.assertEqual(cm.exception.code, 2)
                _assert_live_untouched()

        # 7c. Wrong manifest hash & unexpected sidecar expectations fail cleanly on API and CLI
        with self.assertRaises(rr.BackupVerificationError):
            rr.main(
                _full_cli_rollback_args(
                    live_db=live_db,
                    live_conv=live_conv,
                    archive_dir=archive_dir,
                    manifest_sha="F" * 64,
                    live_expected=live_exp,
                )
            )
        _assert_live_untouched()

        bad_wal_absent = rr.ExpectedIncidentHashes(
            db_sha256=live_exp.db_sha256,
            wal_sha256=rr.SIDECAR_ABSENT,
            shm_sha256=live_exp.shm_sha256,
            conversations_sha256=live_exp.conversations_sha256,
        )
        bad_shm_present = rr.ExpectedIncidentHashes(
            db_sha256=live_exp.db_sha256,
            wal_sha256=live_exp.wal_sha256,
            shm_sha256="C" * 64,
            conversations_sha256=live_exp.conversations_sha256,
        )
        bad_db_hash = rr.ExpectedIncidentHashes(
            db_sha256="D" * 64,
            wal_sha256=live_exp.wal_sha256,
            shm_sha256=live_exp.shm_sha256,
            conversations_sha256=live_exp.conversations_sha256,
        )
        for bad_name, bad_spec in (
            ("wal_expected_absent_when_present", bad_wal_absent),
            ("shm_expected_digest_when_absent", bad_shm_present),
            ("db_digest_mismatch", bad_db_hash),
        ):
            with self.subTest(sidecar_case=bad_name):
                with self.assertRaises(rr.HashVerificationError):
                    rr.rollback_registry_crash_safe(
                        db_path=live_db,
                        conversations_db_path=live_conv,
                        archive_dir=archive_dir,
                        expected_manifest_sha256=manifest_sha,
                        expected_live_hashes=bad_spec,
                    )
                with self.assertRaises(rr.HashVerificationError):
                    rr.main(
                        _full_cli_rollback_args(
                            live_db=live_db,
                            live_conv=live_conv,
                            archive_dir=archive_dir,
                            manifest_sha=manifest_sha,
                            live_expected=bad_spec,
                        )
                    )
                _assert_live_untouched()

        # 7d. Interrupted rollback resume enforces archive identity, manifest, live hashes, and operation_id binding
        with self.assertRaises(SimulatedCrashError):
            rr.rollback_registry_crash_safe(
                db_path=live_db,
                conversations_db_path=live_conv,
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=live_exp,
                fault_hook=lambda p: (_ for _ in ()).throw(SimulatedCrashError(p)) if p == "after_db_replace_before_marker" else None,
            )
        m_res = inspect_maintenance_marker(work_dir)
        assert m_res is not None

        with self.assertRaises(rr.BackupVerificationError):
            rr.rollback_registry_crash_safe(
                db_path=live_db,
                conversations_db_path=live_conv,
                archive_dir=alt_archive,
                expected_manifest_sha256=alt_manifest_sha,
                expected_live_hashes=live_exp,
            )
        with self.assertRaises(rr.RecoverySafetyError):
            rr.rollback_registry_crash_safe(
                db_path=live_db,
                conversations_db_path=live_conv,
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=live_exp,
                expected_operation_id="wrongop999999",
            )
        with self.assertRaises(rr.HashVerificationError):
            rr.rollback_registry_crash_safe(
                db_path=live_db,
                conversations_db_path=live_conv,
                archive_dir=archive_dir,
                expected_manifest_sha256=manifest_sha,
                expected_live_hashes=bad_db_hash,
                expected_operation_id=m_res.operation_id,
            )

        # Resume cleanly via actual CLI `--mode rollback` with exact pins and operation binding
        cli_ok = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "registry_recovery.py"),
                *_full_cli_rollback_args(
                    live_db=live_db,
                    live_conv=live_conv,
                    archive_dir=archive_dir,
                    manifest_sha=manifest_sha,
                    live_expected=live_exp,
                    operation_id=m_res.operation_id,
                ),
            ],
            cwd=str(BACKEND_DIR),
            env=isolated_subprocess_env(data_dir=work_dir, require_isolated="1"),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(cli_ok.returncode, 0, cli_ok.stderr)
        res_json = json.loads(cli_ok.stdout)
        self.assertTrue(res_json["resumed"])
        self.assertTrue(res_json["marker_cleared"])
        self.assertEqual(res_json["conversations_action"], "preserve_unchanged")
        self.assertTrue(res_json["conversations_unchanged"])
        self.assertEqual(_read_model_names_wal_aware(live_db), ["llama3.2:latest"])
        conv_stat_after = os.stat(live_conv)
        self.assertEqual(conv_stat_after.st_ino, conv_stat_before.st_ino)
        self.assertEqual(conv_stat_after.st_mtime_ns, conv_stat_before.st_mtime_ns)
        _run_normal_lifespan(work_dir, self)

        # 7e. Valid fresh registry-only rollback via CLI `--mode rollback` (without prior interruption)
        fresh_cli_dir = self.root / "pins_fresh_cli"
        fresh_cli_dir.mkdir()
        f_db = fresh_cli_dir / "model_registry.db"
        f_conv = fresh_cli_dir / "conversations.db"
        shutil.copy2(archive_dir / "conversations.db", f_conv)
        f_conv_stat_before = os.stat(f_conv)
        _build_registry_db(f_db, populate_wal=False, extra_model_suffix="fresh_cli")
        f_exp = _capture_live_expected(fresh_cli_dir)
        cli_fresh = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "registry_recovery.py"),
                *_full_cli_rollback_args(
                    live_db=f_db,
                    live_conv=f_conv,
                    archive_dir=archive_dir,
                    manifest_sha=manifest_sha,
                    live_expected=f_exp,
                ),
            ],
            cwd=str(BACKEND_DIR),
            env=isolated_subprocess_env(data_dir=fresh_cli_dir, require_isolated="1"),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(cli_fresh.returncode, 0, cli_fresh.stderr)
        fresh_json = json.loads(cli_fresh.stdout)
        self.assertFalse(fresh_json["resumed"])
        self.assertTrue(fresh_json["marker_cleared"])
        self.assertEqual(_read_model_names_wal_aware(f_db), ["llama3.2:latest"])
        f_conv_stat_after = os.stat(f_conv)
        self.assertEqual(f_conv_stat_after.st_ino, f_conv_stat_before.st_ino)
        self.assertEqual(f_conv_stat_after.st_mtime_ns, f_conv_stat_before.st_mtime_ns)
        _run_normal_lifespan(fresh_cli_dir, self)


if __name__ == "__main__":
    unittest.main()
