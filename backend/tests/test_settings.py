"""
OpenModelHub - Runtime Configuration & Settings API Test Suite (Milestone 107 Phase 107A)

Verifies configuration persistence, atomic write behavior, schema validation,
degraded recovery on malformed files, dynamic client reconfiguration, and
REST API endpoints (GET, POST test, PUT update).
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from isolation_bootstrap import bootstrap_isolated_test_env

bootstrap_isolated_test_env()

import config
from auth_test_helpers import setup_isolated_test_auth, teardown_isolated_test_auth
from config import (
    ConfigValidationError,
    RuntimeConfig,
    load_runtime_config,
    normalize_runtime_url,
    save_runtime_config,
    validate_runtime_config,
)
import main
from services.runtime_service import RuntimeService, test_runtime_connection


class ConfigUnitTests(unittest.TestCase):
    """Unit tests for config.py data structures, validation, and file I/O."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_path = Path(self.temp_dir.name) / "config.json"

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_default_config_when_file_missing(self):
        cfg, source, error = load_runtime_config(self.config_path)
        self.assertEqual(source, "default")
        self.assertIsNone(error)
        self.assertEqual(cfg.runtime_type, "ollama")
        self.assertEqual(cfg.base_url, "http://127.0.0.1:11434")
        self.assertEqual(cfg.connect_timeout_seconds, 5.0)
        self.assertEqual(cfg.request_timeout_seconds, 180.0)

    def test_save_and_load_valid_config(self):
        to_save = RuntimeConfig(
            runtime_type="ollama",
            base_url="http://192.168.1.50:11434",
            connect_timeout_seconds=3.5,
            request_timeout_seconds=90.0,
        )
        save_runtime_config(to_save, self.config_path)
        self.assertTrue(self.config_path.exists())

        loaded, source, error = load_runtime_config(self.config_path)
        self.assertEqual(source, "saved")
        self.assertIsNone(error)
        self.assertEqual(loaded.runtime_type, "ollama")
        self.assertEqual(loaded.base_url, "http://192.168.1.50:11434")
        self.assertEqual(loaded.connect_timeout_seconds, 3.5)
        self.assertEqual(loaded.request_timeout_seconds, 90.0)

    def test_atomic_write_replaces_cleanly(self):
        cfg1 = RuntimeConfig(base_url="http://10.0.0.1:11434")
        save_runtime_config(cfg1, self.config_path)

        cfg2 = RuntimeConfig(base_url="http://10.0.0.2:11434")
        save_runtime_config(cfg2, self.config_path)

        loaded, source, error = load_runtime_config(self.config_path)
        self.assertEqual(source, "saved")
        self.assertEqual(loaded.base_url, "http://10.0.0.2:11434")

        # Verify no orphaned temp files remained
        temp_files = list(self.config_path.parent.glob("config.json.tmp.*"))
        self.assertEqual(len(temp_files), 0)

    def test_invalid_json_does_not_crash_and_reports_error(self):
        # Write corrupted JSON
        with open(self.config_path, "w", encoding="utf-8") as f:
            f.write("{this is not valid json")

        cfg, source, error = load_runtime_config(self.config_path)
        self.assertEqual(source, "error")
        self.assertIsNotNone(error)
        self.assertIn("Malformed configuration file", error)
        # Defaults returned safely in degraded mode
        self.assertEqual(cfg.base_url, "http://127.0.0.1:11434")

        # Confirm corrupted file was NOT silently overwritten
        with open(self.config_path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertEqual(content, "{this is not valid json")

    def test_invalid_schema_does_not_crash(self):
        # Non-dict JSON entity
        with open(self.config_path, "w", encoding="utf-8") as f:
            f.write("[\"not\", \"an\", \"object\"]")

        cfg, source, error = load_runtime_config(self.config_path)
        self.assertEqual(source, "error")
        self.assertIn("must be a JSON object", error)

    def test_url_normalization_and_validation(self):
        # Normalization: strip trailing slash
        self.assertEqual(
            normalize_runtime_url("http://127.0.0.1:11434/"),
            "http://127.0.0.1:11434",
        )
        self.assertEqual(
            normalize_runtime_url("https://remote-gpu.lan:11434/subpath/"),
            "https://remote-gpu.lan:11434/subpath",
        )

        # Blank URL
        with self.assertRaises(ConfigValidationError):
            normalize_runtime_url("   ")

        # Unsupported schemes (SSRF prevention)
        with self.assertRaises(ConfigValidationError):
            normalize_runtime_url("file:///etc/passwd")
        with self.assertRaises(ConfigValidationError):
            normalize_runtime_url("ftp://127.0.0.1:21")
        with self.assertRaises(ConfigValidationError):
            normalize_runtime_url("gopher://host")

        # Credentials rejection
        with self.assertRaises(ConfigValidationError):
            normalize_runtime_url("http://admin:secret@127.0.0.1:11434")

    def test_timeout_and_runtime_type_validation(self):
        # Unsupported runtime type
        with self.assertRaises(ConfigValidationError):
            validate_runtime_config({
                "runtime_type": "unknown_engine",
                "base_url": "http://127.0.0.1:11434",
            })

        # Negative / zero connect timeout
        with self.assertRaises(ConfigValidationError):
            validate_runtime_config({
                "base_url": "http://127.0.0.1:11434",
                "connect_timeout_seconds": -1.0,
            })

        # Excessive request timeout (> 600s)
        with self.assertRaises(ConfigValidationError):
            validate_runtime_config({
                "base_url": "http://127.0.0.1:11434",
                "request_timeout_seconds": 9999.0,
            })


class FakeTagsResponse:
    def __init__(self, status_code=200, is_ollama=True):
        self.status_code = status_code
        self.is_ollama = is_ollama

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("GET", "http://test/api/tags")
            response = httpx.Response(self.status_code, request=request)
            raise httpx.HTTPStatusError("HTTP Error", request=request, response=response)

    def json(self):
        if self.is_ollama:
            return {"models": [{"name": "test-model:1b"}]}
        return {"other": "service"}


class FakeTestClient:
    def __init__(self, status_code=200, is_ollama=True, should_raise=None):
        self.status_code = status_code
        self.is_ollama = is_ollama
        self.should_raise = should_raise

    async def get(self, path, **kwargs):
        if self.should_raise:
            raise self.should_raise
        return FakeTagsResponse(status_code=self.status_code, is_ollama=self.is_ollama)


class SettingsRouterTests(unittest.IsolatedAsyncioTestCase):
    """Integration tests for GET, POST /test, and PUT /runtime settings endpoints."""

    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_path = Path(self.temp_dir.name) / "config.json"

        # Dedicated RuntimeService with isolated config file
        self.service = RuntimeService(config_path=self.config_path)
        await self.service.initialize()

        # Attach isolated service to FastAPI app
        self.original_service = getattr(main.app.state, "runtime_service", None)
        self.original_runtime = getattr(main.app.state, "runtime", None)
        self.original_http_client = getattr(main.app.state, "http_client", None)

        main.app.state.runtime_service = self.service
        main.app.state.runtime = self.service.get_runtime()
        main.app.state.http_client = self.service.get_http_client()
        self.auth_ctx = await setup_isolated_test_auth(main.app)

        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
            headers=self.auth_ctx.headers,
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.service.aclose()
        teardown_isolated_test_auth(self.auth_ctx, main.app)

        main.app.state.runtime_service = self.original_service
        main.app.state.runtime = self.original_runtime
        main.app.state.http_client = self.original_http_client
        self.temp_dir.cleanup()

    async def test_get_settings_default_unreachable(self):
        """GET /api/settings/runtime returns defaults and connected=False when Ollama is offline without crashing."""
        with patch.object(self.service, "check_connection", new_callable=AsyncMock) as mock_check:
            mock_check.return_value = (False, None, "Could not reach Ollama at http://127.0.0.1:11434")

            resp = await self.client.get("/api/settings/runtime")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()

            self.assertEqual(data["runtime_type"], "ollama")
            self.assertEqual(data["base_url"], "http://127.0.0.1:11434")
            self.assertEqual(data["config_source"], "default")
            self.assertFalse(data["connected"])
            self.assertIsNone(data["latency_ms"])
            self.assertIn("Could not reach Ollama", data["diagnostic"])

    async def test_get_settings_connected_success(self):
        """GET /api/settings/runtime reports connected=True and latency when online."""
        with patch.object(self.service, "check_connection", new_callable=AsyncMock) as mock_check:
            mock_check.return_value = (True, 15.4, None)

            resp = await self.client.get("/api/settings/runtime")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()

            self.assertTrue(data["connected"])
            self.assertEqual(data["latency_ms"], 15.4)
            self.assertIsNone(data["diagnostic"])

    async def test_post_test_runtime_endpoint_success(self):
        """POST /api/settings/runtime/test probes endpoint without persisting."""
        with patch.object(self.service, "test_connection", new_callable=AsyncMock) as mock_test:
            mock_test.return_value = (True, 8.2, None)

            payload = {
                "runtime_type": "ollama",
                "base_url": "http://192.168.1.100:11434/",
                "connect_timeout_seconds": 3.0,
            }
            resp = await self.client.post("/api/settings/runtime/test", json=payload)
            self.assertEqual(resp.status_code, 200)
            data = resp.json()

            self.assertTrue(data["connected"])
            self.assertEqual(data["latency_ms"], 8.2)
            self.assertEqual(data["normalized_base_url"], "http://192.168.1.100:11434")

            # Config file must NOT have been created
            self.assertFalse(self.config_path.exists())

    async def test_get_settings_exposes_supported_runtimes_discovery(self):
        """GET /api/settings/runtime exposes backend-authoritative supported_runtimes list."""
        with patch.object(self.service, "check_connection", new_callable=AsyncMock) as mock_check:
            mock_check.return_value = (True, 5.0, None)

            resp = await self.client.get("/api/settings/runtime")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()

            # Confirm existing fields are present and unaltered
            self.assertEqual(data["runtime_type"], "ollama")
            self.assertEqual(data["base_url"], "http://127.0.0.1:11434")
            self.assertTrue(data["connected"])
            self.assertEqual(data["config_source"], "default")

            # Confirm supported_runtimes discovery field
            self.assertIn("supported_runtimes", data)
            runtimes = data["supported_runtimes"]
            self.assertIsInstance(runtimes, list)
            type_map = {r["runtime_type"]: r["default_base_url"] for r in runtimes}
            self.assertIn("ollama", type_map)
            self.assertIn("openai_compatible", type_map)
            self.assertEqual(type_map["ollama"], "http://127.0.0.1:11434")
            self.assertEqual(type_map["openai_compatible"], "http://127.0.0.1:1234")

    async def test_post_test_runtime_openai_compatible_does_not_mutate_active_runtime(self):
        """POST /api/settings/runtime/test with openai_compatible does not mutate active runtime."""
        initial_runtime = main.app.state.runtime
        with patch.object(self.service, "test_connection", new_callable=AsyncMock) as mock_test:
            mock_test.return_value = (True, 12.0, None)

            payload = {
                "runtime_type": "openai_compatible",
                "base_url": "http://127.0.0.1:1234",
                "connect_timeout_seconds": 2.0,
            }
            resp = await self.client.post("/api/settings/runtime/test", json=payload)
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertTrue(data["connected"])
            self.assertEqual(data["normalized_base_url"], "http://127.0.0.1:1234")

            # Active runtime must be unchanged
            self.assertIs(main.app.state.runtime, initial_runtime)
            self.assertFalse(self.config_path.exists())

    async def test_put_settings_switches_to_openai_compatible_and_back_to_ollama(self):
        """PUT /api/settings/runtime switches active adapter to openai_compatible and then back to ollama."""
        from runtimes.openai_compatible import OpenAICompatibleRuntime
        from runtimes.ollama import OllamaRuntime

        with patch.object(self.service, "test_connection", new_callable=AsyncMock) as mock_test:
            mock_test.return_value = (True, 10.0, None)

            # 1. Switch to openai_compatible
            payload = {
                "runtime_type": "openai_compatible",
                "base_url": "http://127.0.0.1:1234",
                "connect_timeout_seconds": 3.0,
                "request_timeout_seconds": 60.0,
            }
            resp = await self.client.put("/api/settings/runtime", json=payload)
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data["runtime_type"], "openai_compatible")
            self.assertEqual(data["base_url"], "http://127.0.0.1:1234")
            self.assertEqual(data["config_source"], "saved")

            self.assertIsInstance(main.app.state.runtime, OpenAICompatibleRuntime)
            self.assertEqual(main.app.state.runtime.runtime_name, "openai_compatible")

            # 2. Switch back to ollama
            payload_ollama = {
                "runtime_type": "ollama",
                "base_url": "http://127.0.0.1:11434",
                "connect_timeout_seconds": 5.0,
                "request_timeout_seconds": 180.0,
            }
            resp2 = await self.client.put("/api/settings/runtime", json=payload_ollama)
            self.assertEqual(resp2.status_code, 200)
            data2 = resp2.json()
            self.assertEqual(data2["runtime_type"], "ollama")
            self.assertEqual(data2["base_url"], "http://127.0.0.1:11434")

            self.assertIsInstance(main.app.state.runtime, OllamaRuntime)
            self.assertEqual(main.app.state.runtime.runtime_name, "ollama")

    async def test_post_test_runtime_endpoint_failure(self):
        """POST /api/settings/runtime/test reports failure details without 5xx error."""
        with patch.object(self.service, "test_connection", new_callable=AsyncMock) as mock_test:
            mock_test.return_value = (False, None, "Connection refused")

            payload = {
                "runtime_type": "ollama",
                "base_url": "http://192.168.1.200:11434",
            }
            resp = await self.client.post("/api/settings/runtime/test", json=payload)
            self.assertEqual(resp.status_code, 200)
            data = resp.json()

            self.assertFalse(data["connected"])
            self.assertIsNone(data["latency_ms"])
            self.assertEqual(data["diagnostic"], "Connection refused")

    async def test_post_test_runtime_rejects_ssrf_and_invalid_schemes(self):
        """POST /api/settings/runtime/test rejects non-HTTP schemes and bad URLs with 422."""
        bad_payloads = [
            {"base_url": "file:///etc/hosts"},
            {"base_url": "ftp://localhost:21"},
            {"base_url": "gopher://bad"},
            {"base_url": "http://user:pass@127.0.0.1:11434"},
            {"runtime_type": "unsupported_type", "base_url": "http://localhost:11434"},
        ]
        for bad in bad_payloads:
            resp = await self.client.post("/api/settings/runtime/test", json=bad)
            self.assertEqual(resp.status_code, 422, f"Expected 422 for {bad}")

    async def test_put_settings_rejects_unsupported_runtime_type(self):
        """PUT /api/settings/runtime rejects unregistered runtime type with 422."""
        payload = {
            "runtime_type": "unsupported_type",
            "base_url": "http://127.0.0.1:11434",
        }
        resp = await self.client.put("/api/settings/runtime", json=payload)
        self.assertEqual(resp.status_code, 422)

    async def test_put_settings_rejected_when_connection_fails(self):
        """PUT /api/settings/runtime rejects unreachable configuration and preserves active state."""
        with patch.object(self.service, "test_connection", new_callable=AsyncMock) as mock_test:
            mock_test.return_value = (False, None, "Host unreachable")

            payload = {
                "runtime_type": "ollama",
                "base_url": "http://192.168.1.99:11434",
            }
            resp = await self.client.put("/api/settings/runtime", json=payload)
            self.assertEqual(resp.status_code, 502)
            self.assertIn("Could not connect to runtime", resp.json()["detail"])

            # Verify existing active config was NOT modified
            self.assertEqual(self.service.config.base_url, "http://127.0.0.1:11434")
            self.assertFalse(self.config_path.exists())

    async def test_put_settings_success_persists_and_switches_active_client(self):
        """PUT /api/settings/runtime persists valid config and reconfigures client dynamically."""
        with patch.object(self.service, "test_connection", new_callable=AsyncMock) as mock_test:
            mock_test.return_value = (True, 12.0, None)

            payload = {
                "runtime_type": "ollama",
                "base_url": "http://192.168.1.50:11434/",
                "connect_timeout_seconds": 4.0,
                "request_timeout_seconds": 120.0,
            }
            resp = await self.client.put("/api/settings/runtime", json=payload)
            self.assertEqual(resp.status_code, 200)
            data = resp.json()

            self.assertEqual(data["base_url"], "http://192.168.1.50:11434")
            self.assertEqual(data["config_source"], "saved")
            self.assertTrue(data["connected"])
            self.assertEqual(data["latency_ms"], 12.0)

            # 1. Verify file was persisted atomically
            self.assertTrue(self.config_path.exists())
            with open(self.config_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(saved["base_url"], "http://192.168.1.50:11434")

            # 2. Verify active service and app.state were updated dynamically
            self.assertEqual(self.service.config.base_url, "http://192.168.1.50:11434")
            self.assertEqual(str(main.app.state.http_client.base_url), "http://192.168.1.50:11434")

            # 3. Subsequent GET reflects saved configuration
            mock_test.return_value = (True, 9.5, None)
            get_resp = await self.client.get("/api/settings/runtime")
            self.assertEqual(get_resp.status_code, 200)
            get_data = get_resp.json()
            self.assertEqual(get_data["config_source"], "saved")
            self.assertEqual(get_data["base_url"], "http://192.168.1.50:11434")


class RuntimeLifecycleTests(unittest.IsolatedAsyncioTestCase):
    """Verifies single-owner lifecycle semantics for RuntimeService and client ownership."""

    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_path = Path(self.temp_dir.name) / "config.json"
        self.original_service = getattr(main.app.state, "runtime_service", None)
        self.original_runtime = getattr(main.app.state, "runtime", None)
        self.original_http_client = getattr(main.app.state, "http_client", None)

    async def asyncTearDown(self):
        main.app.state.runtime_service = self.original_service
        main.app.state.runtime = self.original_runtime
        main.app.state.http_client = self.original_http_client
        self.temp_dir.cleanup()

    def test_module_import_creates_no_network_client(self):
        """1. Importing backend.main creates no active runtime network client."""
        uninit_service = RuntimeService(config_path=self.config_path)
        self.assertFalse(uninit_service.is_initialized)
        with self.assertRaises(RuntimeError) as ctx:
            uninit_service.get_runtime()
        self.assertIn("Ensure application lifespan has started", str(ctx.exception))

        with self.assertRaises(RuntimeError) as ctx:
            uninit_service.get_http_client()
        self.assertIn("Ensure application lifespan has started", str(ctx.exception))

    async def test_lifespan_startup_and_shutdown_lifecycle(self):
        """2 & 3. Lifespan startup creates single client; lifespan shutdown closes it."""
        with patch.dict(
            os.environ,
            {
                "OPENMODELHUB_DATA_DIR": str(self.temp_dir.name),
                "OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR": "1",
            },
        ):
            async with main.lifespan(main.app):
                service = main.app.state.runtime_service
                self.assertIsNotNone(service)
                self.assertTrue(service.is_initialized)
                self.assertIsNotNone(main.app.state.auth_service)
                self.assertTrue(main.app.state.auth_service.is_initialized)

                client = main.app.state.http_client
                self.assertIsInstance(client, httpx.AsyncClient)
                self.assertFalse(client.is_closed)

                runtime = main.app.state.runtime
                self.assertIsNotNone(runtime)
                self.assertIs(runtime._client, client)

            # After lifespan exits
            self.assertTrue(client.is_closed)
            self.assertIsNone(main.app.state.runtime_service)
            self.assertIsNone(main.app.state.http_client)
            self.assertIsNone(main.app.state.runtime)
            self.assertIsNone(main.app.state.auth_service)

    async def test_configuration_update_replaces_and_closes_prior_client(self):
        """4. Configuration update replaces and closes prior client correctly."""
        service = RuntimeService(config_path=self.config_path)
        await service.initialize()
        old_client = service.get_http_client()
        self.assertFalse(old_client.is_closed)

        new_config = RuntimeConfig(
            runtime_type="ollama",
            base_url="http://192.168.1.75:11434",
            connect_timeout_seconds=2.0,
            request_timeout_seconds=60.0,
        )
        await service.update_config(new_config)
        new_client = service.get_http_client()

        self.assertIsNot(new_client, old_client)
        self.assertTrue(old_client.is_closed)
        self.assertFalse(new_client.is_closed)
        await service.aclose()

    async def test_no_stale_runtime_instance_remains_after_update(self):
        """5. No stale runtime instance remains after settings update."""
        service = RuntimeService(config_path=self.config_path)
        await service.initialize()

        new_config = RuntimeConfig(
            runtime_type="ollama",
            base_url="http://10.20.30.40:11434",
            connect_timeout_seconds=1.5,
            request_timeout_seconds=45.0,
        )
        await service.update_config(new_config)
        active_runtime = service.get_runtime()

        self.assertEqual(active_runtime.runtime_name, "ollama")
        self.assertEqual(str(active_runtime._client.base_url), "http://10.20.30.40:11434")
        self.assertEqual(service.config.base_url, "http://10.20.30.40:11434")
        await service.aclose()

    async def test_missing_lifespan_fails_with_503(self):
        """6. Runtime-dependent routes fail with 503 if invoked before lifespan initialization."""
        original_auth = getattr(main.app.state, "auth_service", None)
        main.app.state.auth_service = None
        main.app.state.runtime_service = None
        main.app.state.runtime = None
        main.app.state.http_client = None

        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
        )
        try:
            # Settings route fails with 503
            resp = await client.get("/api/settings/runtime")
            self.assertEqual(resp.status_code, 503)
            self.assertIn("Ensure application lifespan has started", resp.json()["detail"])

            # Models route fails with 503
            resp_m = await client.get("/api/models")
            self.assertEqual(resp_m.status_code, 503)

            # Chat route fails with 503
            resp_c = await client.post("/api/chat", json={"model": "llama3", "message": "hi"})
            self.assertEqual(resp_c.status_code, 503)

            # Verify no production client was silently created
            self.assertIsNone(main.app.state.runtime_service)
            self.assertIsNone(main.app.state.runtime)
            self.assertIsNone(main.app.state.http_client)
        finally:
            await client.aclose()
            main.app.state.auth_service = original_auth

    async def test_settings_api_available_in_initialized_lifecycle(self):
        """7. Settings API remains fully operable in the expected initialized lifecycle."""
        service = RuntimeService(config_path=self.config_path)
        await service.initialize()
        auth_ctx = await setup_isolated_test_auth(main.app)
        main.app.state.runtime_service = service
        main.app.state.runtime = service.get_runtime()
        main.app.state.http_client = service.get_http_client()

        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
            headers=auth_ctx.headers,
        )
        try:
            with patch.object(service, "test_connection", new_callable=AsyncMock) as mock_test:
                mock_test.return_value = (True, 10.0, None)
                resp = await client.get("/api/settings/runtime")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()["runtime_type"], "ollama")
        finally:
            await client.aclose()
            await service.aclose()
            teardown_isolated_test_auth(auth_ctx, main.app)



if __name__ == "__main__":
    unittest.main()
