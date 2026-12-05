"""
Integration Tests for Conversations Router & Persistent Streaming (Task 106 Phase 2B)

Validates REST session endpoints, persistent SSE streaming, idempotency, retry without
duplicate user turns, cross-conversation isolation, explicit cancellation, startup recovery,
legacy chat backward compatibility, and connection cleanup on Windows using isolated
temporary SQLite databases and FastAPI dependency overrides.
"""

from collections.abc import AsyncIterator
import contextlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from auth_test_helpers import setup_isolated_test_auth, teardown_isolated_test_auth
import conversation_storage as storage
import dependencies
import main
import model_registry
from runtimes.base import RuntimeAdapter, RuntimeResponseError
from runtimes.ollama import OllamaRuntime
from services import generation_manager


class FakeOllamaResponse:
    def __init__(self, models):
        self.models = models

    def raise_for_status(self):
        pass

    def json(self):
        return {"models": self.models}


class FakeStreamingContext:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass


class FakeStreamingResponse:
    def __init__(self, lines, error=None):
        self.lines = lines
        self.error = error

    def raise_for_status(self):
        if self.error and not self.lines:
            request = httpx.Request("POST", "http://ollama/api/chat")
            response = httpx.Response(500, request=request)
            raise httpx.HTTPStatusError("Simulated Ollama 500", request=request, response=response)

    async def aiter_lines(self):
        for line in self.lines:
            yield line
        if self.error:
            request = httpx.Request("POST", "http://ollama/api/chat")
            response = httpx.Response(500, request=request)
            raise httpx.HTTPStatusError("Simulated Ollama 500", request=request, response=response)


class FakeChatClient:
    def __init__(self, stream_lines=None, stream_error=None):
        self.models = [
            {
                "name": "llama3.2:3b",
                "digest": "test-digest-llama",
                "size": 2048,
                "modified_at": "2026-11-04T00:00:00Z",
                "details": {"format": "gguf", "family": "llama", "parameter_size": "3B"},
            },
            {
                "name": "mistral:7b",
                "digest": "test-digest-mistral",
                "size": 4096,
                "modified_at": "2026-11-04T00:00:00Z",
                "details": {"format": "gguf", "family": "mistral", "parameter_size": "7B"},
            },
        ]
        self.stream_lines = stream_lines if stream_lines is not None else [
            json.dumps({"message": {"role": "assistant", "content": "Hello"}, "done": False}),
            json.dumps({"message": {"role": "assistant", "content": " there!"}, "done": False}),
            json.dumps({"done": True}),
        ]
        self.stream_error = stream_error

    async def get(self, path, **kwargs):
        if path == "/api/tags":
            return FakeOllamaResponse(self.models)
        raise AssertionError(f"Unexpected GET path: {path}")

    def stream(self, method, path, **kwargs):
        if method != "POST" or path != "/api/chat":
            raise AssertionError(f"Unexpected Ollama request: {method} {path}")
        return FakeStreamingContext(FakeStreamingResponse(self.stream_lines, error=self.stream_error))


class ConversationsRouterTests(unittest.IsolatedAsyncioTestCase):
    @contextlib.contextmanager
    def open_db(self):
        """Context manager providing an isolated connection to the test conversation database."""
        conn = storage.get_connection(self.conv_db_path)
        try:
            yield conn
        finally:
            conn.close()

    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.conv_db_path = Path(self.temp_dir.name) / "test_conversations.db"
        self.reg_db_path = Path(self.temp_dir.name) / "test_registry.db"
        self.reg_connections = []

        # 1. Setup isolated conversation storage provider & FastAPI dependency override
        def isolated_conv_provider():
            return storage.get_connection(self.conv_db_path)

        async def override_get_conversations_db_connection():
            conn = isolated_conv_provider()
            try:
                yield conn
            finally:
                conn.close()

        main.app.dependency_overrides[dependencies.get_conversations_db_connection] = (
            override_get_conversations_db_connection
        )
        self.provider_patch = patch.object(
            dependencies, "get_conversations_db_provider", isolated_conv_provider
        )
        self.provider_patch.start()

        # 2. Setup isolated registry connection
        def isolated_reg_conn(db_path=None, *args, **kwargs):
            target = db_path if db_path is not None else self.reg_db_path
            conn = sqlite3.connect(str(target))
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            self.reg_connections.append(conn)
            return conn

        self.reg_conn_patch = patch.object(main, "get_connection", isolated_reg_conn)
        self.reg_conn_patch.start()
        self.reg_conn_patch2 = patch.object(model_registry, "get_connection", isolated_reg_conn)
        self.reg_conn_patch2.start()

        # 3. Initialize test databases
        storage.initialize_database(self.conv_db_path)
        model_registry.initialize_registry()

        # 4. Setup mock Ollama runtime
        self.fake_client = FakeChatClient()
        self.original_http_client = getattr(main.app.state, "http_client", None)
        self.original_runtime = getattr(main.app.state, "runtime", None)
        main.app.state.http_client = self.fake_client
        main.app.state.runtime = OllamaRuntime(self.fake_client)
        self.auth_ctx = await setup_isolated_test_auth(main.app)

        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
            headers=self.auth_ctx.headers,
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        teardown_isolated_test_auth(self.auth_ctx, main.app)
        main.app.dependency_overrides.clear()
        main.app.state.http_client = self.original_http_client
        main.app.state.runtime = self.original_runtime

        self.provider_patch.stop()
        self.reg_conn_patch.stop()
        self.reg_conn_patch2.stop()

        for conn in self.reg_connections:
            conn.close()

        # Deletion must succeed without PermissionError (no suppressed exceptions)
        self.temp_dir.cleanup()

    # 1. Conversation creation
    async def test_conversation_creation(self):
        response = await self.client.post(
            "/api/conversations",
            json={"model": "llama3.2:3b", "title": "Refactoring Session"},
        )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertTrue(data["id"])
        self.assertEqual(data["model"], "llama3.2:3b")
        self.assertEqual(data["title"], "Refactoring Session")
        self.assertEqual(data["title_source"], "default")

    # 2. Conversation listing and model filtering
    async def test_conversation_listing_and_model_filtering(self):
        await self.client.post("/api/conversations", json={"model": "llama3.2:3b", "title": "Llama Chat"})
        await self.client.post("/api/conversations", json={"model": "mistral:7b", "title": "Mistral Chat"})

        # List all
        res_all = await self.client.get("/api/conversations")
        self.assertEqual(res_all.status_code, 200)
        self.assertEqual(len(res_all.json()), 2)

        # Filter by model
        res_filter = await self.client.get("/api/conversations?model=llama3.2:3b")
        self.assertEqual(res_filter.status_code, 200)
        filtered = res_filter.json()
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["model"], "llama3.2:3b")

    # 3. Conversation retrieval with ordered messages
    async def test_conversation_retrieval_with_ordered_messages(self):
        conv_res = await self.client.post("/api/conversations", json={"model": "llama3.2:3b", "title": "Detail Test"})
        conv_id = conv_res.json()["id"]

        with self.open_db() as conn:
            storage.append_message(conn, conv_id, "user", "Message 1")
            storage.append_message(conn, conv_id, "assistant", "Message 2")

        res = await self.client.get(f"/api/conversations/{conv_id}")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["id"], conv_id)
        self.assertEqual(len(data["messages"]), 2)
        self.assertEqual(data["messages"][0]["sequence_number"], 1)
        self.assertEqual(data["messages"][0]["content"], "Message 1")
        self.assertEqual(data["messages"][1]["sequence_number"], 2)
        self.assertEqual(data["messages"][1]["content"], "Message 2")

    # 4. Conversation renaming
    async def test_conversation_renaming(self):
        conv_res = await self.client.post("/api/conversations", json={"model": "llama3.2:3b", "title": "Old Name"})
        conv_id = conv_res.json()["id"]

        res = await self.client.patch(f"/api/conversations/{conv_id}", json={"title": "New Name"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["title"], "New Name")
        self.assertEqual(res.json()["title_source"], "manual")

        # Verify persisted
        get_res = await self.client.get(f"/api/conversations/{conv_id}")
        self.assertEqual(get_res.json()["title"], "New Name")
        self.assertEqual(get_res.json()["title_source"], "manual")

    # 4b. Auto title on first stream prompt
    async def test_auto_title_on_first_stream_prompt(self):
        conv_res = await self.client.post("/api/conversations", json={"model": "llama3.2:3b"})
        conv_id = conv_res.json()["id"]
        self.assertEqual(conv_res.json()["title"], "New Chat")
        self.assertEqual(conv_res.json()["title_source"], "default")

        res = await self.client.post(
            "/api/chat/stream",
            json={
                "model": "llama3.2:3b",
                "conversation_id": conv_id,
                "operation_id": "op_auto_title_1",
                "message": "Explain general relativity in simple terms\nWith math",
            },
        )
        self.assertEqual(res.status_code, 200)

        # Check conversation metadata via GET /api/conversations/{id}
        conv_detail = (await self.client.get(f"/api/conversations/{conv_id}")).json()
        self.assertEqual(conv_detail["title"], "Explain general relativity in simple terms")
        self.assertEqual(conv_detail["title_source"], "auto")

    # 5. Conversation deletion (cascade)
    async def test_conversation_deletion(self):
        conv_res = await self.client.post("/api/conversations", json={"model": "llama3.2:3b"})
        conv_id = conv_res.json()["id"]

        del_res = await self.client.delete(f"/api/conversations/{conv_id}")
        self.assertEqual(del_res.status_code, 200)
        self.assertTrue(del_res.json()["deleted"])

        # Fetch returns 404
        get_res = await self.client.get(f"/api/conversations/{conv_id}")
        self.assertEqual(get_res.status_code, 404)

    # 6. Missing conversation handling (404)
    async def test_missing_conversation_handling(self):
        res = await self.client.get("/api/conversations/nonexistent-id")
        self.assertEqual(res.status_code, 404)

        res_patch = await self.client.patch("/api/conversations/nonexistent-id", json={"title": "Foo"})
        self.assertEqual(res_patch.status_code, 404)

        res_del = await self.client.delete("/api/conversations/nonexistent-id")
        self.assertEqual(res_del.status_code, 404)

    # 7. Invalid request validation (422)
    async def test_invalid_request_validation(self):
        # Empty model
        res = await self.client.post("/api/conversations", json={"model": ""})
        self.assertEqual(res.status_code, 422)

        # Blank title rename
        conv = (await self.client.post("/api/conversations", json={"model": "llama3.2:3b"})).json()
        res_blank = await self.client.patch(f"/api/conversations/{conv['id']}", json={"title": "   "})
        self.assertEqual(res_blank.status_code, 422)

    # 8. Model association enforcement (409)
    async def test_model_association_enforcement(self):
        conv = (await self.client.post("/api/conversations", json={"model": "llama3.2:3b"})).json()

        # Requesting stream with mistral:7b on a llama3.2:3b conversation returns 409
        res = await self.client.post(
            "/api/chat/stream",
            json={
                "model": "mistral:7b",
                "conversation_id": conv["id"],
                "operation_id": "op_mismatch_1",
                "message": "Hello",
            },
        )
        self.assertEqual(res.status_code, 409)
        self.assertIn("does not match conversation model", res.json()["detail"])

    # 9. Persisted streaming completion
    async def test_persisted_streaming_completion(self):
        conv = (await self.client.post("/api/conversations", json={"model": "llama3.2:3b"})).json()
        conv_id = conv["id"]

        res = await self.client.post(
            "/api/chat/stream",
            json={
                "model": "llama3.2:3b",
                "conversation_id": conv_id,
                "operation_id": "op_stream_ok",
                "message": "Hello stream",
            },
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers["content-type"], "text/event-stream; charset=utf-8")

        body = res.text
        self.assertIn("event: delta", body)
        self.assertIn("event: done", body)

        # Verify messages in database
        conv_detail = (await self.client.get(f"/api/conversations/{conv_id}")).json()
        msgs = conv_detail["messages"]
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["role"], "user")
        self.assertEqual(msgs[0]["content"], "Hello stream")
        self.assertEqual(msgs[1]["role"], "assistant")
        self.assertEqual(msgs[1]["content"], "Hello there!")
        self.assertEqual(msgs[1]["status"], "completed")

    # 10. Persisted streaming failure
    async def test_persisted_streaming_failure(self):
        conv = (await self.client.post("/api/conversations", json={"model": "llama3.2:3b"})).json()
        conv_id = conv["id"]

        # Simulate runtime failure
        self.fake_client.stream_error = True
        self.fake_client.stream_lines = [
            json.dumps({"message": {"role": "assistant", "content": "Partial chunk"}, "done": False})
        ]

        res = await self.client.post(
            "/api/chat/stream",
            json={
                "model": "llama3.2:3b",
                "conversation_id": conv_id,
                "operation_id": "op_stream_err",
                "message": "Cause error",
            },
        )
        self.assertEqual(res.status_code, 200)
        body = res.text
        self.assertIn("event: delta", body)
        self.assertIn("event: error", body)
        self.assertNotIn("event: done", body)

        # Database must preserve partial content with status='error'
        conv_detail = (await self.client.get(f"/api/conversations/{conv_id}")).json()
        msgs = conv_detail["messages"]
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[1]["status"], "error")
        self.assertEqual(msgs[1]["content"], "Partial chunk")

    # 11. Explicit cancellation via cancel endpoint
    async def test_explicit_cancellation(self):
        conv_res = await self.client.post("/api/conversations", json={"model": "llama3.2:3b"})
        conv_id = conv_res.json()["id"]

        # Start operation
        with self.open_db() as conn:
            storage.start_generation_operation(
                conn,
                operation_id="op_cancel_me",
                conversation_id=conv_id,
                model="llama3.2:3b",
                user_prompt="Cancel prompt",
            )
            storage.transition_operation_to_streaming(conn, "op_cancel_me", "Starting ")

        # Call cancellation endpoint
        cancel_res = await self.client.post(
            f"/api/conversations/{conv_id}/operations/op_cancel_me/cancel"
        )
        self.assertEqual(cancel_res.status_code, 200)
        self.assertTrue(cancel_res.json()["cancelled"])
        self.assertEqual(cancel_res.json()["status"], "cancelled")

        # Database reflects cancelled status
        with self.open_db() as conn:
            op = storage.get_generation_operation(conn, "op_cancel_me")
            self.assertEqual(op["status"], "cancelled")
            msgs = storage.get_conversation_messages(conn, conv_id)
            self.assertEqual(msgs[1]["status"], "cancelled")

    # 12. Network disconnection handling
    async def test_network_disconnection(self):
        conv_res = await self.client.post("/api/conversations", json={"model": "llama3.2:3b"})
        conv_id = conv_res.json()["id"]

        # Verify cancel_generation_operation handles socket cut-offs cleanly
        with self.open_db() as conn:
            storage.start_generation_operation(conn, "op_disconnect", conv_id, "llama3.2:3b", "Prompt")
            storage.transition_operation_to_streaming(conn, "op_disconnect", "Partial before disconnect")
            storage.cancel_generation_operation(conn, "op_disconnect", "Partial before disconnect")

            op = storage.get_generation_operation(conn, "op_disconnect")
            self.assertEqual(op["status"], "cancelled")
            msgs = storage.get_conversation_messages(conn, conv_id)
            self.assertEqual(msgs[1]["status"], "cancelled")
            self.assertEqual(msgs[1]["content"], "Partial before disconnect")

    # 13. Duplicate operation IDs (idempotency rejection)
    async def test_duplicate_operation_ids(self):
        conv_res = await self.client.post("/api/conversations", json={"model": "llama3.2:3b"})
        conv_id = conv_res.json()["id"]

        # Stream once with op_duplicate_id
        res1 = await self.client.post(
            "/api/chat/stream",
            json={
                "model": "llama3.2:3b",
                "conversation_id": conv_id,
                "operation_id": "op_duplicate_id",
                "message": "Prompt",
            },
        )
        self.assertEqual(res1.status_code, 200)

        # Stream second time with same op_duplicate_id returns 409
        res2 = await self.client.post(
            "/api/chat/stream",
            json={
                "model": "llama3.2:3b",
                "conversation_id": conv_id,
                "operation_id": "op_duplicate_id",
                "message": "Prompt",
            },
        )
        self.assertEqual(res2.status_code, 409)
        detail = res2.json()["detail"]
        self.assertTrue("already concluded" in detail or "already exists" in detail)

    # 14. Concurrent generation rejection (single active generation)
    async def test_concurrent_generation_rejection(self):
        conv_res = await self.client.post("/api/conversations", json={"model": "llama3.2:3b"})
        conv_id = conv_res.json()["id"]

        # Manually create pending operation
        with self.open_db() as conn:
            storage.start_generation_operation(conn, "op_active_sim", conv_id, "llama3.2:3b", "Prompt 1")

        # Attempt to stream while op_active_sim is pending returns 409
        res = await self.client.post(
            "/api/chat/stream",
            json={
                "model": "llama3.2:3b",
                "conversation_id": conv_id,
                "operation_id": "op_concurrent_attempt",
                "message": "Prompt 2",
            },
        )
        self.assertEqual(res.status_code, 409)
        self.assertIn("already has an active generation", res.json()["detail"])

    # 15. Retry without duplicate user prompts
    async def test_retry_without_duplicate_user_prompts(self):
        conv_res = await self.client.post("/api/conversations", json={"model": "llama3.2:3b"})
        conv_id = conv_res.json()["id"]

        # 1. Start turn 1 and fail it
        with self.open_db() as conn:
            op1 = storage.start_generation_operation(conn, "op_retry_test_1", conv_id, "llama3.2:3b", "Compute 5+5")
            user_msg_id = op1["user_message_id"]
            storage.transition_operation_to_streaming(conn, "op_retry_test_1", "1")
            storage.finalize_generation_operation(conn, "op_retry_test_1", "1", status="failed", error_message="Timeout")

        # 2. Issue retry via /api/chat/stream referencing retry_user_message_id
        retry_res = await self.client.post(
            "/api/chat/stream",
            json={
                "model": "llama3.2:3b",
                "conversation_id": conv_id,
                "operation_id": "op_retry_test_2",
                "retry_user_message_id": user_msg_id,
                "message": "Compute 5+5",
            },
        )
        self.assertEqual(retry_res.status_code, 200)

        # Verify only ONE user message exists in the conversation history!
        conv_data = (await self.client.get(f"/api/conversations/{conv_id}")).json()
        user_msgs = [m for m in conv_data["messages"] if m["role"] == "user"]
        self.assertEqual(len(user_msgs), 1)
        self.assertEqual(user_msgs[0]["id"], user_msg_id)

    # 16. Cross-conversation retry rejection
    async def test_cross_conversation_retry_rejection(self):
        conv1 = (await self.client.post("/api/conversations", json={"model": "llama3.2:3b"})).json()
        conv2 = (await self.client.post("/api/conversations", json={"model": "llama3.2:3b"})).json()

        with self.open_db() as conn:
            m1 = storage.append_message(conn, conv1["id"], "user", "Message from conv 1")

        # Attempt to retry in conv2 using user message from conv1
        res = await self.client.post(
            "/api/chat/stream",
            json={
                "model": "llama3.2:3b",
                "conversation_id": conv2["id"],
                "operation_id": "op_cross_conv",
                "retry_user_message_id": m1["id"],
                "message": "Retry",
            },
        )
        self.assertEqual(res.status_code, 404)
        self.assertIn("does not belong to conversation", res.json()["detail"])

    # 17. Deletion during active generation
    async def test_deletion_during_active_generation(self):
        conv_res = await self.client.post("/api/conversations", json={"model": "llama3.2:3b"})
        conv_id = conv_res.json()["id"]

        with self.open_db() as conn:
            storage.start_generation_operation(conn, "op_del_guard", conv_id, "llama3.2:3b", "Active")

        # Deleting without force returns 409
        del_res = await self.client.delete(f"/api/conversations/{conv_id}")
        self.assertEqual(del_res.status_code, 409)

        # Deleting with force=true succeeds
        del_force = await self.client.delete(f"/api/conversations/{conv_id}?force=true")
        self.assertEqual(del_force.status_code, 200)

    # 18. Persistence failure before SSE completion
    async def test_persistence_failure_before_sse_completion(self):
        conv_res = await self.client.post("/api/conversations", json={"model": "llama3.2:3b"})
        conv_id = conv_res.json()["id"]

        # Patch finalize_generation_operation to raise an error
        with patch.object(storage, "finalize_generation_operation", side_effect=sqlite3.OperationalError("Simulated DB lock")):
            res = await self.client.post(
                "/api/chat/stream",
                json={
                    "model": "llama3.2:3b",
                    "conversation_id": conv_id,
                    "operation_id": "op_persist_fail",
                    "message": "Fail persistence",
                },
            )
            self.assertEqual(res.status_code, 200)
            body = res.text
            # Terminal success 'event: done' must NOT be emitted if DB commit fails!
            self.assertNotIn("event: done", body)
            self.assertIn("event: error", body)

    # 19. Startup recovery
    async def test_startup_recovery(self):
        conv_res = await self.client.post("/api/conversations", json={"model": "llama3.2:3b"})
        conv_id = conv_res.json()["id"]

        with self.open_db() as conn:
            storage.start_generation_operation(conn, "op_interrupted", conv_id, "llama3.2:3b", "Prompt")
            storage.transition_operation_to_streaming(conn, "op_interrupted", "Partial")

        # Simulate startup recovery
        with self.open_db() as conn:
            storage.recover_interrupted_operations(conn)
            op = storage.get_generation_operation(conn, "op_interrupted")
            self.assertEqual(op["status"], "interrupted")
            msgs = storage.get_conversation_messages(conn, conv_id)
            self.assertEqual(msgs[1]["status"], "error")

    # 20. Legacy ephemeral chat backward compatibility
    async def test_legacy_ephemeral_chat_backward_compatibility(self):
        # Without conversation_id, executes ephemerally
        res_stream = await self.client.post(
            "/api/chat/stream",
            json={
                "model": "llama3.2:3b",
                "message": "Ephemeral prompt",
            },
        )
        self.assertEqual(res_stream.status_code, 200)
        self.assertIn("event: done", res_stream.text)

        # Database conversations table remains empty
        convs = (await self.client.get("/api/conversations")).json()
        self.assertEqual(len(convs), 0)

    # 21. Regression: Repeated requests release database connections and allow Windows cleanup
    async def test_repeated_requests_release_connections_and_allow_cleanup(self):
        """Verify that repeated requests deterministically release connections allowing SQLite file deletion on Windows."""
        dedicated_temp = tempfile.TemporaryDirectory()
        dedicated_db_path = Path(dedicated_temp.name) / "dedicated_leak_test.db"
        storage.initialize_database(dedicated_db_path)

        def dedicated_provider():
            return storage.get_connection(dedicated_db_path)

        async def override_dedicated_conn():
            conn = dedicated_provider()
            try:
                yield conn
            finally:
                conn.close()

        saved_override = main.app.dependency_overrides.get(dependencies.get_conversations_db_connection)
        main.app.dependency_overrides[dependencies.get_conversations_db_connection] = override_dedicated_conn

        with patch.object(dependencies, "get_conversations_db_provider", dedicated_provider):
            for i in range(3):
                create_res = await self.client.post(
                    "/api/conversations",
                    json={"model": "llama3.2:3b", "title": f"Iter {i}"},
                )
                self.assertEqual(create_res.status_code, 201)
                cid = create_res.json()["id"]

                list_res = await self.client.get("/api/conversations")
                self.assertEqual(list_res.status_code, 200)

                detail_res = await self.client.get(f"/api/conversations/{cid}")
                self.assertEqual(detail_res.status_code, 200)

                patch_res = await self.client.patch(
                    f"/api/conversations/{cid}",
                    json={"title": f"Renamed {i}"},
                )
                self.assertEqual(patch_res.status_code, 200)

                stream_res = await self.client.post(
                    "/api/chat/stream",
                    json={
                        "model": "llama3.2:3b",
                        "conversation_id": cid,
                        "operation_id": f"op_rep_leak_{i}",
                        "message": f"Prompt {i}",
                    },
                )
                self.assertEqual(stream_res.status_code, 200)

                del_res = await self.client.delete(f"/api/conversations/{cid}")
                self.assertEqual(del_res.status_code, 200)

        # Restore original override
        if saved_override is not None:
            main.app.dependency_overrides[dependencies.get_conversations_db_connection] = saved_override
        else:
            main.app.dependency_overrides.pop(dependencies.get_conversations_db_connection, None)

        # Verification: on Windows, if any connection remained unclosed, cleanup() raises PermissionError [WinError 32]
        dedicated_temp.cleanup()
        self.assertFalse(os.path.exists(dedicated_temp.name))


if __name__ == "__main__":
    unittest.main()
