"""
OpenModelHub - Model Registry Persistence (Milestone 109 Phase 109B)

Provides a versioned SQLite persistence layer for registered models, installations,
and durable download jobs with WAL journaling, foreign keys, busy timeout, and
deterministic migration management.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from pathlib import Path
import sqlite3
from typing import Any


from config import get_model_registry_db_path, validate_storage_path
from services.maintenance_state import assert_no_incomplete_maintenance

# Optional explicit test override; None resolves lazily via centralized config.
DATABASE_PATH: Path | None = None
BUSY_TIMEOUT_MS = 5000
SCHEMA_VERSION = 1


class ModelRegistryError(Exception):
    """Base exception for model registry storage failures."""


class UnsupportedSchemaVersionError(ModelRegistryError):
    """The database schema version is newer than supported by this software version."""


class MigrationError(ModelRegistryError):
    """Database schema migration failed."""


class DuplicateActiveJobError(ModelRegistryError):
    """An active pull job already exists for the specified runtime and model."""


class PullJobNotFoundError(ModelRegistryError):
    """The requested model pull job does not exist."""


# --- Schema Definition Statements ---

SCHEMA_V1_STATEMENTS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS models (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        canonical_name TEXT NOT NULL UNIQUE,
        display_name TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'local',
        model_format TEXT,
        description TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL DEFAULT (
            strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        ),
        updated_at TEXT NOT NULL DEFAULT (
            strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        )
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS model_installations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        model_id INTEGER NOT NULL,
        runtime TEXT NOT NULL,
        runtime_model_id TEXT NOT NULL,
        install_path TEXT,
        status TEXT NOT NULL DEFAULT 'unknown',
        installed_at TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL DEFAULT (
            strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        ),
        updated_at TEXT NOT NULL DEFAULT (
            strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        ),
        FOREIGN KEY (model_id) REFERENCES models(id)
            ON DELETE CASCADE,
        UNIQUE (runtime, runtime_model_id)
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_installations_model_id
        ON model_installations(model_id);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_installations_status
        ON model_installations(status);
    """,
    """
    CREATE TABLE IF NOT EXISTS model_pull_jobs (
        id TEXT PRIMARY KEY,
        runtime TEXT NOT NULL,
        model TEXT NOT NULL,
        status TEXT NOT NULL
            CHECK (
                status IN (
                    'queued',
                    'downloading',
                    'completed',
                    'failed',
                    'cancelled',
                    'interrupted'
                )
            ),
        progress REAL NOT NULL DEFAULT 0.0,
        completed_bytes INTEGER NOT NULL DEFAULT 0,
        total_bytes INTEGER,
        message TEXT,
        error_message TEXT,
        created_at TEXT NOT NULL DEFAULT (
            strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        ),
        updated_at TEXT NOT NULL DEFAULT (
            strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        ),
        completed_at TEXT
    );
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_single_active_pull
        ON model_pull_jobs(runtime, model)
        WHERE status IN ('queued', 'downloading');
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_pull_jobs_status
        ON model_pull_jobs(status);
    """,
]

MIGRATION_V0_TO_V1_STATEMENTS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS model_pull_jobs (
        id TEXT PRIMARY KEY,
        runtime TEXT NOT NULL,
        model TEXT NOT NULL,
        status TEXT NOT NULL
            CHECK (
                status IN (
                    'queued',
                    'downloading',
                    'completed',
                    'failed',
                    'cancelled',
                    'interrupted'
                )
            ),
        progress REAL NOT NULL DEFAULT 0.0,
        completed_bytes INTEGER NOT NULL DEFAULT 0,
        total_bytes INTEGER,
        message TEXT,
        error_message TEXT,
        created_at TEXT NOT NULL DEFAULT (
            strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        ),
        updated_at TEXT NOT NULL DEFAULT (
            strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        ),
        completed_at TEXT
    );
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_single_active_pull
        ON model_pull_jobs(runtime, model)
        WHERE status IN ('queued', 'downloading');
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_pull_jobs_status
        ON model_pull_jobs(status);
    """,
]


def _resolve_db_path(db_path: Path | str | None = None) -> Path:
    """Resolve and validate model registry database path before filesystem access."""
    if db_path is not None:
        return validate_storage_path(db_path, allow_memory=True)
    if DATABASE_PATH is not None:
        return validate_storage_path(DATABASE_PATH, allow_memory=True)
    return get_model_registry_db_path()


def get_connection(db_path: Path | str | None = None) -> sqlite3.Connection:
    """
    Open an isolated SQLite connection with configured connection pragmas.

    Validates path safety and test isolation before directory creation or SQLite open.
    Applies:
    - PRAGMA foreign_keys = ON
    - PRAGMA busy_timeout = 5000
    - sqlite3.Row row_factory
    """
    target_path = _resolve_db_path(db_path)
    if str(target_path) != ":memory:":
        assert_no_incomplete_maintenance(target_path.parent)
        target_path.parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(
        str(target_path),
        timeout=BUSY_TIMEOUT_MS / 1000.0,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return connection


def run_migrations(connection: sqlite3.Connection) -> int:
    """
    Atomically apply versioned schema migrations using PRAGMA user_version.

    Differentiates between:
    - Empty database (user_version == 0, no tables): applies full V1 schema.
    - Legacy unversioned database (user_version == 0, existing models/installations):
      preserves all existing rows and adds model_pull_jobs and required indexes.

    Raises:
        UnsupportedSchemaVersionError: If database schema version is newer than SCHEMA_VERSION.
        MigrationError: If migration execution fails.
    """
    cursor = connection.cursor()
    cursor.execute("PRAGMA user_version")
    current_version = cursor.fetchone()[0]

    if current_version == SCHEMA_VERSION:
        return current_version

    if current_version > SCHEMA_VERSION:
        raise UnsupportedSchemaVersionError(
            f"Database schema version {current_version} is newer than supported version {SCHEMA_VERSION}."
        )

    connection.execute("BEGIN IMMEDIATE")
    try:
        if current_version == 0:
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='models'"
            )
            has_legacy = cursor.fetchone() is not None

            if not has_legacy:
                for statement in SCHEMA_V1_STATEMENTS:
                    connection.execute(statement)
            else:
                for statement in MIGRATION_V0_TO_V1_STATEMENTS:
                    connection.execute(statement)

        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        connection.execute("COMMIT")
        return SCHEMA_VERSION
    except Exception as exc:
        connection.execute("ROLLBACK")
        raise MigrationError(f"Database migration to version {SCHEMA_VERSION} failed: {exc}") from exc


def initialize_registry(db_path: Path | str | None = None) -> None:
    """
    Initialize the model registry database, configure WAL mode where supported,
    and apply versioned migrations.

    This operation is fully idempotent: running repeatedly on a V1 database
    performs no destructive operations.
    """
    target_path = _resolve_db_path(db_path)
    connection = get_connection(target_path)
    try:
        # Configure WAL journal mode outside schema migration transaction
        if str(target_path) != ":memory:":
            connection.execute("PRAGMA journal_mode = WAL")
        run_migrations(connection)
    finally:
        connection.close()


@contextlib.contextmanager
def _managed_connection(
    connection: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
) -> Iterator[sqlite3.Connection]:
    """
    Context manager yielding an existing connection or a newly opened managed connection.
    If a new connection is opened, it commits on success and closes in a finally block.
    """
    if connection is not None:
        yield connection
    else:
        conn = get_connection(db_path)
        try:
            with conn:
                yield conn
        finally:
            conn.close()


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    """Convert a sqlite3.Row from model_pull_jobs to a dictionary with typed fields."""
    if row is None:
        return None
    data = dict(row)
    if "progress" in data and data["progress"] is not None:
        data["progress"] = float(data["progress"])
    return data


def create_pull_job(
    *,
    job_id: str,
    runtime: str,
    model: str,
    status: str = "queued",
    progress: float = 0.0,
    completed_bytes: int = 0,
    total_bytes: int | None = None,
    message: str | None = None,
    connection: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """
    Persist a new model pull job.

    Enforces that only one active job ('queued' or 'downloading') can exist
    for a given (runtime, model) pair via the partial unique index.
    Raises DuplicateActiveJobError on conflict.
    """
    clean_model = model.strip()
    clean_runtime = runtime.strip().lower()
    default_msg = message or "Starting model download."

    with _managed_connection(connection, db_path) as conn:
        try:
            conn.execute(
                """
                INSERT INTO model_pull_jobs (
                    id, runtime, model, status, progress, completed_bytes, total_bytes, message
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    clean_runtime,
                    clean_model,
                    status,
                    float(progress),
                    int(completed_bytes),
                    total_bytes,
                    default_msg,
                ),
            )
        except sqlite3.IntegrityError as exc:
            err_msg = str(exc)
            if (
                "model_pull_jobs.runtime" in err_msg
                or "model_pull_jobs.model" in err_msg
                or "idx_single_active_pull" in err_msg
                or ("UNIQUE constraint failed" in err_msg and "model" in err_msg)
            ):
                raise DuplicateActiveJobError(
                    f"A download for model '{clean_model}' on runtime '{clean_runtime}' is already in progress."
                ) from exc
            raise ModelRegistryError(f"Failed to create pull job '{job_id}': {exc}") from exc

        row = get_pull_job(job_id, connection=conn, db_path=db_path)
        if row is None:
            raise ModelRegistryError(f"Created pull job '{job_id}' could not be re-read.")
        return row


def get_pull_job(
    job_id: str,
    connection: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Retrieve a model pull job by its unique identifier."""
    with _managed_connection(connection, db_path) as conn:
        cursor = conn.execute(
            """
            SELECT id, runtime, model, status, progress, completed_bytes, total_bytes,
                   message, error_message, created_at, updated_at, completed_at
            FROM model_pull_jobs
            WHERE id = ?
            """,
            (job_id,),
        )
        return _row_to_dict(cursor.fetchone())


def get_active_pull_job(
    runtime: str,
    model: str | None = None,
    connection: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """
    Retrieve an active ('queued' or 'downloading') pull job for a runtime,
    optionally filtered by model identifier.
    """
    clean_runtime = runtime.strip().lower()
    with _managed_connection(connection, db_path) as conn:
        if model is not None:
            clean_model = model.strip()
            cursor = conn.execute(
                """
                SELECT id, runtime, model, status, progress, completed_bytes, total_bytes,
                       message, error_message, created_at, updated_at, completed_at
                FROM model_pull_jobs
                WHERE runtime = ? AND model = ? AND status IN ('queued', 'downloading')
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (clean_runtime, clean_model),
            )
        else:
            cursor = conn.execute(
                """
                SELECT id, runtime, model, status, progress, completed_bytes, total_bytes,
                       message, error_message, created_at, updated_at, completed_at
                FROM model_pull_jobs
                WHERE runtime = ? AND status IN ('queued', 'downloading')
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (clean_runtime,),
            )
        return _row_to_dict(cursor.fetchone())


def list_active_pull_jobs(
    runtime: str | None = None,
    connection: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """List all pull jobs currently in 'queued' or 'downloading' status."""
    with _managed_connection(connection, db_path) as conn:
        if runtime is not None:
            clean_runtime = runtime.strip().lower()
            cursor = conn.execute(
                """
                SELECT id, runtime, model, status, progress, completed_bytes, total_bytes,
                       message, error_message, created_at, updated_at, completed_at
                FROM model_pull_jobs
                WHERE runtime = ? AND status IN ('queued', 'downloading')
                ORDER BY created_at ASC
                """,
                (clean_runtime,),
            )
        else:
            cursor = conn.execute(
                """
                SELECT id, runtime, model, status, progress, completed_bytes, total_bytes,
                       message, error_message, created_at, updated_at, completed_at
                FROM model_pull_jobs
                WHERE status IN ('queued', 'downloading')
                ORDER BY created_at ASC
                """
            )
        return [_row_to_dict(r) for r in cursor.fetchall() if r is not None]  # type: ignore[misc]


def update_pull_job_progress(
    job_id: str,
    progress: float,
    completed_bytes: int,
    total_bytes: int | None = None,
    message: str | None = None,
    connection: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Update progress metrics and status message for an active pull job."""
    with _managed_connection(connection, db_path) as conn:
        conn.execute(
            """
            UPDATE model_pull_jobs
            SET progress = ?,
                completed_bytes = ?,
                total_bytes = COALESCE(?, total_bytes),
                message = COALESCE(?, message),
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE id = ? AND status IN ('queued', 'downloading')
            """,
            (float(progress), int(completed_bytes), total_bytes, message, job_id),
        )
        return get_pull_job(job_id, connection=conn, db_path=db_path)


def mark_pull_job_downloading(
    job_id: str,
    message: str | None = None,
    connection: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Transition a pull job from 'queued' to 'downloading' status."""
    default_msg = message or "Starting model download."
    with _managed_connection(connection, db_path) as conn:
        conn.execute(
            """
            UPDATE model_pull_jobs
            SET status = 'downloading',
                message = COALESCE(?, message),
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE id = ? AND status IN ('queued', 'downloading')
            """,
            (default_msg, job_id),
        )
        return get_pull_job(job_id, connection=conn, db_path=db_path)


def mark_pull_job_completed(
    job_id: str,
    message: str | None = "Model download completed.",
    progress: float = 100.0,
    completed_bytes: int | None = None,
    total_bytes: int | None = None,
    connection: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Mark a pull job as successfully completed."""
    with _managed_connection(connection, db_path) as conn:
        conn.execute(
            """
            UPDATE model_pull_jobs
            SET status = 'completed',
                progress = ?,
                completed_bytes = COALESCE(?, completed_bytes),
                total_bytes = COALESCE(?, total_bytes),
                message = COALESCE(?, message),
                completed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE id = ?
            """,
            (float(progress), completed_bytes, total_bytes, message, job_id),
        )
        return get_pull_job(job_id, connection=conn, db_path=db_path)


def mark_pull_job_failed(
    job_id: str,
    error_message: str,
    message: str | None = None,
    connection: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Mark a pull job as failed with diagnostic details."""
    final_message = message or error_message or "Model download failed."
    with _managed_connection(connection, db_path) as conn:
        conn.execute(
            """
            UPDATE model_pull_jobs
            SET status = 'failed',
                error_message = ?,
                message = ?,
                completed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE id = ?
            """,
            (error_message, final_message, job_id),
        )
        return get_pull_job(job_id, connection=conn, db_path=db_path)


def mark_pull_job_interrupted(
    job_id: str,
    message: str,
    error_message: str | None = None,
    connection: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Mark an active job as interrupted due to process restart."""
    with _managed_connection(connection, db_path) as conn:
        conn.execute(
            """
            UPDATE model_pull_jobs
            SET status = 'interrupted',
                message = ?,
                error_message = COALESCE(?, error_message),
                completed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE id = ?
            """,
            (message, error_message, job_id),
        )
        return get_pull_job(job_id, connection=conn, db_path=db_path)


def prune_terminal_pull_jobs(
    limit: int = 50,
    connection: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
) -> int:
    """
    Retain at most `limit` terminal pull jobs ('completed', 'failed', 'cancelled', 'interrupted').
    Prunes the oldest terminal jobs deterministically by completed_at / updated_at / created_at / id.
    Active jobs ('queued', 'downloading') are never pruned.
    """
    with _managed_connection(connection, db_path) as conn:
        cursor = conn.execute(
            """
            DELETE FROM model_pull_jobs
            WHERE status IN ('completed', 'failed', 'cancelled', 'interrupted')
              AND id NOT IN (
                  SELECT id FROM model_pull_jobs
                  WHERE status IN ('completed', 'failed', 'cancelled', 'interrupted')
                  ORDER BY
                      COALESCE(completed_at, updated_at, created_at) DESC,
                      updated_at DESC,
                      created_at DESC,
                      id DESC
                  LIMIT ?
              )
            """,
            (int(limit),),
        )
        return cursor.rowcount


def sync_runtime_models(
    connection: sqlite3.Connection | None = None,
    runtime: str = "ollama",
    runtime_models: list[dict[str, Any]] | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """
    Reconcile discovered models from an AI runtime into the models and model_installations tables.

    - Models present in runtime_models are created or updated with status 'installed'.
    - Existing installations for this runtime not in runtime_models are marked 'removed'.
    - Returns sync statistics (runtime, discovered, models_created, installations_created, installations_updated).
    """
    clean_runtime = runtime.strip().lower()
    models_list = runtime_models if runtime_models is not None else []
    created_models = 0
    created_installations = 0
    updated_installations = 0
    discovered_model_ids: set[str] = set()
    discovered_count = 0

    with _managed_connection(connection, db_path) as conn:
        for model_item in models_list:
            if not isinstance(model_item, dict):
                continue

            runtime_model_id = model_item.get("name")
            if not isinstance(runtime_model_id, str) or not runtime_model_id.strip():
                continue

            runtime_model_id = runtime_model_id.strip()
            discovered_model_ids.add(runtime_model_id)
            discovered_count += 1
            details = model_item.get("details") or {}
            if not isinstance(details, dict):
                details = {}

            model_metadata = {
                "runtime": clean_runtime,
                "digest": model_item.get("digest"),
                "size": model_item.get("size"),
                "modified_at": model_item.get("modified_at"),
                "details": details,
                "capabilities": model_item.get("capabilities", []),
            }

            existing_model = conn.execute(
                "SELECT id FROM models WHERE canonical_name = ?",
                (runtime_model_id,),
            ).fetchone()

            if existing_model is None:
                cursor = conn.execute(
                    """
                    INSERT INTO models (
                        canonical_name,
                        display_name,
                        source,
                        model_format,
                        metadata_json
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        runtime_model_id,
                        runtime_model_id,
                        clean_runtime,
                        details.get("format"),
                        json.dumps(model_metadata),
                    ),
                )
                model_id = cursor.lastrowid
                created_models += 1
            else:
                model_id = existing_model["id"]
                conn.execute(
                    """
                    UPDATE models
                    SET
                        model_format = COALESCE(model_format, ?),
                        metadata_json = ?,
                        updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    WHERE id = ?
                    """,
                    (details.get("format"), json.dumps(model_metadata), model_id),
                )

            existing_installation = conn.execute(
                """
                SELECT id
                FROM model_installations
                WHERE runtime = ? AND runtime_model_id = ?
                """,
                (clean_runtime, runtime_model_id),
            ).fetchone()

            if existing_installation is None:
                conn.execute(
                    """
                    INSERT INTO model_installations (
                        model_id,
                        runtime,
                        runtime_model_id,
                        status,
                        installed_at,
                        metadata_json
                    )
                    VALUES (?, ?, ?, 'installed',
                            strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), ?)
                    """,
                    (model_id, clean_runtime, runtime_model_id, json.dumps(model_metadata)),
                )
                created_installations += 1
            else:
                conn.execute(
                    """
                    UPDATE model_installations
                    SET
                        model_id = ?,
                        status = 'installed',
                        installed_at = COALESCE(
                            installed_at,
                            strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                        ),
                        metadata_json = ?,
                        updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    WHERE id = ?
                    """,
                    (
                        model_id,
                        json.dumps(model_metadata),
                        existing_installation["id"],
                    ),
                )
                updated_installations += 1

        existing_installations = conn.execute(
            """
            SELECT id, runtime_model_id
            FROM model_installations
            WHERE runtime = ? AND status = 'installed'
            """,
            (clean_runtime,),
        ).fetchall()

        for installation in existing_installations:
            if installation["runtime_model_id"] not in discovered_model_ids:
                conn.execute(
                    """
                    UPDATE model_installations
                    SET status = 'removed',
                        updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    WHERE id = ?
                    """,
                    (installation["id"],),
                )
                updated_installations += 1

    return {
        "runtime": clean_runtime,
        "discovered": discovered_count,
        "models_created": created_models,
        "installations_created": created_installations,
        "installations_updated": updated_installations,
    }


if __name__ == "__main__":
    initialize_registry()
    print("Registry database:", get_model_registry_db_path())
    print("Registry schema initialized successfully.")
