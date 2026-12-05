import contextlib
import json
import sys
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from auth_test_helpers import setup_isolated_test_auth, teardown_isolated_test_auth
import main
import model_registry


class FakeOllamaResponse:
    def __init__(self, models):
        self.models = models

    def raise_for_status(self):
        pass

    def json(self):
        return {"models": self.models}


class FakeDeleteResponse:
    def __init__(self, fail=False):
        self.fail = fail

    def raise_for_status(self):
        if self.fail:
            request = httpx.Request("DELETE", "http://ollama/api/delete")
            response = httpx.Response(500, request=request)
            raise httpx.HTTPStatusError(
                "Simulated deletion failure",
                request=request,
                response=response,
            )


class FakeOllamaClient:
    def __init__(self):
        self.delete_fails = False
        self.delete_calls = []
        self.models = [
            {
                "name": "test-model:1b",
                "digest": "test-digest",
                "size": 1024,
                "modified_at": "2026-10-21T00:00:00Z",
                "details": {
                    "format": "gguf",
                    "family": "test-family",
                    "parameter_size": "1B",
                    "quantization_level": "Q4_K_M",
                },
                "capabilities": ["completion"],
            }
        ]

    async def get(self, path, **kwargs):
        if path != "/api/tags":
            raise AssertionError(f"Unexpected Ollama endpoint: {path}")
        return FakeOllamaResponse(self.models)

    async def request(self, method, path, **kwargs):
        self.delete_calls.append((method, path, kwargs))
        if method != "DELETE" or path != "/api/delete":
            raise AssertionError(f"Unexpected Ollama request: {method} {path}")
        return FakeDeleteResponse(fail=self.delete_fails)


class FakeChatResponse:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


class FakeChatClient(FakeOllamaClient):
    def __init__(self, chat_data=None, stream_lines=None, stream_error=None):
        super().__init__()
        self.chat_data = chat_data or {
            "message": {"content": "Hello from the test model"},
            "done": True,
        }
        self.chat_calls = []
        self.stream_lines = stream_lines if stream_lines is not None else [
            json.dumps({"message": {"role": "assistant", "content": "Hello"}, "done": False}),
            json.dumps({"message": {"role": "assistant", "content": " world"}, "done": False}),
            json.dumps({"done": True}),
        ]
        self.stream_error = stream_error
        self.stream_calls = []

    async def post(self, path, **kwargs):
        if path != "/api/chat":
            raise AssertionError(f"Unexpected Ollama endpoint: {path}")
        self.chat_calls.append((path, kwargs))
        return FakeChatResponse(self.chat_data)

    def stream(self, method, path, **kwargs):
        if method != "POST" or path != "/api/chat":
            raise AssertionError(f"Unexpected Ollama request: {method} {path}")
        self.stream_calls.append((method, path, kwargs))
        return FakeStreamingContext(FakeStreamingResponse(self.stream_lines, error=self.stream_error))


class FakeStreamingResponse:
    def __init__(self, lines, error=None):
        self.lines = lines
        self.error = error

    def raise_for_status(self):
        if self.error and not self.lines:
            raise self.error

    async def aiter_lines(self):
        for line in self.lines:
            yield line
        if self.error:
            raise self.error


class FakeStreamingContext:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class FakePullClient(FakeOllamaClient):
    def __init__(self, lines, models=None):
        super().__init__()
        if models is not None:
            self.models = models
        self.response = FakeStreamingResponse(lines)

    def stream(self, method, path, **kwargs):
        if method != "POST" or path != "/api/pull":
            raise AssertionError(f"Unexpected Ollama request: {method} {path}")
        return FakeStreamingContext(self.response)


class RegistrySyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_registry.db"
        self.connections = []

        def isolated_connection(db_path=None):
            target = self.db_path if db_path is None else db_path
            connection = sqlite3.connect(target)
            self.connections.append(connection)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            return connection

        self.registry_connection_patch = patch.object(
            model_registry, "get_connection", isolated_connection
        )
        self.registry_connection_patch.start()

        self.db_path_patch = patch.object(
            model_registry, "DATABASE_PATH", self.db_path
        )
        self.db_path_patch.start()

        model_registry.initialize_registry()

        self.original_http_client = getattr(
            main.app.state, "http_client", None
        )
        self.original_runtime = getattr(main.app.state, "runtime", None)
        main.app.state.http_client = FakeOllamaClient()
        main.app.state.runtime = main.OllamaRuntime(
            main.app.state.http_client
        )
        self.auth_ctx = await setup_isolated_test_auth(main.app)

        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
            headers=self.auth_ctx.headers,
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        teardown_isolated_test_auth(self.auth_ctx, main.app)

        if self.original_http_client is None:
            if hasattr(main.app.state, "http_client"):
                del main.app.state.http_client
        else:
            main.app.state.http_client = self.original_http_client

        if self.original_runtime is None:
            if hasattr(main.app.state, "runtime"):
                del main.app.state.runtime
        else:
            main.app.state.runtime = self.original_runtime

        for connection in self.connections:
            connection.close()

        self.db_path_patch.stop()
        self.registry_connection_patch.stop()

        self.temp_dir.cleanup()

    async def test_runtime_status_uses_runtime_adapter(self):
        response = await self.client.get("/api/runtime/status")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["runtime"], "ollama")
        self.assertEqual(data["status"], "connected")
        self.assertEqual(data["model_count"], 1)
        self.assertEqual(
            data["capabilities"],
            {
                "supports_chat": True,
                "supports_chat_stream": True,
                "can_list_models": True,
                "can_pull_models": True,
                "can_delete_models": True,
                "has_byte_progress": True,
            },
        )

    async def test_sync_creates_model_and_installation(self):
        response = await self.client.post("/api/registry/sync/ollama")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["discovered"], 1)
        self.assertEqual(response.json()["models_created"], 1)
        self.assertEqual(response.json()["installations_created"], 1)

        with contextlib.closing(main.get_connection()) as connection:
            models = connection.execute(
                "SELECT * FROM models"
            ).fetchall()
            installations = connection.execute(
                "SELECT * FROM model_installations"
            ).fetchall()

        self.assertEqual(len(models), 1)
        self.assertEqual(models[0]["canonical_name"], "test-model:1b")
        self.assertEqual(len(installations), 1)
        self.assertEqual(installations[0]["status"], "installed")
        self.assertEqual(
            installations[0]["runtime_model_id"], "test-model:1b"
        )

    async def test_repeated_sync_does_not_create_duplicates(self):
        first = await self.client.post("/api/registry/sync/ollama")
        second = await self.client.post("/api/registry/sync/ollama")

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["models_created"], 0)
        self.assertEqual(second.json()["installations_created"], 0)
        self.assertEqual(second.json()["installations_updated"], 1)

        with contextlib.closing(main.get_connection()) as connection:
            model_count = connection.execute(
                "SELECT COUNT(*) FROM models"
            ).fetchone()[0]
            installation_count = connection.execute(
                "SELECT COUNT(*) FROM model_installations"
            ).fetchone()[0]

        self.assertEqual(model_count, 1)
        self.assertEqual(installation_count, 1)


    async def test_sync_marks_externally_removed_model(self):
        first = await self.client.post("/api/registry/sync/ollama")
        self.assertEqual(first.status_code, 200)

        first_result = first.json()
        self.assertEqual(first_result["installations_created"], 1)

        main.app.state.http_client.models = []

        second = await self.client.post("/api/registry/sync/ollama")
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["discovered"], 0)
        self.assertEqual(second.json()["installations_updated"], 1)

        with contextlib.closing(main.get_connection()) as connection:
            installation = connection.execute(
                """
                SELECT mi.status, mi.model_id, m.canonical_name
                FROM model_installations AS mi
                JOIN models AS m ON m.id = mi.model_id
                WHERE mi.runtime = 'ollama'
                  AND mi.runtime_model_id = 'test-model:1b'
                """
            ).fetchone()

        self.assertIsNotNone(installation)
        self.assertEqual(installation["status"], "removed")
        self.assertEqual(installation["canonical_name"], "test-model:1b")
    async def test_invalid_model_identifier_is_rejected(self):
        response = await self.client.post(
            "/api/models/pull",
            json={"model": "invalid model name"},
        )

        self.assertEqual(response.status_code, 422)

    async def test_already_installed_model_is_rejected(self):
        response = await self.client.post(
            "/api/models/pull",
            json={"model": "test-model:1b"},
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn("already installed", response.json()["detail"])

    async def test_duplicate_active_download_is_rejected(self):
        model = "busy-model:1b"
        model_registry.create_pull_job(
            job_id="existing-job",
            runtime="ollama",
            model=model,
            status="downloading",
            message="Existing download in progress.",
        )

        response = await self.client.post(
            "/api/models/pull",
            json={"model": model},
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("already in progress", response.json()["detail"])

    async def test_unknown_download_job_returns_404(self):
        response = await self.client.get(
            "/api/models/pull/nonexistent-job"
        )

        self.assertEqual(response.status_code, 404)


    async def test_pull_worker_completes_and_cleans_up(self):
        job_id = "test-success-job"
        model = "simulated-model:1b"
        model_registry.create_pull_job(
            job_id=job_id,
            runtime="ollama",
            model=model,
            status="queued",
            message="Starting model download.",
        )
        previous_client = main.app.state.http_client
        previous_runtime = main.app.state.runtime
        main.app.state.http_client = FakePullClient(
            [
                json.dumps({
                    "status": "downloading",
                    "completed": 25,
                    "total": 100,
                }),
                json.dumps({
                    "status": "verifying",
                    "completed": 100,
                    "total": 100,
                }),
            ],
            models=[{"name": model}],
        )
        main.app.state.runtime = main.OllamaRuntime(main.app.state.http_client)

        try:
            await main.run_model_pull(job_id, model, runtime=main.app.state.runtime)

            job = model_registry.get_pull_job(job_id)
            self.assertIsNotNone(job)
            self.assertEqual(job["status"], "completed")
            self.assertEqual(job["progress"], 100.0)
            self.assertEqual(job["completed_bytes"], 100)
            self.assertEqual(job["total_bytes"], 100)
            self.assertEqual(job["message"], "Model download completed.")
            self.assertIsNone(model_registry.get_active_pull_job(runtime="ollama", model=model))

            # Verify automatic post-pull registry reconciliation
            with contextlib.closing(model_registry.get_connection()) as conn:
                inst = conn.execute(
                    "SELECT status FROM model_installations WHERE runtime = 'ollama' AND runtime_model_id = ?",
                    (model,),
                ).fetchone()
            self.assertIsNotNone(inst)
            self.assertEqual(inst["status"], "installed")
        finally:
            main.app.state.http_client = previous_client
            main.app.state.runtime = previous_runtime

    async def test_pull_worker_completes_even_if_registry_reconciliation_fails(self):
        job_id = "test-sync-fail-job"
        model = "sync-fail-model:1b"
        model_registry.create_pull_job(
            job_id=job_id,
            runtime="ollama",
            model=model,
            status="queued",
            message="Starting model download.",
        )
        previous_client = main.app.state.http_client
        previous_runtime = main.app.state.runtime

        class BrokenSyncClient(FakePullClient):
            async def get(self, path, **kwargs):
                raise httpx.ConnectError("Ollama broke during post-pull discovery")

        main.app.state.http_client = BrokenSyncClient([
            json.dumps({"status": "downloading", "completed": 100, "total": 100}),
        ])
        main.app.state.runtime = main.OllamaRuntime(main.app.state.http_client)

        try:
            await main.run_model_pull(job_id, model, runtime=main.app.state.runtime)

            job = model_registry.get_pull_job(job_id)
            self.assertIsNotNone(job)
            self.assertEqual(job["status"], "completed")
            self.assertEqual(job["progress"], 100.0)
            self.assertEqual(job["message"], "Model download completed.")
            self.assertIsNone(model_registry.get_active_pull_job(runtime="ollama", model=model))
        finally:
            main.app.state.http_client = previous_client
            main.app.state.runtime = previous_runtime

    async def test_pull_worker_failure_cleans_up(self):
        job_id = "test-failure-job"
        model = "simulated-failing-model:1b"
        model_registry.create_pull_job(
            job_id=job_id,
            runtime="ollama",
            model=model,
            status="queued",
            message="Starting model download.",
        )
        previous_client = main.app.state.http_client
        previous_runtime = main.app.state.runtime
        main.app.state.http_client = FakePullClient([
            json.dumps({"error": "Simulated download failure"}),
        ])
        main.app.state.runtime = main.OllamaRuntime(main.app.state.http_client)

        try:
            await main.run_model_pull(job_id, model, runtime=main.app.state.runtime)

            job = model_registry.get_pull_job(job_id)
            self.assertIsNotNone(job)
            self.assertEqual(job["status"], "failed")
            self.assertIn("Simulated download failure", job["message"])
            self.assertIsNone(model_registry.get_active_pull_job(runtime="ollama", model=model))
        finally:
            main.app.state.http_client = previous_client
            main.app.state.runtime = previous_runtime


    async def test_successful_deletion_marks_installation_removed(self):
        sync_response = await self.client.post("/api/registry/sync/ollama")
        self.assertEqual(sync_response.status_code, 200)

        response = await self.client.post(
            "/api/models/delete",
            json={"model": "test-model:1b"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "deleted")
        self.assertEqual(len(main.app.state.http_client.delete_calls), 1)

        with contextlib.closing(main.get_connection()) as connection:
            row = connection.execute(
                """
                SELECT status FROM model_installations
                WHERE runtime = 'ollama' AND runtime_model_id = ?
                """,
                ("test-model:1b",),
            ).fetchone()

        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "removed")

    async def test_deletion_is_rejected_during_active_download(self):
        model = "busy-model:1b"
        model_registry.create_pull_job(
            job_id="existing-job",
            runtime="ollama",
            model=model,
            status="downloading",
            message="Existing download in progress.",
        )

        response = await self.client.post(
            "/api/models/delete",
            json={"model": model},
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("download is in progress", response.json()["detail"])
        self.assertEqual(main.app.state.http_client.delete_calls, [])

    async def test_deleting_uninstalled_model_returns_404(self):
        response = await self.client.post(
            "/api/models/delete",
            json={"model": "missing-model:1b"},
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(main.app.state.http_client.delete_calls, [])

    async def test_deletion_failure_preserves_installed_status(self):
        sync_response = await self.client.post("/api/registry/sync/ollama")
        self.assertEqual(sync_response.status_code, 200)

        fake_client = main.app.state.http_client
        fake_client.delete_fails = True

        response = await self.client.post(
            "/api/models/delete",
            json={"model": "test-model:1b"},
        )

        self.assertEqual(response.status_code, 502)

        with contextlib.closing(main.get_connection()) as connection:
            row = connection.execute(
                """
                SELECT status FROM model_installations
                WHERE runtime = 'ollama' AND runtime_model_id = ?
                """,
                ("test-model:1b",),
            ).fetchone()

        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "installed")


    async def test_chat_returns_generated_response_and_options(self):
        previous_client = main.app.state.http_client
        previous_runtime = main.app.state.runtime
        fake_client = FakeChatClient()
        main.app.state.http_client = fake_client
        main.app.state.runtime = main.OllamaRuntime(fake_client)

        try:
            response = await self.client.post(
                "/api/chat",
                json={
                    "model": "test-model:1b",
                    "message": "Say hello",
                    "system_prompt": "Be concise",
                    "temperature": 0.4,
                    "max_tokens": 128,
                },
            )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.json()["response"],
                "Hello from the test model",
            )
            self.assertEqual(response.json()["model"], "test-model:1b")
            self.assertTrue(response.json()["done"])

            payload = fake_client.chat_calls[0][1]["json"]
            self.assertEqual(payload["messages"][0]["role"], "system")
            self.assertEqual(
                payload["messages"][0]["content"],
                "Be concise",
            )
            self.assertEqual(payload["options"]["temperature"], 0.4)
            self.assertEqual(payload["options"]["num_predict"], 128)
        finally:
            main.app.state.http_client = previous_client
            main.app.state.runtime = previous_runtime

    async def test_chat_rejects_uninstalled_model(self):
        previous_client = main.app.state.http_client
        previous_runtime = main.app.state.runtime
        fake_client = FakeChatClient()
        main.app.state.http_client = fake_client
        main.app.state.runtime = main.OllamaRuntime(fake_client)

        try:
            response = await self.client.post(
                "/api/chat",
                json={
                    "model": "missing-model:1b",
                    "message": "Hello",
                },
            )

            self.assertEqual(response.status_code, 404)
            self.assertEqual(fake_client.chat_calls, [])
        finally:
            main.app.state.http_client = previous_client
            main.app.state.runtime = previous_runtime

    async def test_chat_rejects_invalid_generation_settings(self):
        invalid_requests = [
            {
                "model": "test-model:1b",
                "message": "Hello",
                "temperature": 2.1,
            },
            {
                "model": "test-model:1b",
                "message": "Hello",
                "max_tokens": 0,
            },
        ]

        for payload in invalid_requests:
            with self.subTest(payload=payload):
                response = await self.client.post(
                    "/api/chat",
                    json=payload,
                )
                self.assertEqual(response.status_code, 422)


    async def test_chat_handles_malformed_runtime_response(self):
        previous_client = main.app.state.http_client
        previous_runtime = main.app.state.runtime
        fake_client = FakeChatClient(chat_data={"message": None})
        main.app.state.http_client = fake_client
        main.app.state.runtime = main.OllamaRuntime(fake_client)

        try:
            response = await self.client.post(
                "/api/chat",
                json={
                    "model": "test-model:1b",
                    "message": "Hello",
                },
            )

            self.assertEqual(response.status_code, 502)
        finally:
            main.app.state.http_client = previous_client
            main.app.state.runtime = previous_runtime


    async def test_chat_multi_turn_preserves_order_and_roles(self):
        previous_client = main.app.state.http_client
        previous_runtime = main.app.state.runtime
        fake_client = FakeChatClient()
        main.app.state.http_client = fake_client
        main.app.state.runtime = main.OllamaRuntime(fake_client)

        try:
            conversation = [
                {"role": "user", "content": "My name is Alice"},
                {"role": "assistant", "content": "Hello Alice!"},
                {"role": "user", "content": "What is my name?"},
            ]
            response = await self.client.post(
                "/api/chat",
                json={
                    "model": "test-model:1b",
                    "messages": conversation,
                    "temperature": 0.5,
                    "max_tokens": 256,
                },
            )

            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data["model"], "test-model:1b")
            self.assertEqual(data["response"], "Hello from the test model")
            self.assertTrue(data["done"])

            payload = fake_client.chat_calls[0][1]["json"]
            self.assertEqual(payload["messages"], conversation)
            self.assertEqual(payload["options"]["temperature"], 0.5)
            self.assertEqual(payload["options"]["num_predict"], 256)
        finally:
            main.app.state.http_client = previous_client
            main.app.state.runtime = previous_runtime

    async def test_chat_multi_turn_with_system_prompt_prepends_system_message(self):
        previous_client = main.app.state.http_client
        previous_runtime = main.app.state.runtime
        fake_client = FakeChatClient()
        main.app.state.http_client = fake_client
        main.app.state.runtime = main.OllamaRuntime(fake_client)

        try:
            response = await self.client.post(
                "/api/chat",
                json={
                    "model": "test-model:1b",
                    "system_prompt": "You are a helpful coding assistant.",
                    "messages": [
                        {"role": "user", "content": "Hello"},
                    ],
                },
            )

            self.assertEqual(response.status_code, 200)
            payload = fake_client.chat_calls[0][1]["json"]
            self.assertEqual(len(payload["messages"]), 2)
            self.assertEqual(
                payload["messages"][0],
                {"role": "system", "content": "You are a helpful coding assistant."},
            )
            self.assertEqual(
                payload["messages"][1],
                {"role": "user", "content": "Hello"},
            )
        finally:
            main.app.state.http_client = previous_client
            main.app.state.runtime = previous_runtime

    async def test_chat_multi_turn_prevents_duplicate_system_prompt(self):
        previous_client = main.app.state.http_client
        previous_runtime = main.app.state.runtime
        fake_client = FakeChatClient()
        main.app.state.http_client = fake_client
        main.app.state.runtime = main.OllamaRuntime(fake_client)

        try:
            response = await self.client.post(
                "/api/chat",
                json={
                    "model": "test-model:1b",
                    "system_prompt": "Updated instruction",
                    "messages": [
                        {"role": "system", "content": "Original instruction"},
                        {"role": "user", "content": "Hello"},
                    ],
                },
            )

            self.assertEqual(response.status_code, 200)
            payload = fake_client.chat_calls[0][1]["json"]
            self.assertEqual(len(payload["messages"]), 2)
            self.assertEqual(
                payload["messages"][0],
                {"role": "system", "content": "Updated instruction"},
            )
            self.assertEqual(
                payload["messages"][1],
                {"role": "user", "content": "Hello"},
            )
        finally:
            main.app.state.http_client = previous_client
            main.app.state.runtime = previous_runtime

    async def test_chat_rejects_ambiguous_request_with_both_message_and_messages(self):
        response = await self.client.post(
            "/api/chat",
            json={
                "model": "test-model:1b",
                "message": "Single message",
                "messages": [{"role": "user", "content": "Multi message"}],
            },
        )
        self.assertEqual(response.status_code, 422)

    async def test_chat_rejects_request_without_message_or_messages(self):
        response = await self.client.post(
            "/api/chat",
            json={"model": "test-model:1b"},
        )
        self.assertEqual(response.status_code, 422)

    async def test_chat_rejects_empty_messages_array(self):
        response = await self.client.post(
            "/api/chat",
            json={"model": "test-model:1b", "messages": []},
        )
        self.assertEqual(response.status_code, 422)

    async def test_chat_rejects_invalid_roles_in_messages(self):
        response = await self.client.post(
            "/api/chat",
            json={
                "model": "test-model:1b",
                "messages": [{"role": "moderator", "content": "Hi"}],
            },
        )
        self.assertEqual(response.status_code, 422)

    async def test_chat_rejects_blank_content_in_messages(self):
        response = await self.client.post(
            "/api/chat",
            json={
                "model": "test-model:1b",
                "messages": [{"role": "user", "content": "    "}],
            },
        )
        self.assertEqual(response.status_code, 422)

    async def test_chat_rejects_excessive_conversation_size(self):
        huge_message = "a" * 100001
        response = await self.client.post(
            "/api/chat",
            json={
                "model": "test-model:1b",
                "messages": [{"role": "user", "content": huge_message}],
            },
        )
        self.assertEqual(response.status_code, 422)


    async def test_chat_stream_delivers_incremental_sse_events(self):
        fake_client = FakeChatClient()
        previous_client = main.app.state.http_client
        previous_runtime = main.app.state.runtime
        main.app.state.http_client = fake_client
        main.app.state.runtime = main.OllamaRuntime(fake_client)

        try:
            response = await self.client.post(
                "/api/chat/stream",
                json={
                    "model": "test-model:1b",
                    "messages": [{"role": "user", "content": "Hello!"}],
                },
            )
            self.assertEqual(response.status_code, 200)
            self.assertIn("text/event-stream", response.headers["content-type"])
            body = response.text
            self.assertIn("event: delta", body)
            self.assertIn("Hello", body)
            self.assertIn("world", body)
            self.assertIn("event: done", body)
            self.assertEqual(len(fake_client.stream_calls), 1)
        finally:
            main.app.state.http_client = previous_client
            main.app.state.runtime = previous_runtime

    async def test_chat_stream_with_legacy_message(self):
        fake_client = FakeChatClient()
        previous_client = main.app.state.http_client
        previous_runtime = main.app.state.runtime
        main.app.state.http_client = fake_client
        main.app.state.runtime = main.OllamaRuntime(fake_client)

        try:
            response = await self.client.post(
                "/api/chat/stream",
                json={
                    "model": "test-model:1b",
                    "message": "Hello legacy!",
                },
            )
            self.assertEqual(response.status_code, 200)
            self.assertIn("text/event-stream", response.headers["content-type"])
            self.assertIn("event: done", response.text)
        finally:
            main.app.state.http_client = previous_client
            main.app.state.runtime = previous_runtime

    async def test_chat_stream_rejects_uninstalled_model(self):
        response = await self.client.post(
            "/api/chat/stream",
            json={
                "model": "non-existent:latest",
                "message": "Hello!",
            },
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "The requested model is not installed in Ollama.")

    async def test_chat_stream_handles_runtime_error_event(self):
        fake_client = FakeChatClient(
            stream_lines=[
                json.dumps({"message": {"role": "assistant", "content": "Start"}, "done": False}),
                json.dumps({"error": "Ollama out of memory"}),
            ]
        )
        previous_client = main.app.state.http_client
        previous_runtime = main.app.state.runtime
        main.app.state.http_client = fake_client
        main.app.state.runtime = main.OllamaRuntime(fake_client)

        try:
            response = await self.client.post(
                "/api/chat/stream",
                json={
                    "model": "test-model:1b",
                    "message": "Crash me",
                },
            )
            self.assertEqual(response.status_code, 200)
            body = response.text
            self.assertIn("event: error", body)
            self.assertIn("Ollama out of memory", body)
        finally:
            main.app.state.http_client = previous_client
            main.app.state.runtime = previous_runtime

    async def test_chat_stream_rejects_invalid_request(self):
        response = await self.client.post(
            "/api/chat/stream",
            json={
                "model": "test-model:1b",
                "message": "Both",
                "messages": [{"role": "user", "content": "Both"}],
            },
        )
        self.assertEqual(response.status_code, 422)


class GenericRegistrySyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from runtimes.base import RuntimeAdapter, RuntimeCapabilities

        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_registry.db"
        self.connections = []

        def isolated_connection(db_path=None):
            target = self.db_path if db_path is None else db_path
            connection = sqlite3.connect(target)
            self.connections.append(connection)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            return connection

        self.registry_connection_patch = patch.object(
            model_registry, "get_connection", isolated_connection
        )
        self.registry_connection_patch.start()

        self.db_path_patch = patch.object(
            model_registry, "DATABASE_PATH", self.db_path
        )
        self.db_path_patch.start()

        model_registry.initialize_registry(self.db_path)

        self.original_runtime = getattr(main.app.state, "runtime", None)
        self.original_http_client = getattr(main.app.state, "http_client", None)
        self.auth_ctx = await setup_isolated_test_auth(main.app)

        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
            headers=self.auth_ctx.headers,
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        teardown_isolated_test_auth(self.auth_ctx, main.app)

        main.app.state.runtime = self.original_runtime
        main.app.state.http_client = self.original_http_client

        for conn in self.connections:
            try:
                conn.close()
            except Exception:
                pass

        self.registry_connection_patch.stop()
        self.db_path_patch.stop()
        self.temp_dir.cleanup()

    async def test_generic_sync_with_ollama_active(self):
        from runtimes.ollama import OllamaRuntime

        ollama_client = FakeOllamaClient()
        main.app.state.runtime = OllamaRuntime(ollama_client)

        resp = await self.client.post("/api/registry/sync")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["runtime"], "ollama")
        self.assertEqual(data["discovered"], 1)
        self.assertEqual(data["models_created"], 1)

    async def test_generic_sync_with_openai_compatible_active(self):
        from runtimes.openai_compatible import OpenAICompatibleRuntime

        class FakeOAClient:
            async def get(self, path, **kwargs):
                return FakeOllamaResponse([{"id": "local-openai-model"}])

        class FakeOAClientWrapped:
            async def get(self, path, **kwargs):
                class Resp:
                    def raise_for_status(self): pass
                    def json(self): return {"object": "list", "data": [{"id": "local-openai-model"}]}
                return Resp()

        main.app.state.runtime = OpenAICompatibleRuntime(FakeOAClientWrapped())

        resp = await self.client.post("/api/registry/sync")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["runtime"], "openai_compatible")
        self.assertEqual(data["discovered"], 1)
        self.assertEqual(data["models_created"], 1)

        with contextlib.closing(main.get_connection()) as conn:
            row = conn.execute(
                "SELECT runtime, runtime_model_id, status FROM model_installations WHERE runtime = 'openai_compatible'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["runtime_model_id"], "local-openai-model")
            self.assertEqual(row["status"], "installed")

    async def test_generic_sync_unsupported_can_list_models_returns_405(self):
        from runtimes.base import RuntimeAdapter, RuntimeCapabilities

        class NoListRuntime(RuntimeAdapter):
            @property
            def runtime_name(self) -> str:
                return "nolist"

            @property
            def capabilities(self) -> RuntimeCapabilities:
                return RuntimeCapabilities(can_list_models=False)

            async def check_connection(self) -> bool:
                return True

            async def list_models(self):
                return []

            async def chat(self, req):
                pass

            async def chat_stream(self, req):
                yield

        main.app.state.runtime = NoListRuntime()

        resp = await self.client.post("/api/registry/sync")
        self.assertEqual(resp.status_code, 405)
        self.assertIn("does not support model listing", resp.json()["detail"])

        with contextlib.closing(main.get_connection()) as conn:
            count = conn.execute("SELECT COUNT(*) FROM model_installations").fetchone()[0]
            self.assertEqual(count, 0)

    async def test_multi_runtime_installation_isolation(self):
        from runtimes.ollama import OllamaRuntime
        from runtimes.openai_compatible import OpenAICompatibleRuntime

        # 1. Sync Ollama
        ollama_client = FakeOllamaClient()
        ollama_client.models = [{"name": "shared-model:1b", "details": {}}]
        main.app.state.runtime = OllamaRuntime(ollama_client)
        resp1 = await self.client.post("/api/registry/sync")
        self.assertEqual(resp1.status_code, 200)

        # 2. Sync OpenAI-compatible with same model identifier
        class FakeWrapped:
            async def get(self, path, **kwargs):
                class Resp:
                    def raise_for_status(self): pass
                    def json(self): return {"object": "list", "data": [{"id": "shared-model:1b"}]}
                return Resp()

        main.app.state.runtime = OpenAICompatibleRuntime(FakeWrapped())
        resp2 = await self.client.post("/api/registry/sync")
        self.assertEqual(resp2.status_code, 200)

        with contextlib.closing(main.get_connection()) as conn:
            installations = conn.execute(
                "SELECT runtime, runtime_model_id, status FROM model_installations ORDER BY runtime"
            ).fetchall()
            self.assertEqual(len(installations), 2)
            self.assertEqual(installations[0]["runtime"], "ollama")
            self.assertEqual(installations[0]["status"], "installed")
            self.assertEqual(installations[1]["runtime"], "openai_compatible")
            self.assertEqual(installations[1]["status"], "installed")

    async def test_generic_sync_external_removal_reconciliation(self):
        from runtimes.openai_compatible import OpenAICompatibleRuntime

        models_state = [{"id": "model-a"}, {"id": "model-b"}]

        class DynamicClient:
            async def get(self, path, **kwargs):
                class Resp:
                    def raise_for_status(self): pass
                    def json(self): return {"object": "list", "data": list(models_state)}
                return Resp()

        main.app.state.runtime = OpenAICompatibleRuntime(DynamicClient())

        # First sync: both installed
        resp1 = await self.client.post("/api/registry/sync")
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(resp1.json()["discovered"], 2)

        # Remove model-b externally
        models_state.pop()

        # Second sync: model-b should become 'removed'
        resp2 = await self.client.post("/api/registry/sync")
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.json()["discovered"], 1)

        with contextlib.closing(main.get_connection()) as conn:
            row_a = conn.execute(
                "SELECT status FROM model_installations WHERE runtime = 'openai_compatible' AND runtime_model_id = 'model-a'"
            ).fetchone()
            row_b = conn.execute(
                "SELECT status FROM model_installations WHERE runtime = 'openai_compatible' AND runtime_model_id = 'model-b'"
            ).fetchone()
            self.assertEqual(row_a["status"], "installed")
            self.assertEqual(row_b["status"], "removed")

    async def test_legacy_sync_ollama_route_behavior(self):
        from runtimes.ollama import OllamaRuntime
        from runtimes.openai_compatible import OpenAICompatibleRuntime

        # With Ollama active -> legacy route works
        main.app.state.runtime = OllamaRuntime(FakeOllamaClient())
        resp1 = await self.client.post("/api/registry/sync/ollama")
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(resp1.json()["runtime"], "ollama")

        # With OpenAI-compatible active -> legacy route returns 400
        class FakeClient:
            async def get(self, path, **kwargs):
                class Resp:
                    def raise_for_status(self): pass
                    def json(self): return {"object": "list", "data": []}
                return Resp()

        main.app.state.runtime = OpenAICompatibleRuntime(FakeClient())
        resp2 = await self.client.post("/api/registry/sync/ollama")
        self.assertEqual(resp2.status_code, 400)
        self.assertIn("Active runtime is 'openai_compatible', not 'ollama'", resp2.json()["detail"])


if __name__ == "__main__":
    unittest.main()






