"""
OpenModelHub - Unit and Contract Tests for OpenAICompatibleRuntime (Milestone 111 Phase 111B)
"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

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
    RuntimeAdapter,
    RuntimeCapabilities,
    RuntimeCapabilityError,
    RuntimeChatChunk,
    RuntimeChatRequest,
    RuntimeChatResult,
    RuntimeConnectionError,
    RuntimeResponseError,
    RuntimeStatusError,
    RuntimeTimeoutError,
)
from runtimes.openai_compatible import OpenAICompatibleRuntime
from runtimes.registry import (
    create_runtime_adapter,
    get_default_base_url_for_runtime,
    get_runtime_capabilities,
    get_supported_runtime_types,
    is_supported_runtime,
)


class FakeResponse:
    def __init__(self, data: object, status_code: int = 200) -> None:
        self.data = data
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            request = httpx.Request("GET", "http://fake")
            response = httpx.Response(self.status_code, json=self.data if isinstance(self.data, dict) else {}, request=request)
            raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=request, response=response)

    def json(self) -> object:
        if isinstance(self.data, Exception):
            raise self.data
        return self.data


class FakeClient:
    def __init__(self, data: object = None, post_data: object = None, status_code: int = 200) -> None:
        self.data = data if data is not None else {}
        self.post_data = post_data if post_data is not None else {}
        self.status_code = status_code
        self.get_calls: list[tuple[str, dict]] = []
        self.post_calls: list[tuple[str, dict | None, dict]] = []

    async def get(self, path: str, **kwargs) -> FakeResponse:
        self.get_calls.append((path, kwargs))
        return FakeResponse(self.data, status_code=self.status_code)

    async def post(self, path: str, json: dict | None = None, **kwargs) -> FakeResponse:
        self.post_calls.append((path, json, kwargs))
        return FakeResponse(self.post_data, status_code=self.status_code)


class FakeStreamResponse:
    def __init__(self, lines: list[str], status_code: int = 200, error: Exception | None = None) -> None:
        self.lines = lines
        self.status_code = status_code
        self.error = error

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            request = httpx.Request("POST", "http://fake/v1/chat/completions")
            response = httpx.Response(self.status_code, request=request)
            raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=request, response=response)

    async def aiter_lines(self):
        for line in self.lines:
            yield line
        if self.error:
            raise self.error


class FakeStreamContext:
    def __init__(self, response: FakeStreamResponse) -> None:
        self.response = response

    async def __aenter__(self) -> FakeStreamResponse:
        return self.response

    async def __aexit__(self, exc_type, exc, traceback) -> bool:
        return False


class FakeStreamClient:
    def __init__(self, lines: list[str], status_code: int = 200, error: Exception | None = None) -> None:
        self.response = FakeStreamResponse(lines, status_code=status_code, error=error)
        self.stream_calls: list[tuple[str, str, dict]] = []

    def stream(self, method: str, path: str, **kwargs) -> FakeStreamContext:
        self.stream_calls.append((method, path, kwargs))
        return FakeStreamContext(self.response)


class OpenAICompatibleRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def test_runtime_identity_and_capabilities(self):
        runtime = OpenAICompatibleRuntime()

        self.assertIsInstance(runtime, RuntimeAdapter)
        self.assertEqual(runtime.runtime_name, "openai_compatible")

        caps = runtime.capabilities
        self.assertTrue(caps.supports_chat)
        self.assertTrue(caps.supports_chat_stream)
        self.assertTrue(caps.can_list_models)
        self.assertFalse(caps.can_pull_models)
        self.assertFalse(caps.can_delete_models)
        self.assertFalse(caps.has_byte_progress)

    def test_registry_registration(self):
        self.assertIn("openai_compatible", get_supported_runtime_types())
        self.assertTrue(is_supported_runtime("openai_compatible"))
        self.assertTrue(is_supported_runtime("OPENAI_COMPATIBLE"))
        self.assertEqual(
            get_default_base_url_for_runtime("openai_compatible"),
            "http://127.0.0.1:1234",
        )

        caps = get_runtime_capabilities("openai_compatible")
        self.assertTrue(caps.supports_chat)
        self.assertTrue(caps.supports_chat_stream)
        self.assertTrue(caps.can_list_models)
        self.assertFalse(caps.can_pull_models)
        self.assertFalse(caps.can_delete_models)
        self.assertFalse(caps.has_byte_progress)

        adapter = create_runtime_adapter("openai_compatible")
        self.assertIsInstance(adapter, OpenAICompatibleRuntime)
        self.assertEqual(adapter.runtime_name, "openai_compatible")

    async def test_check_connection_healthy(self):
        client = FakeClient(data={"data": []})
        runtime = OpenAICompatibleRuntime(client)

        result = await runtime.check_connection()
        self.assertTrue(result)
        self.assertEqual([c[0] for c in client.get_calls], ["/v1/models"])

    async def test_check_connection_network_error(self):
        class DisconnectedClient:
            async def get(self, path: str, **kwargs):
                request = httpx.Request("GET", "http://fake" + path)
                raise httpx.ConnectError("Connection refused", request=request)

        runtime = OpenAICompatibleRuntime(DisconnectedClient())
        with self.assertRaises(RuntimeConnectionError):
            await runtime.check_connection()

    async def test_check_connection_timeout(self):
        class TimingOutClient:
            async def get(self, path: str, **kwargs):
                request = httpx.Request("GET", "http://fake" + path)
                raise httpx.ConnectTimeout("Timed out connecting", request=request)

        runtime = OpenAICompatibleRuntime(TimingOutClient())
        with self.assertRaises(RuntimeTimeoutError):
            await runtime.check_connection()

    async def test_check_connection_status_error(self):
        client = FakeClient(status_code=503)
        runtime = OpenAICompatibleRuntime(client)

        with self.assertRaises(RuntimeStatusError):
            await runtime.check_connection()

    async def test_list_models_success(self):
        raw_items = [
            {
                "id": "meta-llama-3-8b-instruct",
                "object": "model",
                "created": 1713434800,
                "owned_by": "meta",
            },
            {
                "id": "mistral-7b-instruct-v0.3",
                "object": "model",
                "created": 1716380000,
                "owned_by": "mistralai",
            },
        ]
        client = FakeClient(data={"object": "list", "data": raw_items})
        runtime = OpenAICompatibleRuntime(client)

        models = await runtime.list_models()
        self.assertEqual(len(models), 2)

        m0 = models[0]
        self.assertEqual(m0["name"], "meta-llama-3-8b-instruct")
        self.assertEqual(m0["model"], "meta-llama-3-8b-instruct")
        self.assertEqual(m0["size"], 0)
        self.assertIsNone(m0["digest"])
        self.assertEqual(m0["details"], {})
        self.assertEqual(m0["capabilities"], [])
        self.assertEqual(
            set(m0.keys()),
            {"name", "model", "size", "digest", "details", "capabilities"},
        )
        self.assertNotIn("owned_by", m0)
        self.assertNotIn("created", m0)
        self.assertNotIn("object", m0)

        m1 = models[1]
        self.assertEqual(m1["name"], "mistral-7b-instruct-v0.3")
        self.assertEqual(m1["model"], "mistral-7b-instruct-v0.3")

    async def test_openai_compatible_model_normalization_does_not_leak_provider_fields(self):
        raw_items = [
            {
                "id": "test-model",
                "object": "model",
                "owned_by": "provider",
                "custom_provider_field": "secret-metadata",
            }
        ]
        client = FakeClient(data={"object": "list", "data": raw_items})
        runtime = OpenAICompatibleRuntime(client)

        models = await runtime.list_models()
        self.assertEqual(len(models), 1)
        m = models[0]
        self.assertEqual(m["name"], "test-model")
        self.assertEqual(m["model"], "test-model")
        self.assertEqual(m["size"], 0)
        self.assertIsNone(m["digest"])
        self.assertEqual(m["details"], {})
        self.assertEqual(m["capabilities"], [])
        self.assertNotIn("object", m)
        self.assertNotIn("owned_by", m)
        self.assertNotIn("custom_provider_field", m)
        self.assertEqual(
            set(m.keys()),
            {"name", "model", "size", "digest", "details", "capabilities"},
        )

    def test_base_runtime_model_raw_opaque_on_to_dict(self):
        from runtimes.base import RuntimeModel
        raw_metadata = {"secret_token": "abc", "internal_id": 999}
        model = RuntimeModel(model_id="test-id", name="Test Model", raw=raw_metadata)
        self.assertEqual(model.raw, raw_metadata)
        d = model.to_dict()
        self.assertNotIn("secret_token", d)
        self.assertNotIn("internal_id", d)
        self.assertNotIn("raw", d)
        self.assertEqual(
            set(d.keys()),
            {"name", "model", "size", "digest", "details", "capabilities"},
        )

    async def test_list_models_empty_list(self):
        client = FakeClient(data={"object": "list", "data": []})
        runtime = OpenAICompatibleRuntime(client)

        models = await runtime.list_models()
        self.assertEqual(models, [])

    async def test_list_models_rejects_non_dict_payload(self):
        client = FakeClient(data=["not", "a", "dict"])
        runtime = OpenAICompatibleRuntime(client)

        with self.assertRaisesRegex(RuntimeResponseError, "invalid response"):
            await runtime.list_models()

    async def test_list_models_rejects_missing_or_non_list_data(self):
        client = FakeClient(data={"object": "list", "models": []})
        runtime = OpenAICompatibleRuntime(client)

        with self.assertRaisesRegex(RuntimeResponseError, "invalid model list"):
            await runtime.list_models()

    async def test_list_models_rejects_non_dict_item(self):
        client = FakeClient(data={"data": ["string-entry"]})
        runtime = OpenAICompatibleRuntime(client)

        with self.assertRaisesRegex(RuntimeResponseError, "invalid model entry"):
            await runtime.list_models()

    async def test_list_models_rejects_item_without_id(self):
        client = FakeClient(data={"data": [{"name": "model-without-id"}]})
        runtime = OpenAICompatibleRuntime(client)

        with self.assertRaisesRegex(RuntimeResponseError, "without a valid id"):
            await runtime.list_models()

    async def test_chat_non_streaming_success(self):
        raw_response = {
            "id": "chatcmpl-test-123",
            "object": "chat.completion",
            "created": 1713434800,
            "model": "meta-llama-3-8b-instruct",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "Hello! How can I help you today?",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 9, "total_tokens": 19},
        }
        client = FakeClient(post_data=raw_response)
        runtime = OpenAICompatibleRuntime(client)

        request = RuntimeChatRequest(
            model="meta-llama-3-8b-instruct",
            messages=[{"role": "user", "content": "Hi"}],
            temperature=0.7,
            max_tokens=150,
        )

        result = await runtime.chat(request)
        self.assertIsInstance(result, RuntimeChatResult)
        self.assertEqual(result.content, "Hello! How can I help you today?")
        self.assertTrue(result.done)
        self.assertEqual(result.raw, raw_response)

        self.assertEqual(len(client.post_calls), 1)
        path, payload, _ = client.post_calls[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(payload["model"], "meta-llama-3-8b-instruct")
        self.assertEqual(payload["messages"], [{"role": "user", "content": "Hi"}])
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["temperature"], 0.7)
        self.assertEqual(payload["max_tokens"], 150)

    async def test_chat_dict_request_translation(self):
        client = FakeClient(
            post_data={
                "choices": [
                    {"message": {"content": "response content"}, "finish_reason": "stop"}
                ]
            }
        )
        runtime = OpenAICompatibleRuntime(client)

        result = await runtime.chat(
            {
                "model": "my-model",
                "messages": [{"role": "user", "content": "hello"}],
            }
        )
        self.assertEqual(result.content, "response content")
        self.assertTrue(result.done)

        _, payload, _ = client.post_calls[0]
        self.assertEqual(payload["model"], "my-model")
        self.assertNotIn("temperature", payload)
        self.assertNotIn("max_tokens", payload)

    async def test_chat_error_response_raises(self):
        client = FakeClient(
            post_data={"error": {"message": "Model 'xyz' not loaded", "type": "invalid_request_error"}}
        )
        runtime = OpenAICompatibleRuntime(client)

        with self.assertRaisesRegex(RuntimeResponseError, "Model 'xyz' not loaded"):
            await runtime.chat(
                RuntimeChatRequest(model="xyz", messages=[{"role": "user", "content": "hi"}])
            )

    async def test_chat_empty_or_missing_choices_raises(self):
        client = FakeClient(post_data={"choices": []})
        runtime = OpenAICompatibleRuntime(client)

        with self.assertRaisesRegex(RuntimeResponseError, "invalid or empty choices"):
            await runtime.chat(
                RuntimeChatRequest(model="xyz", messages=[{"role": "user", "content": "hi"}])
            )

    async def test_chat_stream_standard_sse_with_done_deduplication(self):
        lines = [
            'data: {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hello"}, "finish_reason": null}]}',
            'data: {"choices": [{"index": 0, "delta": {"content": " world"}, "finish_reason": null}]}',
            'data: {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}',
            'data: [DONE]',
        ]
        client = FakeStreamClient(lines)
        runtime = OpenAICompatibleRuntime(client)

        chunks: list[RuntimeChatChunk] = []
        async for chunk in runtime.chat_stream(
            RuntimeChatRequest(model="test-model", messages=[{"role": "user", "content": "hi"}])
        ):
            chunks.append(chunk)

        self.assertEqual(len(chunks), 3)
        self.assertEqual(chunks[0].delta, "Hello")
        self.assertFalse(chunks[0].done)

        self.assertEqual(chunks[1].delta, " world")
        self.assertFalse(chunks[1].done)

        self.assertEqual(chunks[2].delta, "")
        self.assertTrue(chunks[2].done)

        # Confirm exactly ONE chunk has done=True
        done_chunks = [c for c in chunks if c.done]
        self.assertEqual(len(done_chunks), 1)

    async def test_chat_stream_finish_reason_with_content_in_same_chunk(self):
        lines = [
            'data: {"choices": [{"index": 0, "delta": {"content": "Direct finished response"}, "finish_reason": "stop"}]}',
            'data: [DONE]',
        ]
        client = FakeStreamClient(lines)
        runtime = OpenAICompatibleRuntime(client)

        chunks: list[RuntimeChatChunk] = []
        async for chunk in runtime.chat_stream(
            RuntimeChatRequest(model="test-model", messages=[{"role": "user", "content": "hi"}])
        ):
            chunks.append(chunk)

        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].delta, "Direct finished response")
        self.assertTrue(chunks[0].done)

    async def test_chat_stream_done_only_termination(self):
        lines = [
            'data: {"choices": [{"index": 0, "delta": {"content": "Content only"}, "finish_reason": null}]}',
            'data: [DONE]',
        ]
        client = FakeStreamClient(lines)
        runtime = OpenAICompatibleRuntime(client)

        chunks: list[RuntimeChatChunk] = []
        async for chunk in runtime.chat_stream(
            RuntimeChatRequest(model="test-model", messages=[{"role": "user", "content": "hi"}])
        ):
            chunks.append(chunk)

        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0].delta, "Content only")
        self.assertFalse(chunks[0].done)

        self.assertEqual(chunks[1].delta, "")
        self.assertTrue(chunks[1].done)

    async def test_chat_stream_finish_reason_termination(self):
        lines = [
            'data: {"choices": [{"index": 0, "delta": {"content": "Hello"}, "finish_reason": null}]}',
            'data: {"choices": [{"index": 0, "delta": {"content": " world"}, "finish_reason": "stop"}]}',
        ]
        client = FakeStreamClient(lines)
        runtime = OpenAICompatibleRuntime(client)

        chunks: list[RuntimeChatChunk] = []
        async for chunk in runtime.chat_stream(
            RuntimeChatRequest(model="test-model", messages=[{"role": "user", "content": "hi"}])
        ):
            chunks.append(chunk)

        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0].delta, "Hello")
        self.assertFalse(chunks[0].done)

        self.assertEqual(chunks[1].delta, " world")
        self.assertTrue(chunks[1].done)

    async def test_chat_stream_finish_reason_followed_by_done_produces_single_done_chunk(self):
        lines = [
            'data: {"choices": [{"index": 0, "delta": {"content": "First"}, "finish_reason": null}]}',
            'data: {"choices": [{"index": 0, "delta": {"content": "Final"}, "finish_reason": "stop"}]}',
            'data: [DONE]',
        ]
        client = FakeStreamClient(lines)
        runtime = OpenAICompatibleRuntime(client)

        chunks: list[RuntimeChatChunk] = []
        async for chunk in runtime.chat_stream(
            RuntimeChatRequest(model="test-model", messages=[{"role": "user", "content": "hi"}])
        ):
            chunks.append(chunk)

        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0].delta, "First")
        self.assertFalse(chunks[0].done)

        self.assertEqual(chunks[1].delta, "Final")
        self.assertTrue(chunks[1].done)

        done_chunks = [c for c in chunks if c.done]
        self.assertEqual(len(done_chunks), 1)

    async def test_chat_stream_eof_after_delta_raises_response_error(self):
        lines = [
            'data: {"choices": [{"index": 0, "delta": {"content": "Premature EOF"}, "finish_reason": null}]}',
        ]
        client = FakeStreamClient(lines)
        runtime = OpenAICompatibleRuntime(client)

        chunks: list[RuntimeChatChunk] = []
        with self.assertRaisesRegex(RuntimeResponseError, "ended before completion"):
            async for chunk in runtime.chat_stream(
                RuntimeChatRequest(model="test-model", messages=[{"role": "user", "content": "hi"}])
            ):
                chunks.append(chunk)

        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].delta, "Premature EOF")
        self.assertFalse(chunks[0].done)

    async def test_chat_stream_eof_without_any_chunks_raises_response_error(self):
        lines: list[str] = []
        client = FakeStreamClient(lines)
        runtime = OpenAICompatibleRuntime(client)

        with self.assertRaisesRegex(RuntimeResponseError, "ended before completion"):
            async for _ in runtime.chat_stream(
                RuntimeChatRequest(model="test-model", messages=[{"role": "user", "content": "hi"}])
            ):
                pass

    async def test_chat_stream_ignores_blank_lines_and_sse_comments(self):
        lines = [
            ': sse keep-alive comment',
            '',
            'data: {"choices": [{"index": 0, "delta": {"content": "Data chunk"}, "finish_reason": null}]}',
            '',
            'data: [DONE]',
        ]
        client = FakeStreamClient(lines)
        runtime = OpenAICompatibleRuntime(client)

        chunks: list[RuntimeChatChunk] = []
        async for chunk in runtime.chat_stream(
            RuntimeChatRequest(model="test-model", messages=[{"role": "user", "content": "hi"}])
        ):
            chunks.append(chunk)

        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0].delta, "Data chunk")
        self.assertFalse(chunks[0].done)
        self.assertTrue(chunks[1].done)

    async def test_chat_stream_malformed_json_raises_response_error(self):
        lines = [
            'data: {malformed json...',
        ]
        client = FakeStreamClient(lines)
        runtime = OpenAICompatibleRuntime(client)

        with self.assertRaises(RuntimeResponseError):
            async for _ in runtime.chat_stream(
                RuntimeChatRequest(model="test-model", messages=[{"role": "user", "content": "hi"}])
            ):
                pass

    async def test_chat_stream_error_payload_raises_response_error(self):
        lines = [
            'data: {"error": {"message": "Token limit exceeded during streaming"}}',
        ]
        client = FakeStreamClient(lines)
        runtime = OpenAICompatibleRuntime(client)

        with self.assertRaisesRegex(RuntimeResponseError, "Token limit exceeded"):
            async for _ in runtime.chat_stream(
                RuntimeChatRequest(model="test-model", messages=[{"role": "user", "content": "hi"}])
            ):
                pass

    async def test_unsupported_pull_model_raises_capability_error(self):
        runtime = OpenAICompatibleRuntime()

        with self.assertRaises(RuntimeCapabilityError) as ctx:
            await runtime.pull_model("test-model")
        self.assertIn("does not support model downloading", str(ctx.exception))
        self.assertIn("openai_compatible", str(ctx.exception))

    async def test_unsupported_delete_model_raises_capability_error(self):
        runtime = OpenAICompatibleRuntime()

        with self.assertRaises(RuntimeCapabilityError) as ctx:
            await runtime.delete_model("test-model")
        self.assertIn("does not support model deletion", str(ctx.exception))
        self.assertIn("openai_compatible", str(ctx.exception))

    def test_custom_config_timeout(self):
        config = RuntimeConfig(
            runtime_type="openai_compatible",
            base_url="http://127.0.0.1:1234",
            connect_timeout_seconds=2.5,
            request_timeout_seconds=42.0,
        )
        runtime = OpenAICompatibleRuntime(config=config)
        timeout = runtime._get_timeout()
        self.assertEqual(timeout.connect, 2.5)
        self.assertEqual(timeout.read, 42.0)

    async def test_uninitialized_client_raises_connection_error(self):
        runtime = OpenAICompatibleRuntime(client=None)

        with self.assertRaises(RuntimeConnectionError):
            await runtime.list_models()

        with self.assertRaises(RuntimeConnectionError):
            await runtime.chat(RuntimeChatRequest(model="test", messages=[]))

        with self.assertRaises(RuntimeConnectionError):
            async for _ in runtime.chat_stream(RuntimeChatRequest(model="test", messages=[])):
                pass


class OpenAICompatibleRouterIntegrationTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_get_models_with_openai_compatible_runtime(self):
        fake_client = FakeClient(
            data={"object": "list", "data": [{"id": "local-llama-3"}]}
        )
        runtime = OpenAICompatibleRuntime(client=fake_client)
        main.app.state.runtime = runtime

        response = await self.client.get("/api/models")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["runtime"], "openai_compatible")
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["models"][0]["model"], "local-llama-3")
        self.assertEqual(data["models"][0]["name"], "local-llama-3")

    async def test_pull_rejected_405_on_openai_compatible_runtime(self):
        fake_client = FakeClient(data={"data": []})
        runtime = OpenAICompatibleRuntime(client=fake_client)
        main.app.state.runtime = runtime

        response = await self.client.post("/api/models/pull", json={"model": "local-llama-3"})
        self.assertEqual(response.status_code, 405)
        self.assertIn("does not support model downloading", response.json()["detail"])

    async def test_delete_rejected_405_on_openai_compatible_runtime(self):
        fake_client = FakeClient(data={"data": []})
        runtime = OpenAICompatibleRuntime(client=fake_client)
        main.app.state.runtime = runtime

        response = await self.client.post("/api/models/delete", json={"model": "local-llama-3"})
        self.assertEqual(response.status_code, 405)
        self.assertIn("does not support model deletion", response.json()["detail"])

    async def test_chat_generation_with_openai_compatible_runtime(self):
        fake_client = FakeClient(
            data={"object": "list", "data": [{"id": "local-llama-3"}]},
            post_data={
                "choices": [
                    {
                        "message": {"content": "Hello from OpenAI-compatible runtime!"},
                        "finish_reason": "stop",
                    }
                ]
            },
        )
        runtime = OpenAICompatibleRuntime(client=fake_client)
        main.app.state.runtime = runtime

        response = await self.client.post(
            "/api/chat",
            json={"model": "local-llama-3", "message": "Hi"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["model"], "local-llama-3")
        self.assertEqual(data["response"], "Hello from OpenAI-compatible runtime!")
        self.assertTrue(data["done"])

    async def test_runtime_status_with_openai_compatible_runtime(self):
        fake_client = FakeClient(
            data={"object": "list", "data": [{"id": "local-llama-3"}]}
        )
        runtime = OpenAICompatibleRuntime(client=fake_client)
        main.app.state.runtime = runtime

        response = await self.client.get("/api/runtime/status")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["runtime"], "openai_compatible")
        self.assertEqual(data["status"], "connected")
        self.assertEqual(data["model_count"], 1)
        self.assertTrue(data["capabilities"]["supports_chat"])
        self.assertTrue(data["capabilities"]["supports_chat_stream"])
        self.assertTrue(data["capabilities"]["can_list_models"])
        self.assertFalse(data["capabilities"]["can_pull_models"])
        self.assertFalse(data["capabilities"]["can_delete_models"])
        self.assertFalse(data["capabilities"]["has_byte_progress"])

    async def test_uninitialized_configured_openai_compatible_status(self):
        main.app.state.runtime = None
        class FakeRuntimeService:
            class FakeConfig:
                runtime_type = "openai_compatible"
            config = FakeConfig()
        main.app.state.runtime_service = FakeRuntimeService()

        response = await self.client.get("/api/runtime/status")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["runtime"], "openai_compatible")
        self.assertEqual(data["status"], "disconnected")
        self.assertTrue(data["capabilities"]["supports_chat"])
        self.assertFalse(data["capabilities"]["can_pull_models"])

    async def test_disconnected_openai_compatible_status_reports_disconnected(self):
        class DisconnectedOAClient:
            async def get(self, path, **kwargs):
                req = httpx.Request("GET", "http://fake" + path)
                raise httpx.ConnectError("Connection refused by OpenAI-compatible server", request=req)

        runtime = OpenAICompatibleRuntime(client=DisconnectedOAClient())
        main.app.state.runtime = runtime

        response = await self.client.get("/api/runtime/status")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["runtime"], "openai_compatible")
        self.assertEqual(data["status"], "disconnected")
        self.assertEqual(data["model_count"], 0)
        self.assertIn("is not reachable or returned an invalid response", data["message"])
        self.assertTrue(data["capabilities"]["supports_chat"])
        self.assertFalse(data["capabilities"]["can_pull_models"])


if __name__ == "__main__":
    unittest.main()
