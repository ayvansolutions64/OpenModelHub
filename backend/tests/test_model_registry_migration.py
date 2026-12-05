"""
OpenModelHub - Model Registry Schema Versioning & Migration Tests (Milestone 109 Phase 109B)

Verifies:
1. Fresh database initialization (tables, indexes, user_version == 1).
2. Legacy V0 database migration (data preservation, schema additions, user_version == 1).
3. Idempotent initialization.
4. Database-enforced active job uniqueness (idx_single_active_pull).
5. Connection pragmas (foreign keys, busy timeout, WAL mode).
"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from isolation_bootstrap import bootstrap_isolated_test_env

bootstrap_isolated_test_env()

import model_registry
from model_registry import (
    BUSY_TIMEOUT_MS,
    SCHEMA_VERSION,
    MigrationError,
    UnsupportedSchemaVersionError,
    get_connection,
    initialize_registry,
    run_migrations,
)


class ModelRegistryMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_registry.db"

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_fresh_database_initialization(self):
        """Empty database initializes all V1 tables, indexes, and user_version == 1."""
        initialize_registry(self.db_path)

        conn = get_connection(self.db_path)
        try:
            cursor = conn.cursor()
            cursor.execute("PRAGMA user_version")
            self.assertEqual(cursor.fetchone()[0], 1)

            # Check all expected tables exist
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
            tables = {row[0] for row in cursor.fetchall()}
            self.assertIn("models", tables)
            self.assertIn("model_installations", tables)
            self.assertIn("model_pull_jobs", tables)

            # Check expected indexes exist
            cursor.execute("SELECT name FROM sqlite_master WHERE type='index' ORDER BY name")
            indexes = {row[0] for row in cursor.fetchall()}
            self.assertIn("idx_installations_model_id", indexes)
            self.assertIn("idx_installations_status", indexes)
            self.assertIn("idx_single_active_pull", indexes)
            self.assertIn("idx_pull_jobs_status", indexes)
        finally:
            conn.close()

    def test_legacy_v0_database_migration(self):
        """Pre-Milestone-109 V0 database migrates to V1 while preserving existing rows."""
        # 1. Construct pre-Milestone-109 legacy database (user_version == 0)
        raw_conn = sqlite3.connect(str(self.db_path))
        raw_conn.execute("PRAGMA user_version = 0")
        raw_conn.executescript(
            """
            CREATE TABLE models (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_name TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'local',
                model_format TEXT,
                description TEXT,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            );

            CREATE TABLE model_installations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model_id INTEGER NOT NULL,
                runtime TEXT NOT NULL,
                runtime_model_id TEXT NOT NULL,
                install_path TEXT,
                status TEXT NOT NULL DEFAULT 'unknown',
                installed_at TEXT,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE,
                UNIQUE (runtime, runtime_model_id)
            );

            CREATE INDEX idx_installations_model_id ON model_installations(model_id);
            CREATE INDEX idx_installations_status ON model_installations(status);
            """
        )

        # Insert representative legacy data
        raw_conn.execute(
            """
            INSERT INTO models (canonical_name, display_name, source, model_format, description, metadata_json)
            VALUES ('llama3.2:1b', 'Llama 3.2 1B', 'ollama', 'gguf', 'Lightweight test model', '{"size": 1300000000}')
            """
        )
        model_id = raw_conn.execute("SELECT id FROM models WHERE canonical_name = 'llama3.2:1b'").fetchone()[0]
        raw_conn.execute(
            """
            INSERT INTO model_installations (model_id, runtime, runtime_model_id, status, installed_at, metadata_json)
            VALUES (?, 'ollama', 'llama3.2:1b', 'installed', '2026-11-09T12:00:00Z', '{"digest": "abc1234"}')
            """,
            (model_id,),
        )
        raw_conn.commit()
        raw_conn.close()

        # 2. Run migration via initialize_registry
        initialize_registry(self.db_path)

        # 3. Verify user_version bumped to 1
        conn = get_connection(self.db_path)
        try:
            cur = conn.cursor()
            cur.execute("PRAGMA user_version")
            self.assertEqual(cur.fetchone()[0], 1)

            # Verify existing data preserved byte-for-logical-content
            cur.execute(
                "SELECT canonical_name, display_name, source, model_format, description, metadata_json FROM models WHERE id = ?",
                (model_id,),
            )
            model_row = cur.fetchone()
            self.assertEqual(model_row[0], "llama3.2:1b")
            self.assertEqual(model_row[1], "Llama 3.2 1B")
            self.assertEqual(model_row[2], "ollama")
            self.assertEqual(model_row[3], "gguf")
            self.assertEqual(model_row[4], "Lightweight test model")
            self.assertEqual(json.loads(model_row[5]), {"size": 1300000000})

            cur.execute(
                "SELECT runtime, runtime_model_id, status, installed_at, metadata_json FROM model_installations WHERE model_id = ?",
                (model_id,),
            )
            inst_row = cur.fetchone()
            self.assertEqual(inst_row[0], "ollama")
            self.assertEqual(inst_row[1], "llama3.2:1b")
            self.assertEqual(inst_row[2], "installed")
            self.assertEqual(inst_row[3], "2026-11-09T12:00:00Z")
            self.assertEqual(json.loads(inst_row[4]), {"digest": "abc1234"})

            # Verify model_pull_jobs table and indexes were added
            cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='model_pull_jobs'")
            self.assertIsNotNone(cur.fetchone())

            cur.execute("SELECT name FROM sqlite_master WHERE type='index' AND name='idx_single_active_pull'")
            self.assertIsNotNone(cur.fetchone())
        finally:
            conn.close()

    def test_idempotent_initialization(self):
        """Repeated initialization against a V1 database leaves schema and data intact."""
        initialize_registry(self.db_path)

        # Seed data into V1
        conn = get_connection(self.db_path)
        try:
            conn.execute(
                "INSERT INTO models (canonical_name, display_name) VALUES ('phi3:mini', 'Phi-3 Mini')"
            )
            conn.execute(
                """
                INSERT INTO model_pull_jobs (id, runtime, model, status, progress, message, created_at, updated_at)
                VALUES ('job-1', 'ollama', 'phi3:mini', 'completed', 100.0, 'Done', '2026-11-09T00:00:00Z', '2026-11-09T00:00:00Z')
                """
            )
            conn.commit()
        finally:
            conn.close()

        # Re-initialize multiple times
        initialize_registry(self.db_path)
        initialize_registry(self.db_path)

        # Verify nothing was mutated or lost
        conn = get_connection(self.db_path)
        try:
            cur = conn.cursor()
            cur.execute("PRAGMA user_version")
            self.assertEqual(cur.fetchone()[0], 1)

            cur.execute("SELECT canonical_name FROM models")
            self.assertEqual([r[0] for r in cur.fetchall()], ["phi3:mini"])

            cur.execute("SELECT id, status FROM model_pull_jobs")
            self.assertEqual([dict(r) for r in cur.fetchall()], [{"id": "job-1", "status": "completed"}])
        finally:
            conn.close()

    def test_active_job_uniqueness_constraint(self):
        """Partial index idx_single_active_pull prevents duplicate active pulls for same runtime/model."""
        initialize_registry(self.db_path)
        conn = get_connection(self.db_path)
        try:
            # 1. Insert first downloading job
            conn.execute(
                """
                INSERT INTO model_pull_jobs (id, runtime, model, status, progress, created_at, updated_at)
                VALUES ('job-1', 'ollama', 'qwen2.5:3b', 'downloading', 15.0, '2026-11-09T00:00:00Z', '2026-11-09T00:00:00Z')
                """
            )
            conn.commit()

            # 2. Attempting second active job (queued or downloading) for same runtime + model must fail
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO model_pull_jobs (id, runtime, model, status, progress, created_at, updated_at)
                    VALUES ('job-2', 'ollama', 'qwen2.5:3b', 'queued', 0.0, '2026-11-09T00:00:01Z', '2026-11-09T00:00:01Z')
                    """
                )
                conn.commit()

            # 3. But a historical terminal job (completed, failed, cancelled, interrupted) is allowed
            conn.execute(
                """
                INSERT INTO model_pull_jobs (id, runtime, model, status, progress, created_at, updated_at)
                VALUES ('job-old', 'ollama', 'qwen2.5:3b', 'completed', 100.0, '2026-11-08T00:00:00Z', '2026-11-08T00:00:00Z')
                """
            )
            conn.commit()

            # 4. Same model on a different runtime identifier is allowed
            conn.execute(
                """
                INSERT INTO model_pull_jobs (id, runtime, model, status, progress, created_at, updated_at)
                VALUES ('job-diff-runtime', 'vllm', 'qwen2.5:3b', 'downloading', 0.0, '2026-11-09T00:00:02Z', '2026-11-09T00:00:02Z')
                """
            )
            conn.commit()

            # 5. Different model on same runtime is allowed
            conn.execute(
                """
                INSERT INTO model_pull_jobs (id, runtime, model, status, progress, created_at, updated_at)
                VALUES ('job-diff-model', 'ollama', 'mistral:7b', 'downloading', 0.0, '2026-11-09T00:00:03Z', '2026-11-09T00:00:03Z')
                """
            )
            conn.commit()

            # Verify total count
            cur = conn.execute("SELECT COUNT(*) FROM model_pull_jobs")
            self.assertEqual(cur.fetchone()[0], 4)
        finally:
            conn.close()

    def test_pragmas_and_wal_mode(self):
        """Connection pragmas (foreign keys, busy timeout, WAL mode) configure properly."""
        initialize_registry(self.db_path)
        conn = get_connection(self.db_path)
        try:
            cur = conn.cursor()
            # Foreign keys
            cur.execute("PRAGMA foreign_keys")
            self.assertEqual(cur.fetchone()[0], 1)

            # Busy timeout
            cur.execute("PRAGMA busy_timeout")
            self.assertEqual(cur.fetchone()[0], BUSY_TIMEOUT_MS)

            # WAL mode on file-backed database
            cur.execute("PRAGMA journal_mode")
            self.assertEqual(cur.fetchone()[0].lower(), "wal")
        finally:
            conn.close()

    def test_unsupported_future_version_raises(self):
        """Database with schema version newer than SCHEMA_VERSION raises UnsupportedSchemaVersionError."""
        raw_conn = sqlite3.connect(str(self.db_path))
        raw_conn.execute("PRAGMA user_version = 99")
        raw_conn.commit()
        raw_conn.close()

        conn = get_connection(self.db_path)
        try:
            with self.assertRaises(UnsupportedSchemaVersionError):
                run_migrations(conn)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
