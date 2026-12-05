import json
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
from config import RuntimeConfig
import conversation_storage as storage
import dependencies
import main
import model_registry
from runtimes.base import (
    PullProgressCallback,
    RuntimeAdapter,
    RuntimeCapabilities,
    RuntimeCapabilityError,
    RuntimeChatChunk,
    RuntimeChatRequest,
    RuntimeChatResult,
    RuntimeConnectionError,
    RuntimeErrorBase,
    RuntimeResponseError,
    RuntimeStatusError,
)
from runtimes.ollama import OllamaRuntime
from runtimes.registry import (
    create_runtime_adapter,
    get_runtime_capabilities,
    get_supported_runtime_types,
    is_supported_runtime,
    register_runtime_factory,
    unregister_runtime_factory,
)
from services.runtime_service import test_runtime_connection


class FakeResponse:
    def __init__(self, data, status_code=200):
        self.data = data
        self.status_code = status_code

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


class FakeClient:
    def __init__(self, data=None, post_data=None):
        self.data = data if data is not None else {}
        self.post_data = post_data if post_data is not None else {}
        self.calls = []
        self.post_calls = []

    async def get(self, path, **kwargs):
        self.calls.append((path, kwargs))
        return FakeResponse(self.data)

    async def post(self, path, json=None, **kwargs):
        self.post_calls.append((path, json))
        return FakeResponse(self.post_data)


class FakeStreamResponse:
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


class FakeStreamContext:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class FakeStreamClient:
    def __init__(self, lines, error=None):
        self.response = FakeStreamResponse(lines, error=error)
        self.calls = []

    def stream(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        return FakeStreamContext(self.response)


class DummyBaseRuntime(RuntimeAdapter):
    @property
    def runtime_name(self) -> str:
        return "dummy"

    async def check_connection(self) -> bool:
        return True

    async def list_models(self) -> list[dict[str, object]]:
        return []

    async def chat(self, request):
        return RuntimeChatResult(content="dummy", done=True)

    async def chat_stream(self, request):
        yield RuntimeChatChunk(delta="", done=True)


class RestrictedMockRuntime(RuntimeAdapter):
    def __init__(
        self,
        capabilities: RuntimeCapabilities,
        name: str = "restricted",
        models: list[dict[str, object]] | None = None,
    ):
        self._capabilities = capabilities
        self._name = name
        self._models = models if models is not None else [{"name": "fake:1b", "model": "fake:1b"}]

    @property
    def runtime_name(self) -> str:
        return self._name

    @property
    def capabilities(self) -> RuntimeCapabilities:
        return self._capabilities

    async def check_connection(self) -> bool:
        return True

    async def list_models(self) -> list[dict[str, object]]:
        return list(self._models)

    async def chat(self, request):
        return RuntimeChatResult(content="ok", done=True)

    async def chat_stream(self, request):
        yield RuntimeChatChunk(delta="ok", done=True)

    async def pull_model(self, model: str, progress_callback: PullProgressCallback | None = None) -> None:
        pass

    async def delete_model(self, model: str) -> None:
        pass


class RuntimeAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_runtime_name_is_ollama(self):
        runtime = OllamaRuntime(FakeClient({"models": []}))

        self.assertIsInstance(runtime, RuntimeAdapter)
        self.assertEqual(runtime.runtime_name, "ollama")

    async def test_check_connection_with_valid_response(self):
        client = FakeClient({"models": []})
        runtime = OllamaRuntime(client)

        self.assertTrue(await runtime.check_connection())
        self.assertEqual([call[0] for call in client.calls], ["/api/tags"])

    async def test_list_models_returns_normalized_models(self):
        raw_models = [
            {
                "name": "test-model:1b",
                "model": "test-model:1b",
                "size": 1024,
                "digest": "sha256:abc123",
                "modified_at": "2026-11-10T00:00:00Z",
                "details": {"format": "gguf", "family": "llama"},
            }
        ]
        client = FakeClient({"models": raw_models})
        runtime = OllamaRuntime(client)

        models = await runtime.list_models()
        self.assertEqual(len(models), 1)
        item = models[0]
        self.assertEqual(item["name"], "test-model:1b")
        self.assertEqual(item["model"], "test-model:1b")
        self.assertEqual(item["size"], 1024)
        self.assertEqual(item["digest"], "sha256:abc123")
        self.assertEqual(item["details"], {"format": "gguf", "family": "llama"})
        self.assertEqual(item["capabilities"], [])
        self.assertEqual(
            set(item.keys()),
            {"name", "model", "size", "digest", "details", "capabilities"},
        )
        self.assertNotIn("raw", item)
        self.assertNotIn("modified_at", item)
        self.assertEqual([call[0] for call in client.calls], ["/api/tags"])

    async def test_ollama_list_models_does_not_leak_arbitrary_provider_fields(self):
        raw_models = [
            {
                "name": "test-model:1b",
                "model": "test-model:1b",
                "size": 1024,
                "digest": "sha256:abc123",
                "modified_at": "2026-11-10T00:00:00Z",
                "details": {"format": "gguf", "family": "llama"},
                "extra_vendor_payload": "secret-value",
                "unknown_field": 12345,
            }
        ]
        client = FakeClient({"models": raw_models})
        runtime = OllamaRuntime(client)

        models = await runtime.list_models()
        self.assertEqual(len(models), 1)
        item = models[0]
        self.assertNotIn("extra_vendor_payload", item)
        self.assertNotIn("unknown_field", item)
        self.assertNotIn("raw", item)
        self.assertNotIn("modified_at", item)
        self.assertEqual(
            set(item.keys()),
            {"name", "model", "size", "digest", "details", "capabilities"},
        )

    async def test_list_models_rejects_non_object_response(self):
        runtime = OllamaRuntime(FakeClient([]))

        with self.assertRaisesRegex(RuntimeResponseError, "invalid response"):
            await runtime.list_models()

    async def test_list_models_rejects_non_list_models(self):
        runtime = OllamaRuntime(FakeClient({"models": "invalid"}))

        with self.assertRaisesRegex(RuntimeResponseError, "invalid model list"):
            await runtime.list_models()

    async def test_list_models_rejects_invalid_model_entry(self):
        runtime = OllamaRuntime(FakeClient({"models": ["invalid"]}))

        with self.assertRaisesRegex(RuntimeResponseError, "invalid model entry"):
            await runtime.list_models()

    async def test_chat_stream_yields_normalized_chunks(self):
        chunks = [
            json.dumps({"message": {"role": "assistant", "content": "Hello"}, "done": False}),
            json.dumps({"message": {"role": "assistant", "content": " world"}, "done": False}),
            json.dumps({"done": True}),
        ]
        client = FakeStreamClient(chunks)
        runtime = OllamaRuntime(client)

        yielded = []
        async for chunk in runtime.chat_stream({"model": "test-model:1b", "messages": []}):
            yielded.append(chunk)

        self.assertEqual(len(yielded), 3)
        self.assertIsInstance(yielded[0], RuntimeChatChunk)
        self.assertEqual(yielded[0].delta, "Hello")
        self.assertFalse(yielded[0].done)
        self.assertIsNotNone(yielded[0].raw)

        self.assertEqual(yielded[1].delta, " world")
        self.assertFalse(yielded[1].done)

        self.assertTrue(yielded[2].done)
        self.assertEqual(yielded[2].delta, "")

        # Verify normalized chunk is not subscriptable (no provider dictionary shims)
        with self.assertRaises(TypeError):
            _ = yielded[0]["message"]
        with self.assertRaises(TypeError):
            _ = yielded[0]["delta"]

    async def test_chat_returns_runtime_chat_result(self):
        post_response = {
            "message": {"role": "assistant", "content": "Hello there!"},
            "done": True,
        }
        client = FakeClient(post_data=post_response)
        runtime = OllamaRuntime(client)

        request = RuntimeChatRequest(
            model="test-model:1b",
            messages=[{"role": "user", "content": "Hi"}],
            temperature=0.7,
            max_tokens=150,
        )
        result = await runtime.chat(request)

        self.assertIsInstance(result, RuntimeChatResult)
        self.assertEqual(result.content, "Hello there!")
        self.assertTrue(result.done)
        self.assertIsNotNone(result.raw)

        # Verify normalized result is not subscriptable (no provider dictionary shims)
        with self.assertRaises(TypeError):
            _ = result["response"]
        with self.assertRaises(TypeError):
            _ = result["content"]

        self.assertEqual(len(client.post_calls), 1)
        path, payload = client.post_calls[0]
        self.assertEqual(path, "/api/chat")
        self.assertEqual(payload["model"], "test-model:1b")
        self.assertEqual(payload["stream"], False)
        self.assertEqual(payload["options"], {"temperature": 0.7, "num_predict": 150})

    async def test_chat_stream_translates_runtime_chat_request(self):
        chunks = [json.dumps({"done": True})]
        client = FakeStreamClient(chunks)
        runtime = OllamaRuntime(client)

        request = RuntimeChatRequest(
            model="test-model:1b",
            messages=[{"role": "user", "content": "Hi"}],
            temperature=0.8,
            max_tokens=256,
        )
        async for _ in runtime.chat_stream(request):
            pass

        self.assertEqual(len(client.calls), 1)
        method, path, kwargs = client.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/api/chat")
        payload = kwargs["json"]
        self.assertEqual(payload["model"], "test-model:1b")
        self.assertEqual(payload["stream"], True)
        self.assertEqual(payload["options"], {"temperature": 0.8, "num_predict": 256})

    async def test_chat_stream_raises_response_error_on_invalid_json(self):
        client = FakeStreamClient(["not valid json"])
        runtime = OllamaRuntime(client)

        with self.assertRaises(RuntimeResponseError):
            async for _ in runtime.chat_stream({"model": "test-model:1b", "messages": []}):
                pass

    async def test_chat_stream_raises_response_error_on_chunk_error(self):
        client = FakeStreamClient([json.dumps({"error": "Model crashed"})])
        runtime = OllamaRuntime(client)

        with self.assertRaisesRegex(RuntimeResponseError, "Model crashed"):
            async for _ in runtime.chat_stream({"model": "test-model:1b", "messages": []}):
                pass

    async def test_chat_stream_translates_connection_error(self):
        client = FakeStreamClient([], error=httpx.ConnectError("Connection refused"))
        runtime = OllamaRuntime(client)

        with self.assertRaises(RuntimeConnectionError):
            async for _ in runtime.chat_stream({"model": "test-model:1b", "messages": []}):
                pass

    async def test_ollama_capabilities_contract(self):
        runtime = OllamaRuntime(FakeClient())
        caps = runtime.capabilities

        self.assertIsInstance(caps, RuntimeCapabilities)
        self.assertTrue(caps.supports_chat)
        self.assertTrue(caps.supports_chat_stream)
        self.assertTrue(caps.can_list_models)
        self.assertTrue(caps.can_pull_models)
        self.assertTrue(caps.can_delete_models)
        self.assertTrue(caps.has_byte_progress)

    async def test_base_adapter_defaults_and_capability_errors(self):
        dummy = DummyBaseRuntime()
        caps = dummy.capabilities

        # Conservative defaults: all operational capabilities default to False
        self.assertFalse(caps.supports_chat)
        self.assertFalse(caps.supports_chat_stream)
        self.assertFalse(caps.can_list_models)
        self.assertFalse(caps.can_pull_models)
        self.assertFalse(caps.can_delete_models)
        self.assertFalse(caps.has_byte_progress)

        self.assertTrue(issubclass(RuntimeCapabilityError, RuntimeErrorBase))
        with self.assertRaises(RuntimeCapabilityError):
            await dummy.pull_model("test")
        with self.assertRaises(RuntimeCapabilityError):
            await dummy.delete_model("test")


class RuntimeRegistryTests(unittest.TestCase):
    def test_registry_supported_types(self):
        types = get_supported_runtime_types()
        self.assertIn("ollama", types)

    def test_is_supported_runtime(self):
        self.assertTrue(is_supported_runtime("ollama"))
        self.assertTrue(is_supported_runtime("OLLAMA"))
        self.assertFalse(is_supported_runtime("unknown_runtime"))
        self.assertFalse(is_supported_runtime(None))

    def test_create_runtime_adapter_ollama(self):
        adapter = create_runtime_adapter("ollama", client=FakeClient())
        self.assertIsInstance(adapter, OllamaRuntime)

    def test_create_runtime_adapter_unknown_raises(self):
        with self.assertRaisesRegex(ValueError, "Unsupported runtime type: 'nonexistent'"):
            create_runtime_adapter("nonexistent")

    def test_register_and_unregister_factory(self):
        register_runtime_factory("test_custom", lambda client=None, config=None, **kw: DummyBaseRuntime())
        self.assertTrue(is_supported_runtime("test_custom"))
        adapter = create_runtime_adapter("test_custom")
        self.assertIsInstance(adapter, DummyBaseRuntime)

        unregister_runtime_factory("test_custom")
        self.assertFalse(is_supported_runtime("test_custom"))

    def test_get_runtime_capabilities_helper(self):
        ollama_caps = get_runtime_capabilities("ollama")
        self.assertTrue(ollama_caps.supports_chat)
        self.assertTrue(ollama_caps.can_pull_models)

        unknown_caps = get_runtime_capabilities("unknown_type")
        self.assertFalse(unknown_caps.supports_chat)
        self.assertFalse(unknown_caps.can_list_models)

        none_caps = get_runtime_capabilities(None)
        self.assertFalse(none_caps.supports_chat)
        self.assertFalse(none_caps.can_list_models)


class RuntimeCapabilityGuardsAndRouterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_registry.db"
        self.conv_db_path = Path(self.temp_dir.name) / "test_conversations.db"
        self.connections: list[sqlite3.Connection] = []

        def isolated_connection(db_path=None):
            target = self.db_path if db_path is None else db_path
            connection = sqlite3.connect(target)
            self.connections.append(connection)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            return connection

        def isolated_conv_conn():
            connection = sqlite3.connect(self.conv_db_path)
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

        self.conv_db_patch = patch.object(
            storage, "DATABASE_PATH", self.conv_db_path
        )
        self.conv_db_patch.start()

        self.conv_provider_patch = patch.object(
            dependencies, "get_conversations_db_provider", lambda: isolated_conv_conn
        )
        self.conv_provider_patch.start()

        main.app.dependency_overrides[dependencies.get_conversations_db_connection] = (
            isolated_conv_conn
        )

        model_registry.initialize_registry(self.db_path)
        storage.initialize_database(self.conv_db_path)

        self.original_runtime = getattr(main.app.state, "runtime", None)
        self.original_runtime_service = getattr(main.app.state, "runtime_service", None)
        self.auth_ctx = await setup_isolated_test_auth(main.app)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
            headers=self.auth_ctx.headers,
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        teardown_isolated_test_auth(self.auth_ctx, main.app)
        main.app.dependency_overrides.clear()
        if self.original_runtime is not None:
            main.app.state.runtime = self.original_runtime
        elif hasattr(main.app.state, "runtime"):
            del main.app.state.runtime

        if self.original_runtime_service is not None:
            main.app.state.runtime_service = self.original_runtime_service
        elif hasattr(main.app.state, "runtime_service"):
            del main.app.state.runtime_service

        for conn in self.connections:
            try:
                conn.close()
            except Exception:
                pass
        self.registry_connection_patch.stop()
        self.db_path_patch.stop()
        self.conv_db_patch.stop()
        self.conv_provider_patch.stop()
        self.temp_dir.cleanup()

    async def test_pull_rejected_405_when_can_pull_models_false_and_no_job_created(self):
        restricted_runtime = RestrictedMockRuntime(
            capabilities=RuntimeCapabilities(can_pull_models=False),
            name="test_runtime",
        )
        main.app.state.runtime = restricted_runtime

        response = await self.client.post("/api/models/pull", json={"model": "test-model:1b"})

        self.assertEqual(response.status_code, 405)
        self.assertIn("does not support model downloading", response.json()["detail"])

        with model_registry.get_connection(self.db_path) as conn:
            row = conn.execute("SELECT COUNT(*) as cnt FROM model_pull_jobs").fetchone()
            self.assertEqual(row["cnt"], 0)

    async def test_delete_rejected_405_when_can_delete_models_false_and_no_db_mutation(self):
        restricted_runtime = RestrictedMockRuntime(
            capabilities=RuntimeCapabilities(can_delete_models=False),
            name="test_runtime",
            models=[{"name": "test-model:1b", "model": "test-model:1b"}],
        )
        main.app.state.runtime = restricted_runtime

        model_registry.sync_runtime_models(
            runtime="test_runtime",
            runtime_models=[{"name": "test-model:1b"}],
            db_path=self.db_path,
        )

        response = await self.client.post("/api/models/delete", json={"model": "test-model:1b"})

        self.assertEqual(response.status_code, 405)
        self.assertIn("does not support model deletion", response.json()["detail"])

        with model_registry.get_connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT status FROM model_installations WHERE runtime = 'test_runtime' AND runtime_model_id = 'test-model:1b'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "installed")

    async def test_chat_rejected_405_when_supports_chat_false(self):
        restricted_runtime = RestrictedMockRuntime(
            capabilities=RuntimeCapabilities(supports_chat=False),
            name="test_runtime",
            models=[{"name": "fake:1b", "model": "fake:1b"}],
        )
        main.app.state.runtime = restricted_runtime

        response = await self.client.post(
            "/api/chat",
            json={"model": "fake:1b", "message": "hello"},
        )
        self.assertEqual(response.status_code, 405)
        self.assertIn("does not support chat generation", response.json()["detail"])

    async def test_chat_stream_rejected_405_when_supports_chat_stream_false_and_no_side_effects(self):
        restricted_runtime = RestrictedMockRuntime(
            capabilities=RuntimeCapabilities(supports_chat_stream=False),
            name="test_runtime",
            models=[{"name": "fake:1b", "model": "fake:1b"}],
        )
        main.app.state.runtime = restricted_runtime

        conn = storage.get_connection(self.conv_db_path)
        self.connections.append(conn)
        conv = storage.create_conversation(conn, model="fake:1b")
        conv_id = conv["id"]

        response = await self.client.post(
            "/api/chat/stream",
            json={
                "model": "fake:1b",
                "message": "hello",
                "conversation_id": conv_id,
                "operation_id": "op_test_guard",
            },
        )
        self.assertEqual(response.status_code, 405)
        self.assertIn("does not support streaming chat", response.json()["detail"])

        row = conn.execute(
            "SELECT * FROM generation_operations WHERE id = 'op_test_guard'"
        ).fetchone()
        self.assertIsNone(row)

    async def test_runtime_status_endpoint_reports_connected_capabilities(self):
        restricted_runtime = RestrictedMockRuntime(
            capabilities=RuntimeCapabilities(
                supports_chat=True,
                supports_chat_stream=False,
                can_list_models=True,
                can_pull_models=False,
                can_delete_models=False,
                has_byte_progress=False,
            ),
            name="test_runtime",
            models=[{"name": "fake:1b", "model": "fake:1b"}],
        )
        main.app.state.runtime = restricted_runtime

        response = await self.client.get("/api/runtime/status")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["runtime"], "test_runtime")
        self.assertEqual(data["status"], "connected")
        self.assertEqual(data["model_count"], 1)
        self.assertEqual(data["capabilities"], restricted_runtime.capabilities.to_dict())

    async def test_offline_ollama_runtime_still_reports_ollama_capabilities(self):
        class DisconnectedClient:
            async def get(self, path, **kwargs):
                raise httpx.ConnectError("Connection refused")

        offline_runtime = OllamaRuntime(client=DisconnectedClient())
        main.app.state.runtime = offline_runtime

        response = await self.client.get("/api/runtime/status")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["runtime"], "ollama")
        self.assertEqual(data["status"], "disconnected")
        self.assertEqual(data["model_count"], 0)
        self.assertIn("Ollama is not reachable", data["message"])
        self.assertEqual(data["capabilities"], offline_runtime.capabilities.to_dict())
        self.assertTrue(data["capabilities"]["supports_chat"])
        self.assertTrue(data["capabilities"]["can_pull_models"])

    async def test_uninitialized_unknown_runtime_reports_conservative_capabilities(self):
        main.app.state.runtime = None
        class FakeRuntimeService:
            class FakeConfig:
                runtime_type = "unknown_mock_runtime"
            config = FakeConfig()
        main.app.state.runtime_service = FakeRuntimeService()

        response = await self.client.get("/api/runtime/status")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["runtime"], "unknown_mock_runtime")
        self.assertEqual(data["status"], "disconnected")
        self.assertEqual(data["model_count"], 0)
        self.assertEqual(data["capabilities"], RuntimeCapabilities().to_dict())
        self.assertFalse(data["capabilities"]["supports_chat"])
        self.assertFalse(data["capabilities"]["can_list_models"])
        self.assertFalse(data["capabilities"]["can_pull_models"])

    async def test_uninitialized_configured_ollama_reports_ollama_capabilities(self):
        main.app.state.runtime = None
        class FakeRuntimeService:
            class FakeConfig:
                runtime_type = "ollama"
            config = FakeConfig()
        main.app.state.runtime_service = FakeRuntimeService()

        response = await self.client.get("/api/runtime/status")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["runtime"], "ollama")
        self.assertEqual(data["status"], "disconnected")
        self.assertTrue(data["capabilities"]["supports_chat"])
        self.assertTrue(data["capabilities"]["can_pull_models"])

    def test_optional_model_metadata_absent_does_not_fail(self):
        result = model_registry.sync_runtime_models(
            runtime="minimal_test",
            runtime_models=[{"name": "minimal:1b"}],
            db_path=self.db_path,
        )
        self.assertEqual(result["discovered"], 1)
        self.assertEqual(result["models_created"], 1)
        with model_registry.get_connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT canonical_name, display_name, model_format FROM models WHERE canonical_name = 'minimal:1b'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["canonical_name"], "minimal:1b")
            self.assertIsNone(row["model_format"])

    async def test_runtime_connection_test_does_not_mutate_active_runtime(self):
        dummy_active = RestrictedMockRuntime(
            capabilities=RuntimeCapabilities(),
            name="active_runtime",
        )
        main.app.state.runtime = dummy_active

        _ = await test_runtime_connection(
            base_url="http://127.0.0.1:11434",
            connect_timeout=0.1,
            runtime_type="ollama",
        )
        self.assertIs(main.app.state.runtime, dummy_active)

    async def test_failed_connection_test_closes_client_deterministically(self):
        success, latency, err = await test_runtime_connection(
            base_url="http://127.0.0.1:9",
            connect_timeout=0.1,
            runtime_type="ollama",
        )
        self.assertFalse(success)
        self.assertIsNone(latency)
        self.assertIsNotNone(err)


if __name__ == "__main__":
    unittest.main()
