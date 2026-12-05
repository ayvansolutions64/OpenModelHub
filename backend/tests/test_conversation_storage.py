"""
Automated Unit Tests for Conversation Storage Foundation (Task 106 Phase 2A)

Tests database initialization, schema versioning, migration rollback, concurrent sequence
allocation, single active generation enforcement, retry mechanics, atomic finalization,
cancellation, crash recovery, and cascade deletion using isolated temporary databases.
"""

from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from isolation_bootstrap import bootstrap_isolated_test_env

bootstrap_isolated_test_env()

import conversation_storage as storage


class ConversationStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_conversations.db"
        self.connection = storage.get_connection(self.db_path)
        storage.run_migrations(self.connection)

    def tearDown(self):
        try:
            self.connection.close()
        finally:
            self.temp_dir.cleanup()

    # 1. Database initialization
    def test_database_initialization(self):
        tables = [
            row["name"]
            for row in self.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
        self.assertIn("conversations", tables)
        self.assertIn("messages", tables)
        self.assertIn("generation_operations", tables)

        cols = [
            row["name"]
            for row in self.connection.execute("PRAGMA table_info(conversations)").fetchall()
        ]
        self.assertIn("title_source", cols)

    # 2. Schema versioning
    def test_schema_versioning(self):
        cur = self.connection.execute("PRAGMA user_version")
        version = cur.fetchone()[0]
        self.assertEqual(version, 2)

    # 2b. v1 to v2 migration title provenance backfill
    def test_v1_to_v2_migration_provenance_backfill(self):
        temp_dir_v1 = tempfile.TemporaryDirectory()
        try:
            db_path_v1 = Path(temp_dir_v1.name) / "v1_conversations.db"
            conn_v1 = storage.get_connection(db_path_v1)
            try:
                # 1. Setup v1 database with diverse historical conversations
                conn_v1.execute("BEGIN IMMEDIATE")
                for statement in storage.SCHEMA_V1_STATEMENTS:
                    conn_v1.execute(statement)
                conn_v1.execute("PRAGMA user_version = 1")

                # Case 1: Empty "New Chat" conversation (no messages)
                conn_v1.execute(
                    "INSERT INTO conversations (id, model, title, created_at, updated_at) "
                    "VALUES ('c_empty_new_chat', 'llama3:latest', 'New Chat', '2026-01-01', '2026-01-01')"
                )

                # Case 2: Non-default titled conversation (no messages)
                conn_v1.execute(
                    "INSERT INTO conversations (id, model, title, created_at, updated_at) "
                    "VALUES ('c_legacy_named', 'llama3:latest', 'Legacy Title Without Msgs', '2026-01-01', '2026-01-01')"
                )

                # Case 3: "New Chat" conversation with existing messages
                conn_v1.execute(
                    "INSERT INTO conversations (id, model, title, created_at, updated_at) "
                    "VALUES ('c_new_chat_with_msgs', 'llama3:latest', 'New Chat', '2026-01-01', '2026-01-01')"
                )
                conn_v1.execute(
                    "INSERT INTO messages (id, conversation_id, role, content, status, sequence_number, created_at, updated_at) "
                    "VALUES ('m1', 'c_new_chat_with_msgs', 'user', 'Existing message', 'completed', 1, '2026-01-01', '2026-01-01')"
                )

                # Case 4: Non-default titled conversation with existing messages
                conn_v1.execute(
                    "INSERT INTO conversations (id, model, title, created_at, updated_at) "
                    "VALUES ('c_named_with_msgs', 'llama3:latest', 'Historical Research', '2026-01-01', '2026-01-01')"
                )
                conn_v1.execute(
                    "INSERT INTO messages (id, conversation_id, role, content, status, sequence_number, created_at, updated_at) "
                    "VALUES ('m2', 'c_named_with_msgs', 'user', 'Prompt 1', 'completed', 1, '2026-01-01', '2026-01-01')"
                )
                conn_v1.execute(
                    "INSERT INTO messages (id, conversation_id, role, content, status, sequence_number, created_at, updated_at) "
                    "VALUES ('m3', 'c_named_with_msgs', 'assistant', 'Response 1', 'completed', 2, '2026-01-01', '2026-01-01')"
                )

                conn_v1.execute("COMMIT")

                # Verify version is 1 before migration
                cur = conn_v1.execute("PRAGMA user_version")
                self.assertEqual(cur.fetchone()[0], 1)

                # Run migrations
                migrated_version = storage.run_migrations(conn_v1)
                self.assertEqual(migrated_version, 2)

                cur = conn_v1.execute("PRAGMA user_version")
                self.assertEqual(cur.fetchone()[0], 2)

                # 1. v1 empty "New Chat" migrates to title_source='default'
                row1 = conn_v1.execute(
                    "SELECT title, title_source FROM conversations WHERE id = 'c_empty_new_chat'"
                ).fetchone()
                self.assertEqual(row1["title"], "New Chat")
                self.assertEqual(row1["title_source"], "default")

                # 2. v1 non-default titled conversation migrates to 'manual'
                row2 = conn_v1.execute(
                    "SELECT title, title_source FROM conversations WHERE id = 'c_legacy_named'"
                ).fetchone()
                self.assertEqual(row2["title"], "Legacy Title Without Msgs")
                self.assertEqual(row2["title_source"], "manual")

                # 3. v1 "New Chat" with existing messages migrates to 'manual'
                row3 = conn_v1.execute(
                    "SELECT title, title_source FROM conversations WHERE id = 'c_new_chat_with_msgs'"
                ).fetchone()
                self.assertEqual(row3["title"], "New Chat")
                self.assertEqual(row3["title_source"], "manual")

                # 4. Historical title remains unchanged after migration
                row4 = conn_v1.execute(
                    "SELECT title, title_source FROM conversations WHERE id = 'c_named_with_msgs'"
                ).fetchone()
                self.assertEqual(row4["title"], "Historical Research")
                self.assertEqual(row4["title_source"], "manual")
            finally:
                conn_v1.close()
        finally:
            temp_dir_v1.cleanup()

    # 2c. Migrated historical conversations are not automatically retitled on subsequent generation
    def test_migrated_conversation_not_automatically_retitled_on_generation(self):
        temp_dir_v1 = tempfile.TemporaryDirectory()
        try:
            db_path_v1 = Path(temp_dir_v1.name) / "v1_retitled.db"
            conn_v1 = storage.get_connection(db_path_v1)
            try:
                # Setup v1 conversations
                conn_v1.execute("BEGIN IMMEDIATE")
                for statement in storage.SCHEMA_V1_STATEMENTS:
                    conn_v1.execute(statement)
                conn_v1.execute("PRAGMA user_version = 1")
                conn_v1.execute(
                    "INSERT INTO conversations (id, model, title, created_at, updated_at) "
                    "VALUES ('c_legacy', 'llama3:latest', 'Original Preserved Title', '2026-01-01', '2026-01-01')"
                )
                conn_v1.execute(
                    "INSERT INTO conversations (id, model, title, created_at, updated_at) "
                    "VALUES ('c_new_chat_has_msg', 'llama3:latest', 'New Chat', '2026-01-01', '2026-01-01')"
                )
                conn_v1.execute(
                    "INSERT INTO messages (id, conversation_id, role, content, status, sequence_number, created_at, updated_at) "
                    "VALUES ('m1', 'c_new_chat_has_msg', 'user', 'Prior prompt', 'completed', 1, '2026-01-01', '2026-01-01')"
                )
                conn_v1.execute("COMMIT")

                # Migrate to v2
                storage.run_migrations(conn_v1)

                # Subsequent generation on c_legacy (title_source='manual') must NOT retitle
                storage.start_generation_operation(
                    conn_v1,
                    operation_id="op_migrated_1",
                    conversation_id="c_legacy",
                    model="llama3:latest",
                    user_prompt="Brand new prompt submitted to legacy conversation",
                )
                conv_legacy = storage.get_conversation(conn_v1, "c_legacy")
                self.assertEqual(conv_legacy["title"], "Original Preserved Title")
                self.assertEqual(conv_legacy["title_source"], "manual")

                # Subsequent generation on c_new_chat_has_msg (migrated to manual) must NOT retitle
                storage.start_generation_operation(
                    conn_v1,
                    operation_id="op_migrated_2",
                    conversation_id="c_new_chat_has_msg",
                    model="llama3:latest",
                    user_prompt="Second prompt to historical New Chat",
                )
                conv_new_chat = storage.get_conversation(conn_v1, "c_new_chat_has_msg")
                self.assertEqual(conv_new_chat["title"], "New Chat")
                self.assertEqual(conv_new_chat["title_source"], "manual")
            finally:
                conn_v1.close()
        finally:
            temp_dir_v1.cleanup()

    # 2d. v1 to v2 migration atomic rollback on injected failure
    def test_v1_to_v2_migration_atomic_rollback_on_injected_failure(self):
        temp_dir_fail = tempfile.TemporaryDirectory()
        try:
            db_path_fail = Path(temp_dir_fail.name) / "fail_v1_v2.db"
            conn = storage.get_connection(db_path_fail)
            try:
                # Setup v1 database
                conn.execute("BEGIN IMMEDIATE")
                for statement in storage.SCHEMA_V1_STATEMENTS:
                    conn.execute(statement)
                conn.execute("PRAGMA user_version = 1")
                conn.execute(
                    "INSERT INTO conversations (id, model, title, created_at, updated_at) "
                    "VALUES ('c1', 'llama3:latest', 'Existing Chat', '2026-01-01', '2026-01-01')"
                )
                conn.execute("COMMIT")

                # Inject failure in custom migration statements
                failing_statements = [
                    "ALTER TABLE conversations ADD COLUMN title_source TEXT NOT NULL DEFAULT 'default';",
                    "THIS IS AN INVALID SQL SYNTAX INTENDED TO TRIGGER MIGRATION FAILURE;",
                ]

                with self.assertRaises(storage.MigrationError):
                    storage.run_migrations(conn, custom_statements=failing_statements)

                # user_version must remain 1
                cur = conn.execute("PRAGMA user_version")
                self.assertEqual(cur.fetchone()[0], 1)

                # title_source column must be rolled back (does not exist)
                cols = [
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(conversations)").fetchall()
                ]
                self.assertNotIn("title_source", cols)

                # Existing record preserved
                row = conn.execute("SELECT id, title FROM conversations WHERE id = 'c1'").fetchone()
                self.assertEqual(row["title"], "Existing Chat")
            finally:
                conn.close()
        finally:
            temp_dir_fail.cleanup()

    # 2e. Fresh v2 initialization
    def test_fresh_v2_initialization(self):
        temp_dir_fresh = tempfile.TemporaryDirectory()
        try:
            db_path_fresh = Path(temp_dir_fresh.name) / "fresh_v2.db"
            conn_fresh = storage.get_connection(db_path_fresh)
            try:
                version = storage.run_migrations(conn_fresh)
                self.assertEqual(version, 2)

                cols = [
                    row["name"]
                    for row in conn_fresh.execute("PRAGMA table_info(conversations)").fetchall()
                ]
                self.assertIn("title_source", cols)

                conv = storage.create_conversation(conn_fresh, model="llama3:latest")
                self.assertEqual(conv["title"], "New Chat")
                self.assertEqual(conv["title_source"], "default")
            finally:
                conn_fresh.close()
        finally:
            temp_dir_fresh.cleanup()

    # 3. Migration rollback after injected failure
    def test_migration_rollback_after_injected_failure(self):
        temp_dir2 = tempfile.TemporaryDirectory()
        try:
            db_path2 = Path(temp_dir2.name) / "fail_migrations.db"
            conn2 = storage.get_connection(db_path2)
            try:
                invalid_statements = [
                    "CREATE TABLE valid_table (id INT);",
                    "THIS IS AN INTENTIONAL SQL SYNTAX ERROR;",
                ]
                with self.assertRaises(storage.MigrationError):
                    storage.run_migrations(conn2, custom_statements=invalid_statements)

                # Check version is still 0 and valid_table was rolled back
                cur = conn2.execute("PRAGMA user_version")
                self.assertEqual(cur.fetchone()[0], 0)
                tables = [
                    row[0]
                    for row in conn2.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                ]
                self.assertNotIn("valid_table", tables)
            finally:
                conn2.close()
        finally:
            temp_dir2.cleanup()

    # 4. Unsupported future schema rejection
    def test_unsupported_future_schema_rejection(self):
        temp_dir2 = tempfile.TemporaryDirectory()
        try:
            db_path2 = Path(temp_dir2.name) / "future_schema.db"
            conn2 = storage.get_connection(db_path2)
            try:
                conn2.execute("PRAGMA user_version = 99")
                with self.assertRaises(storage.UnsupportedSchemaVersionError):
                    storage.run_migrations(conn2)
                # Verify user_version was not modified
                cur = conn2.execute("PRAGMA user_version")
                self.assertEqual(cur.fetchone()[0], 99)
            finally:
                conn2.close()
        finally:
            temp_dir2.cleanup()

    # 5. Conversation creation
    def test_conversation_creation(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest", title="Project Discussion")
        self.assertTrue(conv["id"])
        self.assertEqual(conv["model"], "llama3:latest")
        self.assertEqual(conv["title"], "Project Discussion")
        self.assertEqual(conv["title_source"], "default")
        self.assertTrue(conv["created_at"])
        self.assertEqual(conv["created_at"], conv["updated_at"])

    # 5b. First prompt auto-titles default conversation
    def test_first_prompt_auto_titles_default_conversation(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest")
        self.assertEqual(conv["title"], "New Chat")
        self.assertEqual(conv["title_source"], "default")

        op = storage.start_generation_operation(
            self.connection,
            operation_id="op_auto_title",
            conversation_id=conv["id"],
            model="llama3:latest",
            user_prompt="Write a Python script to calculate Fibonacci\nSecond line explaining details",
        )
        self.assertEqual(op["status"], "pending")

        updated_conv = storage.get_conversation(self.connection, conv["id"])
        self.assertEqual(updated_conv["title"], "Write a Python script to calculate Fibonacci")
        self.assertEqual(updated_conv["title_source"], "auto")

    # 5c. Later prompts do not retitle
    def test_later_prompts_do_not_retitle(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest")
        storage.start_generation_operation(
            self.connection,
            operation_id="op_first_prompt",
            conversation_id=conv["id"],
            model="llama3:latest",
            user_prompt="First topic of conversation",
        )
        storage.finalize_generation_operation(self.connection, "op_first_prompt", "Response 1")

        conv_after_1 = storage.get_conversation(self.connection, conv["id"])
        self.assertEqual(conv_after_1["title"], "First topic of conversation")
        self.assertEqual(conv_after_1["title_source"], "auto")

        # Second prompt must not change title
        storage.start_generation_operation(
            self.connection,
            operation_id="op_second_prompt",
            conversation_id=conv["id"],
            model="llama3:latest",
            user_prompt="Completely different second topic",
        )
        conv_after_2 = storage.get_conversation(self.connection, conv["id"])
        self.assertEqual(conv_after_2["title"], "First topic of conversation")
        self.assertEqual(conv_after_2["title_source"], "auto")

    # 5d. Manual rename before first prompt is preserved
    def test_manual_rename_before_first_prompt_is_preserved(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest")
        renamed = storage.update_conversation_title(self.connection, conv["id"], "My Custom Planned Topic")
        self.assertEqual(renamed["title"], "My Custom Planned Topic")
        self.assertEqual(renamed["title_source"], "manual")

        # First prompt arrives
        storage.start_generation_operation(
            self.connection,
            operation_id="op_manual_pre",
            conversation_id=conv["id"],
            model="llama3:latest",
            user_prompt="Some user prompt",
        )
        conv_after = storage.get_conversation(self.connection, conv["id"])
        self.assertEqual(conv_after["title"], "My Custom Planned Topic")
        self.assertEqual(conv_after["title_source"], "manual")

    # 5e. Manual rename after auto-title is preserved
    def test_manual_rename_after_auto_title_is_preserved(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest")
        storage.start_generation_operation(
            self.connection,
            operation_id="op_auto_pre",
            conversation_id=conv["id"],
            model="llama3:latest",
            user_prompt="Auto titled first prompt",
        )
        storage.finalize_generation_operation(self.connection, "op_auto_pre", "Response 1")

        # User renames manually
        storage.update_conversation_title(self.connection, conv["id"], "User Curated Title")
        conv_renamed = storage.get_conversation(self.connection, conv["id"])
        self.assertEqual(conv_renamed["title"], "User Curated Title")
        self.assertEqual(conv_renamed["title_source"], "manual")

        # Subsequent prompt arrives
        storage.start_generation_operation(
            self.connection,
            operation_id="op_subsequent",
            conversation_id=conv["id"],
            model="llama3:latest",
            user_prompt="Third prompt in thread",
        )
        conv_final = storage.get_conversation(self.connection, conv["id"])
        self.assertEqual(conv_final["title"], "User Curated Title")
        self.assertEqual(conv_final["title_source"], "manual")

    # 5f. Manual rename to literal 'New Chat' is still preserved
    def test_manual_rename_to_literal_new_chat_is_preserved(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest")
        storage.start_generation_operation(
            self.connection,
            operation_id="op_orig",
            conversation_id=conv["id"],
            model="llama3:latest",
            user_prompt="Initial prompt that changed title",
        )
        storage.finalize_generation_operation(self.connection, "op_orig", "Response")

        # User deliberately renames to literal "New Chat"
        storage.update_conversation_title(self.connection, conv["id"], "New Chat")
        conv_renamed = storage.get_conversation(self.connection, conv["id"])
        self.assertEqual(conv_renamed["title"], "New Chat")
        self.assertEqual(conv_renamed["title_source"], "manual")

        # Next prompt must NOT auto-retitle because title_source is 'manual'
        storage.start_generation_operation(
            self.connection,
            operation_id="op_next",
            conversation_id=conv["id"],
            model="llama3:latest",
            user_prompt="Another prompt should not overwrite manual New Chat",
        )
        conv_after = storage.get_conversation(self.connection, conv["id"])
        self.assertEqual(conv_after["title"], "New Chat")
        self.assertEqual(conv_after["title_source"], "manual")

    # 6. Conversation retrieval and listing
    def test_conversation_retrieval_and_listing(self):
        conv1 = storage.create_conversation(self.connection, model="model-a", title="Chat A")
        conv2 = storage.create_conversation(self.connection, model="model-b", title="Chat B")

        fetched1 = storage.get_conversation(self.connection, conv1["id"])
        self.assertIsNotNone(fetched1)
        self.assertEqual(fetched1["title"], "Chat A")

        all_convs = storage.list_conversations(self.connection)
        self.assertEqual(len(all_convs), 2)

        model_a_convs = storage.list_conversations(self.connection, model="model-a")
        self.assertEqual(len(model_a_convs), 1)
        self.assertEqual(model_a_convs[0]["id"], conv1["id"])

    # 7. Message ordering and sequence allocation
    def test_message_ordering_and_sequence_allocation(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest")
        m1 = storage.append_message(self.connection, conv["id"], role="user", content="First prompt")
        m2 = storage.append_message(self.connection, conv["id"], role="assistant", content="First response")
        m3 = storage.append_message(self.connection, conv["id"], role="user", content="Second prompt")

        self.assertEqual(m1["sequence_number"], 1)
        self.assertEqual(m2["sequence_number"], 2)
        self.assertEqual(m3["sequence_number"], 3)

        messages = storage.get_conversation_messages(self.connection, conv["id"])
        self.assertEqual(len(messages), 3)
        self.assertEqual(messages[0]["content"], "First prompt")
        self.assertEqual(messages[1]["content"], "First response")
        self.assertEqual(messages[2]["content"], "Second prompt")

    # 8. Concurrent sequence allocation (guaranteeing uniqueness)
    def test_concurrent_sequence_allocation(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest")
        conn_b = storage.get_connection(self.db_path)
        try:
            m1 = storage.append_message(self.connection, conv["id"], role="user", content="Msg from A")
            m2 = storage.append_message(conn_b, conv["id"], role="user", content="Msg from B")
            self.assertEqual(m1["sequence_number"], 1)
            self.assertEqual(m2["sequence_number"], 2)
        finally:
            conn_b.close()

    # 9. Generation operation creation
    def test_generation_operation_creation(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest")
        fingerprint = storage.compute_payload_fingerprint({"prompt": "Hello"})
        op = storage.start_generation_operation(
            self.connection,
            operation_id="op_001",
            conversation_id=conv["id"],
            model="llama3:latest",
            user_prompt="Hello",
            payload_fingerprint=fingerprint,
        )
        self.assertEqual(op["operation_id"], "op_001")
        self.assertEqual(op["status"], "pending")
        self.assertTrue(op["user_message_id"])

        messages = storage.get_conversation_messages(self.connection, conv["id"])
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["role"], "user")
        self.assertEqual(messages[0]["content"], "Hello")

    # 10. Duplicate operation ID rejection
    def test_duplicate_operation_id_rejection(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest")
        fingerprint = storage.compute_payload_fingerprint("Hello")
        storage.start_generation_operation(
            self.connection,
            operation_id="op_dup",
            conversation_id=conv["id"],
            model="llama3:latest",
            user_prompt="Hello",
            payload_fingerprint=fingerprint,
        )

        # Attempting to start the exact same operation while active raises ActiveOperationError
        with self.assertRaises(storage.ActiveOperationError):
            storage.start_generation_operation(
                self.connection,
                operation_id="op_dup",
                conversation_id=conv["id"],
                model="llama3:latest",
                payload_fingerprint=fingerprint,
            )

        # Finalize operation
        storage.finalize_generation_operation(self.connection, "op_dup", "Done response", status="completed")

        # Now re-submitting duplicate completed operation raises DuplicateOperationError
        with self.assertRaises(storage.DuplicateOperationError):
            storage.start_generation_operation(
                self.connection,
                operation_id="op_dup",
                conversation_id=conv["id"],
                model="llama3:latest",
                payload_fingerprint=fingerprint,
            )

    # 11. Conflicting operation payload rejection
    def test_conflicting_operation_payload_rejection(self):
        conv1 = storage.create_conversation(self.connection, model="llama3:latest")
        conv2 = storage.create_conversation(self.connection, model="llama3:latest")
        fp1 = storage.compute_payload_fingerprint("Prompt 1")
        fp2 = storage.compute_payload_fingerprint("Prompt 2")

        storage.start_generation_operation(
            self.connection,
            operation_id="op_conflict",
            conversation_id=conv1["id"],
            model="llama3:latest",
            user_prompt="Prompt 1",
            payload_fingerprint=fp1,
        )

        with self.assertRaises(storage.ConflictingOperationError):
            storage.start_generation_operation(
                self.connection,
                operation_id="op_conflict",
                conversation_id=conv2["id"],  # Different conversation!
                model="llama3:latest",
                payload_fingerprint=fp2,
            )

    # 12. Single active generation enforcement (partial unique index)
    def test_single_active_generation_enforcement(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest")
        storage.start_generation_operation(
            self.connection,
            operation_id="op_active_1",
            conversation_id=conv["id"],
            model="llama3:latest",
            user_prompt="Prompt 1",
        )

        # Attempting another active generation on the same conversation must be rejected
        with self.assertRaises(storage.ActiveOperationError):
            storage.start_generation_operation(
                self.connection,
                operation_id="op_active_2",
                conversation_id=conv["id"],
                model="llama3:latest",
                user_prompt="Prompt 2",
            )

        # Finalizing op 1 releases the constraint
        storage.finalize_generation_operation(self.connection, "op_active_1", "Response 1")

        # Now op 2 can start cleanly
        op2 = storage.start_generation_operation(
            self.connection,
            operation_id="op_active_2",
            conversation_id=conv["id"],
            model="llama3:latest",
            user_prompt="Prompt 2",
        )
        self.assertEqual(op2["status"], "pending")

    # 13. Retry referencing an existing user message (no duplicate user message)
    def test_retry_referencing_existing_user_message(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest")
        op1 = storage.start_generation_operation(
            self.connection,
            operation_id="op_retry_1",
            conversation_id=conv["id"],
            model="llama3:latest",
            user_prompt="Compute 10+10",
        )
        user_msg_id = op1["user_message_id"]

        # Simulate failure
        storage.finalize_generation_operation(
            self.connection,
            operation_id="op_retry_1",
            assistant_content="Partial cut-off",
            status="failed",
            error_message="Network disconnect",
        )

        # Retry with new operation_id referencing the SAME user_message_id
        op2 = storage.start_generation_operation(
            self.connection,
            operation_id="op_retry_2",
            conversation_id=conv["id"],
            model="llama3:latest",
            user_message_id=user_msg_id,  # Reusing existing user message!
        )
        self.assertEqual(op2["user_message_id"], user_msg_id)

        # Complete retry
        storage.finalize_generation_operation(self.connection, "op_retry_2", "20", status="completed")

        # Verify only ONE user message exists in the conversation!
        messages = storage.get_conversation_messages(self.connection, conv["id"])
        user_messages = [m for m in messages if m["role"] == "user"]
        self.assertEqual(len(user_messages), 1)
        self.assertEqual(user_messages[0]["id"], user_msg_id)

    # 14. Atomic assistant message finalization
    def test_atomic_assistant_message_finalization(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest")
        storage.start_generation_operation(
            self.connection,
            operation_id="op_final",
            conversation_id=conv["id"],
            model="llama3:latest",
            user_prompt="Generate code",
        )
        storage.transition_operation_to_streaming(self.connection, "op_final", initial_content="def ")

        result = storage.finalize_generation_operation(
            self.connection,
            operation_id="op_final",
            assistant_content="def add(a, b): return a + b",
            status="completed",
        )
        self.assertEqual(result["status"], "completed")

        messages = storage.get_conversation_messages(self.connection, conv["id"])
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[1]["role"], "assistant")
        self.assertEqual(messages[1]["status"], "completed")
        self.assertEqual(messages[1]["content"], "def add(a, b): return a + b")

    # 15. Cancelled and failed message persistence
    def test_cancelled_and_failed_message_persistence(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest")

        # Cancelled
        storage.start_generation_operation(self.connection, "op_c", conv["id"], "llama3:latest", "Tell me a joke")
        storage.transition_operation_to_streaming(self.connection, "op_c", "Why did ")
        storage.cancel_generation_operation(self.connection, "op_c", "Why did the chicken ")

        msgs = storage.get_conversation_messages(self.connection, conv["id"])
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[1]["status"], "cancelled")
        self.assertEqual(msgs[1]["content"], "Why did the chicken ")

        # Failed
        storage.start_generation_operation(self.connection, "op_f", conv["id"], "llama3:latest", "Write essay")
        storage.transition_operation_to_streaming(self.connection, "op_f", "In the beginning ")
        storage.finalize_generation_operation(
            self.connection,
            "op_f",
            "In the beginning of time ",
            status="failed",
            error_message="CUDA out of memory",
        )

        msgs = storage.get_conversation_messages(self.connection, conv["id"])
        self.assertEqual(len(msgs), 4)
        self.assertEqual(msgs[3]["status"], "error")
        self.assertEqual(msgs[3]["content"], "In the beginning of time ")

    # 16. Interrupted operation recovery
    def test_interrupted_operation_recovery(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest")
        storage.start_generation_operation(self.connection, "op_crash", conv["id"], "llama3:latest", "Prompt")
        storage.transition_operation_to_streaming(self.connection, "op_crash", "Starting...")

        # Simulate unexpected process crash & startup recovery
        recovered_count = storage.recover_interrupted_operations(self.connection)
        self.assertEqual(recovered_count, 1)

        # Verify operation is marked 'interrupted' and assistant message is marked 'error'
        cur = self.connection.execute("SELECT status FROM generation_operations WHERE id = 'op_crash'")
        self.assertEqual(cur.fetchone()[0], "interrupted")

        msgs = storage.get_conversation_messages(self.connection, conv["id"])
        self.assertEqual(msgs[1]["status"], "error")

        # Verify single active operation lock was released
        op_new = storage.start_generation_operation(self.connection, "op_after_crash", conv["id"], "llama3:latest", "Next prompt")
        self.assertEqual(op_new["status"], "pending")

    # 17. Conversation deletion and foreign key cascade behavior
    def test_conversation_deletion_and_foreign_key_behavior(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest")
        storage.start_generation_operation(self.connection, "op_del", conv["id"], "llama3:latest", "Delete me")

        # Reject deletion during active operation unless force=True
        with self.assertRaises(storage.ActiveOperationError):
            storage.delete_conversation(self.connection, conv["id"], force=False)

        # Force delete
        deleted = storage.delete_conversation(self.connection, conv["id"], force=True)
        self.assertTrue(deleted)

        # Check cascade delete on messages and operations
        msg_count = self.connection.execute(
            "SELECT COUNT(*) FROM messages WHERE conversation_id = ?", (conv["id"],)
        ).fetchone()[0]
        self.assertEqual(msg_count, 0)

        op_count = self.connection.execute(
            "SELECT COUNT(*) FROM generation_operations WHERE conversation_id = ?", (conv["id"],)
        ).fetchone()[0]
        self.assertEqual(op_count, 0)

    # 18. Transaction rollback after injected storage failure
    def test_transaction_rollback_after_injected_storage_failure(self):
        conv = storage.create_conversation(self.connection, model="llama3:latest")

        # Attempt to insert message with invalid role
        with self.assertRaises(ValueError):
            storage.append_message(self.connection, conv["id"], role="invalid_role", content="Fail")

        # Verify no partial rows were committed
        messages = storage.get_conversation_messages(self.connection, conv["id"])
        self.assertEqual(len(messages), 0)


if __name__ == "__main__":
    unittest.main()
