"""
OpenModelHub - Persistent Conversation Storage Foundation (Task 106 Phase 2A)

Provides a dedicated, transactional SQLite persistence layer for conversations,
messages, and generation operations with WAL journaling, foreign keys,
deterministic message ordering, migration management, and crash recovery.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any
import uuid
from datetime import datetime, timezone


from config import get_conversations_db_path, validate_storage_path
from services.maintenance_state import assert_no_incomplete_maintenance

# Optional explicit test override; None resolves lazily via centralized config.
DATABASE_PATH: Path | None = None
BUSY_TIMEOUT_MS = 5000
SCHEMA_VERSION = 2


# --- Custom Domain Exceptions ---

class ConversationStorageError(Exception):
    """Base exception for conversation storage failures."""


class ConversationNotFoundError(ConversationStorageError):
    """The requested conversation does not exist."""


class MessageNotFoundError(ConversationStorageError):
    """The requested message does not exist."""


class OperationNotFoundError(ConversationStorageError):
    """The requested generation operation does not exist."""


class OperationFinishedError(ConversationStorageError):
    """The operation has already concluded and cannot be modified."""


class ActiveOperationError(ConversationStorageError):
    """An active generation operation is already running for this conversation."""


class DuplicateOperationError(ConversationStorageError):
    """The operation ID has already been executed."""


class ConflictingOperationError(ConversationStorageError):
    """The operation ID exists with conflicting parameters."""


class UnsupportedSchemaVersionError(ConversationStorageError):
    """The database schema version is newer than supported by this software version."""


class MigrationError(ConversationStorageError):
    """Database schema migration failed."""


# --- Schema Definition Statements (Version 1 & Version 2) ---

SCHEMA_V1_STATEMENTS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS conversations (
        id TEXT PRIMARY KEY,
        model TEXT NOT NULL,
        title TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversations_updated_at
        ON conversations(updated_at DESC);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversations_model
        ON conversations(model);
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('user', 'assistant', 'system')),
        content TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'completed' CHECK(
            status IN ('streaming', 'completed', 'cancelled', 'error')
        ),
        sequence_number INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        FOREIGN KEY (conversation_id) REFERENCES conversations(id)
            ON DELETE CASCADE,
        UNIQUE (conversation_id, sequence_number)
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_messages_conversation_sequence
        ON messages(conversation_id, sequence_number ASC);
    """,
    """
    CREATE TABLE IF NOT EXISTS generation_operations (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        user_message_id TEXT NOT NULL,
        assistant_message_id TEXT,
        model TEXT NOT NULL,
        payload_fingerprint TEXT NOT NULL,
        status TEXT NOT NULL CHECK(
            status IN ('pending', 'streaming', 'completed', 'cancelled', 'failed', 'interrupted')
        ),
        error_message TEXT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        FOREIGN KEY (conversation_id) REFERENCES conversations(id)
            ON DELETE CASCADE,
        FOREIGN KEY (user_message_id) REFERENCES messages(id)
            ON DELETE CASCADE,
        FOREIGN KEY (assistant_message_id) REFERENCES messages(id)
            ON DELETE SET NULL
    );
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_single_active_operation
        ON generation_operations(conversation_id)
        WHERE status IN ('pending', 'streaming');
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_operations_conversation
        ON generation_operations(conversation_id, status);
    """,
]

SCHEMA_V2_STATEMENTS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS conversations (
        id TEXT PRIMARY KEY,
        model TEXT NOT NULL,
        title TEXT NOT NULL,
        title_source TEXT NOT NULL DEFAULT 'default' CHECK(
            title_source IN ('default', 'auto', 'manual')
        ),
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversations_updated_at
        ON conversations(updated_at DESC);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversations_model
        ON conversations(model);
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('user', 'assistant', 'system')),
        content TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'completed' CHECK(
            status IN ('streaming', 'completed', 'cancelled', 'error')
        ),
        sequence_number INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        FOREIGN KEY (conversation_id) REFERENCES conversations(id)
            ON DELETE CASCADE,
        UNIQUE (conversation_id, sequence_number)
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_messages_conversation_sequence
        ON messages(conversation_id, sequence_number ASC);
    """,
    """
    CREATE TABLE IF NOT EXISTS generation_operations (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        user_message_id TEXT NOT NULL,
        assistant_message_id TEXT,
        model TEXT NOT NULL,
        payload_fingerprint TEXT NOT NULL,
        status TEXT NOT NULL CHECK(
            status IN ('pending', 'streaming', 'completed', 'cancelled', 'failed', 'interrupted')
        ),
        error_message TEXT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        FOREIGN KEY (conversation_id) REFERENCES conversations(id)
            ON DELETE CASCADE,
        FOREIGN KEY (user_message_id) REFERENCES messages(id)
            ON DELETE CASCADE,
        FOREIGN KEY (assistant_message_id) REFERENCES messages(id)
            ON DELETE SET NULL
    );
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_single_active_operation
        ON generation_operations(conversation_id)
        WHERE status IN ('pending', 'streaming');
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_operations_conversation
        ON generation_operations(conversation_id, status);
    """,
]

MIGRATION_V1_TO_V2_STATEMENTS: list[str] = [
    """
    ALTER TABLE conversations
        ADD COLUMN title_source TEXT NOT NULL DEFAULT 'default'
        CHECK(title_source IN ('default', 'auto', 'manual'));
    """,
    """
    UPDATE conversations
    SET title_source = 'manual'
    WHERE title != 'New Chat'
       OR EXISTS (
           SELECT 1 FROM messages WHERE messages.conversation_id = conversations.id
       );
    """,
]


# --- Connection and Migration Management ---

def _resolve_db_path(db_path: Path | str | None = None) -> Path:
    """Resolve and validate conversations database path before filesystem access."""
    if db_path is not None:
        return validate_storage_path(db_path, allow_memory=True)
    if DATABASE_PATH is not None:
        return validate_storage_path(DATABASE_PATH, allow_memory=True)
    return get_conversations_db_path()


def get_connection(db_path: Path | str | None = None) -> sqlite3.Connection:
    """
    Open an isolated SQLite connection with WAL mode and foreign key enforcement.

    Applies isolation and link checks before opening or creating any file.
    Uses autocommit mode (isolation_level=None) so transactions are managed
    explicitly with BEGIN IMMEDIATE, COMMIT, and ROLLBACK without implicit commits.
    """
    target_path = _resolve_db_path(db_path)
    if str(target_path) != ":memory:":
        assert_no_incomplete_maintenance(target_path.parent)
        target_path.parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(
        str(target_path),
        timeout=BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return connection


def run_migrations(
    connection: sqlite3.Connection,
    custom_statements: list[str] | None = None,
) -> int:
    """
    Atomically apply versioned schema migrations using PRAGMA user_version.

    If any statement fails, the transaction is rolled back and PRAGMA user_version
    is preserved at its prior value.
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

    # Enable WAL journal mode outside explicit transaction
    connection.execute("PRAGMA journal_mode = WAL")

    connection.execute("BEGIN IMMEDIATE")
    try:
        if custom_statements is not None:
            for statement in custom_statements:
                connection.execute(statement)
        else:
            if current_version == 0:
                for statement in SCHEMA_V2_STATEMENTS:
                    connection.execute(statement)
            elif current_version == 1:
                for statement in MIGRATION_V1_TO_V2_STATEMENTS:
                    connection.execute(statement)

        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        connection.execute("COMMIT")
        return SCHEMA_VERSION
    except Exception as exc:
        connection.execute("ROLLBACK")
        raise MigrationError(f"Migration failed: {exc}") from exc


def initialize_database(db_path: Path | str | None = None) -> None:
    """Initialize the conversations database and run all pending migrations."""
    connection = get_connection(db_path)
    try:
        run_migrations(connection)
    finally:
        connection.close()


def compute_payload_fingerprint(payload: dict[str, Any] | str) -> str:
    """Compute a deterministic SHA256 fingerprint of request parameters."""
    if isinstance(payload, str):
        raw = payload.encode("utf-8")
    else:
        raw = json.dumps(payload, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# --- Conversation Operations ---

def create_conversation(
    connection: sqlite3.Connection,
    model: str,
    title: str = "New Chat",
    conversation_id: str | None = None,
    title_source: str = "default",
) -> dict[str, Any]:
    """Create a new conversation session."""
    conv_id = conversation_id or str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    clean_title = title.strip() or "New Chat"
    if title_source not in ("default", "auto", "manual"):
        raise ValueError(f"Invalid title_source: {title_source}")

    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.execute(
            """
            INSERT INTO conversations (id, model, title, title_source, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (conv_id, model, clean_title, title_source, now, now),
        )
        connection.execute("COMMIT")
        return {
            "id": conv_id,
            "model": model,
            "title": clean_title,
            "title_source": title_source,
            "created_at": now,
            "updated_at": now,
        }
    except Exception:
        connection.execute("ROLLBACK")
        raise


def get_conversation(
    connection: sqlite3.Connection,
    conversation_id: str,
) -> dict[str, Any] | None:
    """Fetch conversation metadata by ID."""
    cur = connection.execute(
        "SELECT id, model, title, title_source, created_at, updated_at FROM conversations WHERE id = ?",
        (conversation_id,),
    )
    row = cur.fetchone()
    if not row:
        return None
    return dict(row)


def list_conversations(
    connection: sqlite3.Connection,
    model: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List conversations ordered by updated_at descending, optionally filtered by model."""
    if model:
        cur = connection.execute(
            """
            SELECT id, model, title, title_source, created_at, updated_at
            FROM conversations
            WHERE model = ?
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (model, limit),
        )
    else:
        cur = connection.execute(
            """
            SELECT id, model, title, title_source, created_at, updated_at
            FROM conversations
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (limit,),
        )
    return [dict(row) for row in cur.fetchall()]


def update_conversation_title(
    connection: sqlite3.Connection,
    conversation_id: str,
    new_title: str,
) -> dict[str, Any]:
    """Rename a conversation title."""
    clean_title = new_title.strip()
    if not clean_title:
        raise ValueError("Conversation title cannot be empty or whitespace-only.")

    now = datetime.now(timezone.utc).isoformat()
    connection.execute("BEGIN IMMEDIATE")
    try:
        cur = connection.execute(
            "SELECT id FROM conversations WHERE id = ?",
            (conversation_id,),
        )
        if not cur.fetchone():
            raise ConversationNotFoundError(f"Conversation {conversation_id} not found.")

        connection.execute(
            "UPDATE conversations SET title = ?, title_source = 'manual', updated_at = ? WHERE id = ?",
            (clean_title, now, conversation_id),
        )
        connection.execute("COMMIT")
        return {
            "id": conversation_id,
            "title": clean_title,
            "title_source": "manual",
            "updated_at": now,
        }
    except Exception:
        connection.execute("ROLLBACK")
        raise


def delete_conversation(
    connection: sqlite3.Connection,
    conversation_id: str,
    force: bool = False,
) -> bool:
    """
    Cascade-delete a conversation and its messages/operations.

    Rejects deletion if a generation operation is currently active ('pending' or 'streaming')
    unless force=True is explicitly passed.
    """
    connection.execute("BEGIN IMMEDIATE")
    try:
        cur = connection.execute(
            "SELECT id FROM conversations WHERE id = ?",
            (conversation_id,),
        )
        if not cur.fetchone():
            connection.execute("ROLLBACK")
            return False

        # Guard against deleting during active generation
        cur_active = connection.execute(
            "SELECT id FROM generation_operations WHERE conversation_id = ? AND status IN ('pending', 'streaming')",
            (conversation_id,),
        )
        active = cur_active.fetchone()
        if active and not force:
            raise ActiveOperationError(
                f"Cannot delete conversation {conversation_id}: generation operation {active['id']} is currently active."
            )

        connection.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
        connection.execute("COMMIT")
        return True
    except Exception:
        connection.execute("ROLLBACK")
        raise


# --- Message Operations ---

def append_message(
    connection: sqlite3.Connection,
    conversation_id: str,
    role: str,
    content: str,
    status: str = "completed",
    message_id: str | None = None,
) -> dict[str, Any]:
    """
    Append an ordered message to a conversation.

    Allocates sequence_number atomically inside a BEGIN IMMEDIATE transaction
    ensuring monotonic ordering without race conditions.
    """
    if role not in ("user", "assistant", "system"):
        raise ValueError(f"Invalid message role: {role}")
    if status not in ("streaming", "completed", "cancelled", "error"):
        raise ValueError(f"Invalid message status: {status}")

    msg_id = message_id or str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()

    connection.execute("BEGIN IMMEDIATE")
    try:
        cur = connection.execute(
            "SELECT id FROM conversations WHERE id = ?",
            (conversation_id,),
        )
        if not cur.fetchone():
            raise ConversationNotFoundError(f"Conversation {conversation_id} not found.")

        # Allocate sequence number
        cur_seq = connection.execute(
            "SELECT COALESCE(MAX(sequence_number), 0) + 1 FROM messages WHERE conversation_id = ?",
            (conversation_id,),
        )
        seq = cur_seq.fetchone()[0]

        connection.execute(
            """
            INSERT INTO messages (id, conversation_id, role, content, status, sequence_number, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (msg_id, conversation_id, role, content, status, seq, now, now),
        )

        connection.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?",
            (now, conversation_id),
        )

        connection.execute("COMMIT")
        return {
            "id": msg_id,
            "conversation_id": conversation_id,
            "role": role,
            "content": content,
            "status": status,
            "sequence_number": seq,
            "created_at": now,
            "updated_at": now,
        }
    except Exception:
        connection.execute("ROLLBACK")
        raise


def get_conversation_messages(
    connection: sqlite3.Connection,
    conversation_id: str,
) -> list[dict[str, Any]]:
    """Retrieve all messages for a conversation in strict sequence_number ascending order."""
    cur = connection.execute(
        """
        SELECT id, conversation_id, role, content, status, sequence_number, created_at, updated_at
        FROM messages
        WHERE conversation_id = ?
        ORDER BY sequence_number ASC
        """,
        (conversation_id,),
    )
    return [dict(row) for row in cur.fetchall()]


# --- Generation Operations Lifecycle ---

def start_generation_operation(
    connection: sqlite3.Connection,
    operation_id: str,
    conversation_id: str,
    model: str,
    user_prompt: str | None = None,
    user_message_id: str | None = None,
    payload_fingerprint: str = "",
) -> dict[str, Any]:
    """
    Initialize a generation operation with idempotency and single active generation checks.

    If user_prompt is supplied, inserts the user message into messages table.
    If user_message_id is supplied (e.g. on retry), reuses the existing user message without duplicating it.
    """
    now = datetime.now(timezone.utc).isoformat()
    connection.execute("BEGIN IMMEDIATE")
    try:
        # 1. Check conversation exists
        cur = connection.execute(
            "SELECT id, model, title, title_source FROM conversations WHERE id = ?",
            (conversation_id,),
        )
        conv_row = cur.fetchone()
        if not conv_row:
            raise ConversationNotFoundError(f"Conversation {conversation_id} not found.")

        # 2. Check for duplicate/conflicting operation_id
        cur_op = connection.execute(
            "SELECT id, conversation_id, model, user_message_id, payload_fingerprint, status FROM generation_operations WHERE id = ?",
            (operation_id,),
        )
        existing = cur_op.fetchone()
        if existing:
            target_user_id = user_message_id or (existing["user_message_id"])
            if (
                existing["conversation_id"] != conversation_id
                or existing["model"] != model
                or existing["payload_fingerprint"] != payload_fingerprint
                or existing["user_message_id"] != target_user_id
            ):
                raise ConflictingOperationError(
                    f"Operation {operation_id} already exists with conflicting parameters."
                )
            if existing["status"] in ("pending", "streaming"):
                raise ActiveOperationError(f"Operation {operation_id} is already active.")
            raise DuplicateOperationError(
                f"Operation {operation_id} has already concluded with status '{existing['status']}'."
            )

        # 3. Check single active generation for this conversation
        cur_active = connection.execute(
            "SELECT id FROM generation_operations WHERE conversation_id = ? AND status IN ('pending', 'streaming')",
            (conversation_id,),
        )
        active = cur_active.fetchone()
        if active:
            raise ActiveOperationError(
                f"Conversation {conversation_id} already has an active generation ({active['id']})."
            )

        # 4. Resolve or create user message
        target_user_msg_id = user_message_id
        if not target_user_msg_id:
            if not user_prompt or not user_prompt.strip():
                raise ValueError("Either user_prompt or an existing user_message_id must be provided.")

            # Allocate sequence number for user message
            cur_seq = connection.execute(
                "SELECT COALESCE(MAX(sequence_number), 0) + 1 FROM messages WHERE conversation_id = ?",
                (conversation_id,),
            )
            user_seq = cur_seq.fetchone()[0]
            target_user_msg_id = str(uuid.uuid4())

            connection.execute(
                """
                INSERT INTO messages (id, conversation_id, role, content, status, sequence_number, created_at, updated_at)
                VALUES (?, ?, 'user', ?, 'completed', ?, ?, ?)
                """,
                (target_user_msg_id, conversation_id, user_prompt.strip(), user_seq, now, now),
            )

            # Auto-title on first user turn if title provenance is 'default'
            if user_seq == 1 and conv_row["title_source"] == "default":
                first_line = user_prompt.strip().split("\n")[0].strip()
                auto_title = first_line[:60].strip() or "New Chat"
                connection.execute(
                    "UPDATE conversations SET title = ?, title_source = 'auto', updated_at = ? WHERE id = ?",
                    (auto_title, now, conversation_id),
                )
        else:
            # Verify existing user message exists in this conversation and has role 'user'
            cur_msg = connection.execute(
                "SELECT id, role, conversation_id FROM messages WHERE id = ?",
                (target_user_msg_id,),
            )
            msg_row = cur_msg.fetchone()
            if not msg_row:
                raise MessageNotFoundError(
                    f"User message {target_user_msg_id} not found."
                )
            if msg_row["conversation_id"] != conversation_id:
                raise MessageNotFoundError(
                    f"User message {target_user_msg_id} does not belong to conversation {conversation_id}."
                )
            if msg_row["role"] != "user":
                raise ValueError(
                    f"Generation operations can only reference user messages (got role '{msg_row['role']}')."
                )

        # 5. Insert generation operation in 'pending' state
        connection.execute(
            """
            INSERT INTO generation_operations (
                id, conversation_id, user_message_id, assistant_message_id,
                model, payload_fingerprint, status, created_at, updated_at
            )
            VALUES (?, ?, ?, NULL, ?, ?, 'pending', ?, ?)
            """,
            (
                operation_id,
                conversation_id,
                target_user_msg_id,
                model,
                payload_fingerprint,
                now,
                now,
            ),
        )

        connection.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?",
            (now, conversation_id),
        )

        connection.execute("COMMIT")
        return {
            "operation_id": operation_id,
            "conversation_id": conversation_id,
            "user_message_id": target_user_msg_id,
            "status": "pending",
            "created_at": now,
        }
    except Exception:
        connection.execute("ROLLBACK")
        raise


def transition_operation_to_streaming(
    connection: sqlite3.Connection,
    operation_id: str,
    initial_content: str = "",
) -> dict[str, Any]:
    """
    Transition operation to 'streaming' and create assistant placeholder message.
    """
    now = datetime.now(timezone.utc).isoformat()
    connection.execute("BEGIN IMMEDIATE")
    try:
        cur = connection.execute(
            "SELECT id, conversation_id, assistant_message_id, status FROM generation_operations WHERE id = ?",
            (operation_id,),
        )
        op = cur.fetchone()
        if not op:
            raise OperationNotFoundError(f"Operation {operation_id} not found.")

        if op["status"] in ("completed", "cancelled", "failed", "interrupted"):
            raise OperationFinishedError(
                f"Operation {operation_id} is already finalized with status '{op['status']}'."
            )
        if op["status"] in ("completed", "cancelled", "failed", "interrupted"):
            raise OperationFinishedError(
                f"Operation {operation_id} is already finalized with status '{op['status']}'."
            )
        if op["status"] != "pending":
            raise ActiveOperationError(f"Operation {operation_id} is already streaming.")

        conv_id = op["conversation_id"]

        # Allocate sequence number for assistant message
        cur_seq = connection.execute(
            "SELECT COALESCE(MAX(sequence_number), 0) + 1 FROM messages WHERE conversation_id = ?",
            (conv_id,),
        )
        asst_seq = cur_seq.fetchone()[0]
        asst_msg_id = str(uuid.uuid4())

        connection.execute(
            """
            INSERT INTO messages (id, conversation_id, role, content, status, sequence_number, created_at, updated_at)
            VALUES (?, ?, 'assistant', ?, 'streaming', ?, ?, ?)
            """,
            (asst_msg_id, conv_id, initial_content, asst_seq, now, now),
        )

        connection.execute(
            """
            UPDATE generation_operations
            SET assistant_message_id = ?, status = 'streaming', updated_at = ?
            WHERE id = ?
            """,
            (asst_msg_id, now, operation_id),
        )

        connection.execute("COMMIT")
        return {
            "operation_id": operation_id,
            "assistant_message_id": asst_msg_id,
            "sequence_number": asst_seq,
            "status": "streaming",
            "updated_at": now,
        }
    except Exception:
        connection.execute("ROLLBACK")
        raise


def finalize_generation_operation(
    connection: sqlite3.Connection,
    operation_id: str,
    assistant_content: str,
    status: str = "completed",
    error_message: str | None = None,
) -> dict[str, Any]:
    """
    Atomically finalize assistant message content, operation status, and conversation timestamps.
    """
    if status not in ("completed", "cancelled", "failed", "interrupted"):
        raise ValueError(f"Invalid finalization status: {status}")

    now = datetime.now(timezone.utc).isoformat()
    connection.execute("BEGIN IMMEDIATE")
    try:
        cur = connection.execute(
            "SELECT id, conversation_id, assistant_message_id, status FROM generation_operations WHERE id = ?",
            (operation_id,),
        )
        op = cur.fetchone()
        if not op:
            raise OperationNotFoundError(f"Operation {operation_id} not found.")

        if op["status"] in ("completed", "cancelled", "failed", "interrupted"):
            raise OperationFinishedError(
                f"Operation {operation_id} is already finalized with status '{op['status']}'."
            )

        conv_id = op["conversation_id"]
        asst_msg_id = op["assistant_message_id"]

        # If an assistant message exists, update it
        if asst_msg_id:
            # Map operation status to message status
            msg_status = "completed" if status == "completed" else ("cancelled" if status == "cancelled" else "error")
            connection.execute(
                """
                UPDATE messages
                SET content = ?, status = ?, updated_at = ?
                WHERE id = ?
                """,
                (assistant_content, msg_status, now, asst_msg_id),
            )
        elif assistant_content.strip():
            # If no assistant placeholder was created but content exists, allocate sequence & insert
            cur_seq = connection.execute(
                "SELECT COALESCE(MAX(sequence_number), 0) + 1 FROM messages WHERE conversation_id = ?",
                (conv_id,),
            )
            asst_seq = cur_seq.fetchone()[0]
            asst_msg_id = str(uuid.uuid4())
            msg_status = "completed" if status == "completed" else ("cancelled" if status == "cancelled" else "error")

            connection.execute(
                """
                INSERT INTO messages (id, conversation_id, role, content, status, sequence_number, created_at, updated_at)
                VALUES (?, ?, 'assistant', ?, ?, ?, ?, ?)
                """,
                (asst_msg_id, conv_id, assistant_content, msg_status, asst_seq, now, now),
            )

        connection.execute(
            """
            UPDATE generation_operations
            SET assistant_message_id = ?, status = ?, error_message = ?, updated_at = ?
            WHERE id = ?
            """,
            (asst_msg_id, status, error_message, now, operation_id),
        )

        connection.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?",
            (now, conv_id),
        )

        connection.execute("COMMIT")
        return {
            "operation_id": operation_id,
            "conversation_id": conv_id,
            "assistant_message_id": asst_msg_id,
            "status": status,
            "content": assistant_content,
            "updated_at": now,
        }
    except Exception:
        connection.execute("ROLLBACK")
        raise


def cancel_generation_operation(
    connection: sqlite3.Connection,
    operation_id: str,
    accumulated_content: str = "",
) -> dict[str, Any]:
    """Cancel an active generation operation and persist partial text."""
    return finalize_generation_operation(
        connection,
        operation_id=operation_id,
        assistant_content=accumulated_content,
        status="cancelled",
    )


def recover_interrupted_operations(connection: sqlite3.Connection) -> int:
    """
    Recover from unexpected backend process termination upon startup.

    Assumes a single active backend process for OpenModelHub (Task 106).
    Any operations left in 'pending' or 'streaming' states were abruptly interrupted
    by process termination and are transitioned to 'interrupted'. Associated streaming
    assistant messages are finalized to 'error'.
    """
    now = datetime.now(timezone.utc).isoformat()
    connection.execute("BEGIN IMMEDIATE")
    try:
        cur = connection.execute(
            "SELECT id FROM generation_operations WHERE status IN ('pending', 'streaming')"
        )
        active_ops = cur.fetchall()
        count = len(active_ops)

        if count > 0:
            connection.execute(
                """
                UPDATE generation_operations
                SET status = 'interrupted', error_message = 'Backend process terminated unexpectedly.', updated_at = ?
                WHERE status IN ('pending', 'streaming')
                """,
                (now,),
            )

            connection.execute(
                """
                UPDATE messages
                SET status = 'error', updated_at = ?
                WHERE status = 'streaming'
                """,
                (now,),
            )

        connection.execute("COMMIT")
        return count
    except Exception:
        connection.execute("ROLLBACK")
        raise


def get_generation_operation(
    connection: sqlite3.Connection,
    operation_id: str,
) -> dict[str, Any] | None:
    """Fetch generation operation by ID."""
    cur = connection.execute(
        """
        SELECT id, conversation_id, user_message_id, assistant_message_id,
               model, payload_fingerprint, status, error_message, created_at, updated_at
        FROM generation_operations
        WHERE id = ?
        """,
        (operation_id,),
    )
    row = cur.fetchone()
    if not row:
        return None
    return dict(row)


def get_active_operation(
    connection: sqlite3.Connection,
    conversation_id: str,
) -> dict[str, Any] | None:
    """Fetch currently active generation operation ('pending' or 'streaming') for conversation."""
    cur = connection.execute(
        """
        SELECT id, conversation_id, user_message_id, assistant_message_id,
               model, payload_fingerprint, status, error_message, created_at, updated_at
        FROM generation_operations
        WHERE conversation_id = ? AND status IN ('pending', 'streaming')
        """,
        (conversation_id,),
    )
    row = cur.fetchone()
    if not row:
        return None
    return dict(row)
