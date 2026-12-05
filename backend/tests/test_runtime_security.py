"""
OpenModelHub - Runtime Endpoint Security & Trust Policy Tests (Milestone 112 Phase 112B/112C)

Comprehensive test suite verifying:
- Hard-blocked destination IP classes (IPv4/IPv6 link-local, cloud metadata, unspecified, broadcast, multicast)
- Permitted destination classes (loopback, RFC1918 private, IPv6 ULA, public routable)
- DNS hostname resolution and evaluation of all returned addresses
- Rejection of mixed (allowed + blocked) DNS answers
- Safe handling of DNS resolution failures
- Port range enforcement (1-65535) and authority syntax validation
- Rejection of whitespace, unclosed/malformed IPv6 brackets, and empty hosts
- Preservation of URL contracts (schemes, credentials, normalization)
- Zero HTTP requests dispatched on blocked Test Connection attempts
- Safe atomic persistence: blocked Save does not mutate config.json or active client
- Zero-redirect enforcement: 301, 302, 307, 308 redirects rejected without following
- Redirect diagnostic consistency across both Ollama and OpenAI-Compatible adapters
- Truly inert fail-closed runtime adapter when stored configuration is blocked
- Runtime status API reporting disconnected error state without network calls
- Clean API-layer exception translation without 500 errors or tracebacks
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx

from auth_test_helpers import setup_isolated_test_auth, teardown_isolated_test_auth
import main
from config import (
    ConfigValidationError,
    RuntimeConfig,
    load_runtime_config,
    normalize_runtime_url,
    save_runtime_config,
)
from runtimes.base import (
    RuntimeChatRequest,
    RuntimeConnectionError,
    RuntimeStatusError,
)
from runtimes.ollama import OllamaRuntime
from runtimes.openai_compatible import OpenAICompatibleRuntime
from services.endpoint_security import (
    BlockedDestinationError,
    DestinationValidationResult,
    ResolutionError,
    check_destination_safety,
    classify_destination,
    is_ip_blocked,
    validate_runtime_destination,
)
from services.runtime_service import (
    RuntimeService,
    test_runtime_connection,
)


class RuntimeEndpointSecurityUnitTests(unittest.TestCase):
    """Unit tests for IP evaluation, classification, and destination validation."""

    # 1. literal metadata IPv4 blocked
    def test_literal_metadata_ipv4_blocked(self):
        blocked, reason = is_ip_blocked(ipaddress.ip_address("169.254.169.254"))
        self.assertTrue(blocked)
        self.assertIn("metadata", reason.lower())

        with self.assertRaises(BlockedDestinationError):
            validate_runtime_destination("http://169.254.169.254")

    # 2. IPv4 link-local blocked
    def test_ipv4_link_local_blocked(self):
        for addr in ("169.254.0.1", "169.254.10.20", "169.254.255.254"):
            blocked, _ = is_ip_blocked(ipaddress.ip_address(addr))
            self.assertTrue(blocked, f"Expected {addr} to be blocked")
            with self.assertRaises(BlockedDestinationError):
                validate_runtime_destination(f"http://{addr}:11434")

    # 3. IPv6 link-local blocked
    def test_ipv6_link_local_blocked(self):
        for addr in ("fe80::1", "fe80::dead:beef"):
            blocked, _ = is_ip_blocked(ipaddress.ip_address(addr))
            self.assertTrue(blocked, f"Expected {addr} to be blocked")
            with self.assertRaises(BlockedDestinationError):
                validate_runtime_destination(f"http://[{addr}]:11434")

    # 4. metadata IPv6 blocked
    def test_metadata_ipv6_blocked(self):
        blocked, reason = is_ip_blocked(ipaddress.ip_address("fd00:ec2::254"))
        self.assertTrue(blocked)
        self.assertIn("metadata", reason.lower())

        with self.assertRaises(BlockedDestinationError):
            validate_runtime_destination("http://[fd00:ec2::254]:1234")

    # 5. unspecified IPv4 blocked
    def test_unspecified_ipv4_blocked(self):
        for addr in ("0.0.0.0", "0.0.0.1", "0.255.255.255"):
            blocked, _ = is_ip_blocked(ipaddress.ip_address(addr))
            self.assertTrue(blocked, f"Expected {addr} to be blocked")
            with self.assertRaises(BlockedDestinationError):
                validate_runtime_destination(f"http://{addr}:8000")

    # 6. unspecified IPv6 blocked
    def test_unspecified_ipv6_blocked(self):
        blocked, _ = is_ip_blocked(ipaddress.ip_address("::"))
        self.assertTrue(blocked)
        with self.assertRaises(BlockedDestinationError):
            validate_runtime_destination("http://[::]:8000")

    # 7. IPv4 multicast blocked
    def test_ipv4_multicast_blocked(self):
        for addr in ("224.0.0.1", "239.255.255.250"):
            blocked, _ = is_ip_blocked(ipaddress.ip_address(addr))
            self.assertTrue(blocked)
            with self.assertRaises(BlockedDestinationError):
                validate_runtime_destination(f"http://{addr}:11434")

    # 8. IPv6 multicast blocked
    def test_ipv6_multicast_blocked(self):
        for addr in ("ff02::1", "ff01::1"):
            blocked, _ = is_ip_blocked(ipaddress.ip_address(addr))
            self.assertTrue(blocked)
            with self.assertRaises(BlockedDestinationError):
                validate_runtime_destination(f"http://[{addr}]:11434")

    # 8b. IPv4 broadcast blocked
    def test_ipv4_broadcast_blocked(self):
        blocked, _ = is_ip_blocked(ipaddress.ip_address("255.255.255.255"))
        self.assertTrue(blocked)
        with self.assertRaises(BlockedDestinationError):
            validate_runtime_destination("http://255.255.255.255:80")

    # 9. loopback allowed
    def test_loopback_allowed(self):
        # Full 127.0.0.0/8 IPv4 loopback range and IPv6 ::1 loopback
        loopback_samples = (
            "http://127.0.0.1:11434",
            "http://127.0.0.2:11434",
            "http://127.1.2.3:11434",
            "http://127.255.255.254:11434",
            "http://[::1]:11434",
        )
        for url in loopback_samples:
            res = validate_runtime_destination(url)
            self.assertEqual(res.destination_class, "local", f"Expected {url} to be classified as local")

        # Mocked localhost DNS resolution
        mock_resolver = lambda host, port: [ipaddress.ip_address("127.0.0.1")]
        res_host = validate_runtime_destination("http://localhost:11434", resolver=mock_resolver)
        self.assertEqual(res_host.destination_class, "local")

        # Explicit contrast: IPv6 :: (unspecified) remains blocked
        blocked_unspec, _ = is_ip_blocked(ipaddress.ip_address("::"))
        self.assertTrue(blocked_unspec)
        with self.assertRaises(BlockedDestinationError):
            validate_runtime_destination("http://[::]:11434")

        # Explicit contrast: IPv6 ::1 (loopback) is permitted
        blocked_loop, _ = is_ip_blocked(ipaddress.ip_address("::1"))
        self.assertFalse(blocked_loop)

    # 10. RFC1918 allowed
    def test_rfc1918_allowed(self):
        samples = (
            ("http://10.0.0.5:11434", "10.0.0.5"),
            ("http://172.16.1.100:1234", "172.16.1.100"),
            ("http://192.168.1.50:11434", "192.168.1.50"),
        )
        for url, ip_str in samples:
            res = validate_runtime_destination(url)
            self.assertEqual(res.destination_class, "private_network")
            self.assertEqual(res.addresses[0], ipaddress.ip_address(ip_str))

    # 11. IPv6 ULA allowed (except metadata)
    def test_ipv6_ula_allowed(self):
        res = validate_runtime_destination("http://[fc00::1]:11434")
        self.assertEqual(res.destination_class, "private_network")

    # 12. public IP allowed
    def test_public_ip_allowed(self):
        res_v4 = validate_runtime_destination("http://93.184.216.34:80")
        self.assertEqual(res_v4.destination_class, "public_remote")
        self.assertFalse(res_v4.is_encrypted)

        res_v6 = validate_runtime_destination("https://[2606:2800:220:1:248:1893:25c8:1946]")
        self.assertEqual(res_v6.destination_class, "public_remote")
        self.assertTrue(res_v6.is_encrypted)

    # 13. hostname resolving to allowed private IP accepted
    def test_hostname_resolving_to_private_ip_accepted(self):
        mock_resolver = lambda host, port: [ipaddress.ip_address("192.168.1.150")]
        res = validate_runtime_destination("http://gpu-box.local:11434", resolver=mock_resolver)
        self.assertEqual(res.destination_class, "private_network")
        self.assertEqual(res.addresses, (ipaddress.ip_address("192.168.1.150"),))

    # 13b. Docker / WSL bridge hostnames
    def test_docker_bridge_hostnames_classified(self):
        mock_resolver = lambda host, port: [ipaddress.ip_address("192.168.65.254")]
        res = validate_runtime_destination("http://host.docker.internal:11434", resolver=mock_resolver)
        self.assertEqual(res.destination_class, "private_network")

    # 14. hostname resolving to allowed public IP accepted
    def test_hostname_resolving_to_public_ip_accepted(self):
        mock_resolver = lambda host, port: [ipaddress.ip_address("93.184.216.34")]
        res = validate_runtime_destination("https://api.openai.com/v1", resolver=mock_resolver)
        self.assertEqual(res.destination_class, "public_remote")
        self.assertTrue(res.is_encrypted)

    # 15. hostname resolving to blocked IP rejected
    def test_hostname_resolving_to_blocked_ip_rejected(self):
        # Resolves to metadata IP
        mock_resolver = lambda host, port: [ipaddress.ip_address("169.254.169.254")]
        with self.assertRaises(BlockedDestinationError) as ctx:
            validate_runtime_destination("http://runtime.example.test", resolver=mock_resolver)
        self.assertIn("169.254.169.254", str(ctx.exception))

        # Resolves to link-local IPv6
        mock_resolver_v6 = lambda host, port: [ipaddress.ip_address("fe80::1")]
        with self.assertRaises(BlockedDestinationError):
            validate_runtime_destination("http://runtime.example.test", resolver=mock_resolver_v6)

    # 16. mixed allowed + blocked DNS answers rejected
    def test_mixed_dns_answers_rejected(self):
        # Mixed: public IP + cloud metadata IP
        mock_resolver = lambda host, port: [
            ipaddress.ip_address("93.184.216.34"),
            ipaddress.ip_address("169.254.169.254"),
        ]
        with self.assertRaises(BlockedDestinationError) as ctx:
            validate_runtime_destination("http://mixed.example.test", resolver=mock_resolver)
        self.assertIn("169.254.169.254", str(ctx.exception))

    # 17. resolution failure handled safely
    def test_resolution_failure_handled_safely(self):
        def failing_resolver(host, port):
            raise ResolutionError(f"Could not resolve hostname '{host}': [Errno 11001] getaddrinfo failed")

        with self.assertRaises(ResolutionError) as ctx:
            validate_runtime_destination("http://unresolvable.invalid.test", resolver=failing_resolver)
        self.assertIn("Could not resolve hostname", str(ctx.exception))

    # 18. embedded credentials remain rejected
    def test_embedded_credentials_remain_rejected(self):
        with self.assertRaises(ConfigValidationError):
            normalize_runtime_url("http://user:secret@127.0.0.1:11434")

    # 19. unsupported schemes remain rejected
    def test_unsupported_schemes_remain_rejected(self):
        for bad_url in ("file:///etc/hosts", "ftp://127.0.0.1:21", "gopher://127.0.0.1:70"):
            with self.assertRaises(ConfigValidationError):
                normalize_runtime_url(bad_url)

    # 19b. literal IP skips DNS resolution
    def test_literal_ip_skips_dns(self):
        def unexpected_resolver(host, port):
            raise AssertionError("DNS resolver should not be invoked for literal IP addresses")

        res_v4 = validate_runtime_destination("http://127.0.0.1:11434", resolver=unexpected_resolver)
        self.assertTrue(res_v4.is_literal_ip)
        self.assertEqual(res_v4.destination_class, "local")

        res_v6 = validate_runtime_destination("http://[::1]:11434", resolver=unexpected_resolver)
        self.assertTrue(res_v6.is_literal_ip)
        self.assertEqual(res_v6.destination_class, "local")

    # 19c. hostname invokes resolver
    def test_hostname_invokes_resolver(self):
        calls = []
        def tracking_resolver(host, port):
            calls.append((host, port))
            return [ipaddress.ip_address("127.0.0.1")]

        res = validate_runtime_destination("http://my-host.local:11434", resolver=tracking_resolver)
        self.assertFalse(res.is_literal_ip)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0], ("my-host.local", 11434))

    # 19d. malformed and out-of-range port rejected
    def test_malformed_and_out_of_range_port_rejected(self):
        # Port 0 (reserved / invalid)
        with self.assertRaises(ConfigValidationError):
            normalize_runtime_url("http://localhost:0")

        # Port > 65535
        with self.assertRaises(ConfigValidationError):
            normalize_runtime_url("http://localhost:65536")

        # Negative port
        with self.assertRaises(ConfigValidationError):
            normalize_runtime_url("http://localhost:-1")

        # Non-numeric port
        with self.assertRaises(ConfigValidationError):
            normalize_runtime_url("http://localhost:abc")

        # Boundary port 65535 is valid
        self.assertEqual(normalize_runtime_url("http://localhost:65535"), "http://localhost:65535")

    # 19e. malformed IPv6 and netloc rejected
    def test_malformed_ipv6_and_netloc_rejected(self):
        # Empty hostname with port
        with self.assertRaises(ConfigValidationError):
            normalize_runtime_url("http://:11434")

        # Unclosed IPv6 bracket
        with self.assertRaises(ConfigValidationError):
            normalize_runtime_url("http://[::1:11434")

        # Double bracket / malformed bracket
        with self.assertRaises(ConfigValidationError):
            normalize_runtime_url("http://[::1]]:11434")

        # Whitespace in hostname
        with self.assertRaises(ConfigValidationError):
            normalize_runtime_url("http://local host:11434")

        # Whitespace after colon in port
        with self.assertRaises(ConfigValidationError):
            normalize_runtime_url("http://localhost: 11434")

    # 19f. redirect behavior consistent across both adapters
    def test_redirect_behavior_consistent_across_both_adapters(self):
        redirect_codes = (301, 302, 307, 308)
        for code in redirect_codes:
            req = httpx.Request("GET", "http://test/status")
            resp = httpx.Response(code, request=req)
            exc = httpx.HTTPStatusError("Redirect", request=req, response=resp)

            # Ollama
            ollama_exc = OllamaRuntime._translate_http_error(exc)
            self.assertIsInstance(ollama_exc, RuntimeStatusError)
            self.assertIn(f"redirect status {code}", str(ollama_exc))
            self.assertIn("disallowed for security", str(ollama_exc))

            # OpenAI-Compatible
            openai_exc = OpenAICompatibleRuntime._translate_http_error(exc)
            self.assertIsInstance(openai_exc, RuntimeStatusError)
            self.assertIn(f"redirect status {code}", str(openai_exc))
            self.assertIn("disallowed for security", str(openai_exc))

    # 19g. legitimate workflow acceptance
    def test_legitimate_workflow_acceptance(self):
        # 1. Localhost Ollama
        res1 = validate_runtime_destination("http://127.0.0.1:11434")
        self.assertEqual(res1.destination_class, "local")

        # 2. Localhost OpenAI-Compatible
        res2 = validate_runtime_destination("http://127.0.0.1:1234")
        self.assertEqual(res2.destination_class, "local")

        # 3. WSL / Private IPv4 runtime
        res3 = validate_runtime_destination("http://172.20.0.5:11434")
        self.assertEqual(res3.destination_class, "private_network")

        # 4. Docker hostname resolving to private IP
        mock_docker = lambda host, port: [ipaddress.ip_address("192.168.65.254")]
        res4 = validate_runtime_destination("http://host.docker.internal:11434", resolver=mock_docker)
        self.assertEqual(res4.destination_class, "private_network")

        # 5. LAN GPU host
        res5 = validate_runtime_destination("http://192.168.1.150:11434")
        self.assertEqual(res5.destination_class, "private_network")

        # 6. IPv6 ULA
        res6 = validate_runtime_destination("http://[fc00::1]:11434")
        self.assertEqual(res6.destination_class, "private_network")

        # 7. Public HTTPS runtime
        mock_public = lambda host, port: [ipaddress.ip_address("93.184.216.34")]
        res7 = validate_runtime_destination("https://api.openai.com/v1", resolver=mock_public)
        self.assertEqual(res7.destination_class, "public_remote")
        self.assertTrue(res7.is_encrypted)


class RuntimeSecurityIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """Integration tests for connection testing, persistence safety, and redirects."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_path = Path(self.temp_dir.name) / "config.json"

    def tearDown(self):
        self.temp_dir.cleanup()

    # 20. blocked Test Connection performs zero HTTP calls
    async def test_blocked_test_connection_performs_zero_http_calls(self):
        mock_client = AsyncMock()
        mock_client.get = AsyncMock()

        blocked_targets = (
            "http://169.254.169.254",
            "http://[fe80::1]:11434",
            "http://0.0.0.0:8000",
            "http://224.0.0.1:8000",
            "http://255.255.255.255",
            "http://[fd00:ec2::254]:1234",
        )

        for target in blocked_targets:
            connected, latency, diag = await test_runtime_connection(
                runtime_type="ollama",
                base_url=target,
                test_client=mock_client,
            )
            self.assertFalse(connected, f"Expected {target} to fail connection test")
            self.assertIsNone(latency)
            self.assertIn("Destination blocked by security policy", diag)
            # Assert zero HTTP calls were made
            mock_client.get.assert_not_called()

        # Test hostname resolving to blocked IP performs zero HTTP calls
        mock_resolver = lambda host, port: [ipaddress.ip_address("169.254.169.254")]
        connected, _, diag = await test_runtime_connection(
            runtime_type="ollama",
            base_url="http://evil.example.test:11434",
            test_client=mock_client,
            resolver=mock_resolver,
        )
        self.assertFalse(connected)
        self.assertIn("Destination blocked by security policy", diag)
        mock_client.get.assert_not_called()

    # 21. blocked Save does not modify persisted config
    async def test_blocked_save_does_not_modify_persisted_config(self):
        service = RuntimeService(config_path=self.config_path)
        await service.initialize()

        # Save an initial valid config
        initial_cfg = RuntimeConfig(base_url="http://127.0.0.1:11434")
        await service.update_config(initial_cfg)
        self.assertTrue(self.config_path.exists())

        # Attempt to save a blocked destination
        bad_cfg = RuntimeConfig(base_url="http://169.254.169.254")
        with self.assertRaises(BlockedDestinationError):
            await service.update_config(bad_cfg)

        # Confirm persisted configuration on disk was NOT modified
        loaded, source, error = load_runtime_config(self.config_path)
        self.assertEqual(source, "saved")
        self.assertEqual(loaded.base_url, "http://127.0.0.1:11434")
        await service.aclose()

    # 22. blocked Save does not switch active runtime
    async def test_blocked_save_does_not_switch_active_runtime(self):
        service = RuntimeService(config_path=self.config_path)
        await service.initialize()

        initial_client = service.get_http_client()
        initial_runtime = service.get_runtime()

        # Attempt to save a hostname resolving to a blocked IP
        mock_resolver = lambda host, port: [ipaddress.ip_address("169.254.169.254")]
        bad_cfg = RuntimeConfig(base_url="http://bad.example.test")

        with self.assertRaises(BlockedDestinationError):
            await service.update_config(bad_cfg, resolver=mock_resolver)

        # Verify active runtime and HTTP client remain completely untouched
        self.assertIs(service.get_http_client(), initial_client)
        self.assertIs(service.get_runtime(), initial_runtime)
        self.assertFalse(initial_client.is_closed)
        self.assertEqual(service.config.base_url, "http://127.0.0.1:11434")
        await service.aclose()

    # 23. redirects are not followed
    async def test_redirects_are_not_followed(self):
        redirect_codes = (301, 302, 307, 308)
        for code in redirect_codes:
            calls: list[httpx.URL] = []

            def redirect_handler(request: httpx.Request) -> httpx.Response:
                calls.append(request.url)
                return httpx.Response(
                    status_code=code,
                    headers={"Location": "http://169.254.169.254/latest/meta-data"},
                    request=request,
                )

            transport = httpx.MockTransport(redirect_handler)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://127.0.0.1:11434",
                follow_redirects=False,
            ) as client:
                connected, latency, diag = await test_runtime_connection(
                    runtime_type="ollama",
                    base_url="http://127.0.0.1:11434",
                    test_client=client,
                )
                self.assertFalse(connected)
                self.assertIn(f"redirect status {code}", diag)
                self.assertIn("disallowed for security", diag)

                # CRITICAL: Verify exactly ONE request was dispatched, and ZERO requests to 169.254.169.254
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0], httpx.URL("http://127.0.0.1:11434/api/tags"))

    # 24. existing stored configuration with blocked destination startup behavior
    async def test_existing_blocked_config_startup_fails_closed_safely(self):
        # Pre-seed config.json with a blocked destination
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump({
                "runtime_type": "ollama",
                "base_url": "http://169.254.169.254",
                "schema_version": 1,
            }, f)

        service = RuntimeService(config_path=self.config_path)
        # Service initialize must NOT raise uncaught exception
        await service.initialize()

        # 1. Stored configuration is preserved (not deleted or silently rewritten)
        with open(self.config_path, "r", encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertEqual(persisted["base_url"], "http://169.254.169.254")

        # 2. Service reports error state with clear diagnostic
        self.assertEqual(service.config_source, "error")
        self.assertIsNotNone(service.config_error)
        self.assertIn("blocked by security policy", service.config_error)

        # 3. Fail closed: Active client is safe inert loopback, NOT connecting to 169.254.169.254
        active_client = service.get_http_client()
        self.assertEqual(str(active_client.base_url), "http://127.0.0.1:11434")

        # 4. Check connection returns error diagnostic without connecting
        conn, _, diag = await service.check_connection()
        self.assertFalse(conn)
        self.assertIn("blocked by security policy", diag)

        await service.aclose()

    # 25. blocked stored config prevents all runtime network operations
    async def test_blocked_stored_config_prevents_all_runtime_network_operations(self):
        # Pre-seed config.json with a blocked destination
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump({
                "runtime_type": "ollama",
                "base_url": "http://169.254.169.254",
                "schema_version": 1,
            }, f)

        service = RuntimeService(config_path=self.config_path)
        await service.initialize()
        runtime = service.get_runtime()

        # All capabilities must be False
        self.assertEqual(runtime.capabilities.to_dict(), {
            "supports_chat": False,
            "supports_chat_stream": False,
            "can_list_models": False,
            "can_pull_models": False,
            "can_delete_models": False,
            "has_byte_progress": False,
        })

        # check_connection fails without network
        self.assertFalse(await runtime.check_connection())

        # list_models fails closed
        with self.assertRaises(RuntimeConnectionError) as ctx:
            await runtime.list_models()
        self.assertIn("blocked by security policy", str(ctx.exception))

        # chat fails closed
        with self.assertRaises(RuntimeConnectionError) as ctx:
            await runtime.chat(RuntimeChatRequest("llama3", [{"role": "user", "content": "hi"}]))
        self.assertIn("blocked by security policy", str(ctx.exception))

        # chat_stream fails closed
        with self.assertRaises(RuntimeConnectionError) as ctx:
            async for _ in runtime.chat_stream(RuntimeChatRequest("llama3", [{"role": "user", "content": "hi"}])):
                pass
        self.assertIn("blocked by security policy", str(ctx.exception))

        # pull_model fails closed
        with self.assertRaises(RuntimeConnectionError) as ctx:
            await runtime.pull_model("llama3")
        self.assertIn("blocked by security policy", str(ctx.exception))

        # delete_model fails closed
        with self.assertRaises(RuntimeConnectionError) as ctx:
            await runtime.delete_model("llama3")
        self.assertIn("blocked by security policy", str(ctx.exception))

        # Direct HTTP client calls are blocked with 503
        client = service.get_http_client()
        resp = await client.get("/api/tags")
        self.assertEqual(resp.status_code, 503)

        await service.aclose()


class RuntimeSecurityAPITests(unittest.IsolatedAsyncioTestCase):
    """API integration tests for /api/runtime/status and /api/settings/runtime with blocked destinations."""

    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_path = Path(self.temp_dir.name) / "config.json"

        self.original_service = getattr(main.app.state, "runtime_service", None)
        self.original_runtime = getattr(main.app.state, "runtime", None)
        self.original_http_client = getattr(main.app.state, "http_client", None)
        self.auth_ctx = await setup_isolated_test_auth(main.app)

    async def asyncTearDown(self):
        teardown_isolated_test_auth(self.auth_ctx, main.app)
        main.app.state.runtime_service = self.original_service
        main.app.state.runtime = self.original_runtime
        main.app.state.http_client = self.original_http_client
        self.temp_dir.cleanup()

    # 26. runtime status exposes safe blocked-config diagnostic
    async def test_runtime_status_exposes_safe_blocked_config_diagnostic(self):
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump({
                "runtime_type": "ollama",
                "base_url": "http://169.254.169.254",
                "schema_version": 1,
            }, f)

        service = RuntimeService(config_path=self.config_path)
        await service.initialize()
        main.app.state.runtime_service = service
        main.app.state.runtime = service.get_runtime()
        main.app.state.http_client = service.get_http_client()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
            headers=self.auth_ctx.headers,
        ) as client:
            resp = await client.get("/api/runtime/status")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data["status"], "disconnected")
            self.assertEqual(data["runtime"], "ollama")
            self.assertEqual(data["model_count"], 0)
            self.assertIn("blocked by security policy", data["message"])
            self.assertEqual(data["capabilities"], {
                "supports_chat": False,
                "supports_chat_stream": False,
                "can_list_models": False,
                "can_pull_models": False,
                "can_delete_models": False,
                "has_byte_progress": False,
            })

        # Confirm inert adapter was assigned without real provider instantiation or network calls
        self.assertEqual(service.get_runtime().__class__.__name__, "InertBlockedRuntime")
        self.assertFalse(await service.get_runtime().check_connection())
        with self.assertRaises(RuntimeConnectionError):
            await service.get_runtime().list_models()

        await service.aclose()

    # 26b. runtime status with openai_compatible preserves identity and inert capabilities
    async def test_runtime_status_openai_compatible_blocked_config_inert_capabilities(self):
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump({
                "runtime_type": "openai_compatible",
                "base_url": "http://169.254.169.254:1234",
                "schema_version": 1,
            }, f)

        service = RuntimeService(config_path=self.config_path)
        await service.initialize()
        main.app.state.runtime_service = service
        main.app.state.runtime = service.get_runtime()
        main.app.state.http_client = service.get_http_client()

        # Confirm inert adapter was assigned, preserving identity without provider instantiation
        self.assertEqual(service.get_runtime().__class__.__name__, "InertBlockedRuntime")
        self.assertEqual(service.get_runtime().runtime_name, "openai_compatible")

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
            headers=self.auth_ctx.headers,
        ) as client:
            resp = await client.get("/api/runtime/status")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data["status"], "disconnected")
            self.assertEqual(data["runtime"], "openai_compatible")
            self.assertEqual(data["model_count"], 0)
            self.assertIn("blocked by security policy", data["message"])
            self.assertEqual(data["capabilities"], {
                "supports_chat": False,
                "supports_chat_stream": False,
                "can_list_models": False,
                "can_pull_models": False,
                "can_delete_models": False,
                "has_byte_progress": False,
            })

        await service.aclose()

    # 27. blocked Test Connection API response
    async def test_blocked_test_connection_api_semantics(self):
        service = RuntimeService(config_path=self.config_path)
        await service.initialize()
        main.app.state.runtime_service = service
        main.app.state.runtime = service.get_runtime()
        main.app.state.http_client = service.get_http_client()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
            headers=self.auth_ctx.headers,
        ) as client:
            # Literal blocked IP
            resp1 = await client.post(
                "/api/settings/runtime/test",
                json={"runtime_type": "ollama", "base_url": "http://169.254.169.254"},
            )
            self.assertEqual(resp1.status_code, 200)
            d1 = resp1.json()
            self.assertFalse(d1["connected"])
            self.assertIn("Destination blocked by security policy", d1["diagnostic"])

            # Redirect target
            with patch("services.runtime_service.test_runtime_connection", new_callable=AsyncMock) as mock_test:
                mock_test.return_value = (False, None, "Runtime returned redirect status 301, which is disallowed for security.")
                resp2 = await client.post(
                    "/api/settings/runtime/test",
                    json={"runtime_type": "ollama", "base_url": "http://127.0.0.1:11434"},
                )
                self.assertEqual(resp2.status_code, 200)
                d2 = resp2.json()
                self.assertFalse(d2["connected"])
                self.assertIn("disallowed for security", d2["diagnostic"])

        await service.aclose()

    # 27b. POST /api/settings/runtime/test permits entire loopback range and IPv6 loopback
    async def test_post_test_runtime_permits_entire_loopback_range_and_ipv6_loopback(self):
        service = RuntimeService(config_path=self.config_path)
        await service.initialize()
        main.app.state.runtime_service = service
        main.app.state.runtime = service.get_runtime()
        main.app.state.http_client = service.get_http_client()

        loopback_candidates = [
            "http://127.0.0.1:11434",
            "http://127.0.0.2:11434",
            "http://127.1.2.3:11434",
            "http://127.255.255.254:11434",
            "http://[::1]:11434",
        ]

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
            headers=self.auth_ctx.headers,
        ) as client:
            # Case A: Mocked probe succeeds
            mock_adapter = MagicMock()
            mock_adapter.check_connection = AsyncMock(return_value=True)
            with patch("services.runtime_service.create_runtime_adapter", return_value=mock_adapter):
                for url in loopback_candidates:
                    resp = await client.post(
                        "/api/settings/runtime/test",
                        json={"runtime_type": "ollama", "base_url": url},
                    )
                    self.assertEqual(resp.status_code, 200)
                    data = resp.json()
                    self.assertTrue(data["connected"], f"Expected {url} to pass destination validation and connect")
                    self.assertIsNone(data["diagnostic"])

            # Case B: Mocked probe reports unhealthy runtime status (fails runtime probe, NOT blocked_destination)
            mock_unhealthy = MagicMock()
            mock_unhealthy.check_connection = AsyncMock(return_value=False)
            with patch("services.runtime_service.create_runtime_adapter", return_value=mock_unhealthy):
                for url in ("http://127.0.0.2:11434", "http://127.1.2.3:11434", "http://[::1]:11434"):
                    resp = await client.post(
                        "/api/settings/runtime/test",
                        json={"runtime_type": "ollama", "base_url": url},
                    )
                    self.assertEqual(resp.status_code, 200)
                    data = resp.json()
                    self.assertFalse(data["connected"])
                    self.assertIn("reported unhealthy status", data["diagnostic"])
                    self.assertNotIn("blocked by security policy", data["diagnostic"].lower())

            # Case C: By contrast, actual blocked destinations fail destination validation and report blocked_destination
            for bad_url in ("http://0.0.0.0:11434", "http://[::]:11434", "http://169.254.169.254:11434"):
                resp = await client.post(
                    "/api/settings/runtime/test",
                    json={"runtime_type": "ollama", "base_url": bad_url},
                )
                self.assertEqual(resp.status_code, 200)
                data = resp.json()
                self.assertFalse(data["connected"])
                self.assertIn("Destination blocked by security policy", data["diagnostic"])

        await service.aclose()

    # 28. blocked Save API response
    async def test_blocked_save_settings_api_semantics(self):
        service = RuntimeService(config_path=self.config_path)
        await service.initialize()
        main.app.state.runtime_service = service
        main.app.state.runtime = service.get_runtime()
        main.app.state.http_client = service.get_http_client()

        initial_runtime = service.get_runtime()
        initial_client = service.get_http_client()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
            headers=self.auth_ctx.headers,
        ) as client:
            resp = await client.put(
                "/api/settings/runtime",
                json={"runtime_type": "ollama", "base_url": "http://169.254.169.254"},
            )
            self.assertEqual(resp.status_code, 502)
            self.assertIn("Destination blocked by security policy", resp.json()["detail"])

            # Verify active runtime and client remain unchanged and open
            self.assertIs(service.get_runtime(), initial_runtime)
            self.assertIs(service.get_http_client(), initial_client)
            self.assertFalse(initial_client.is_closed)
            self.assertFalse(self.config_path.exists())

        await service.aclose()

    # 29. security exceptions translated cleanly by API layer
    async def test_security_exceptions_translated_cleanly_by_api_layer(self):
        service = RuntimeService(config_path=self.config_path)
        await service.initialize()
        main.app.state.runtime_service = service
        main.app.state.runtime = service.get_runtime()
        main.app.state.http_client = service.get_http_client()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
            headers=self.auth_ctx.headers,
        ) as client:
            bad_cases = [
                {"runtime_type": "ollama", "base_url": "http://localhost:0"},
                {"runtime_type": "ollama", "base_url": "http://localhost:65536"},
                {"runtime_type": "ollama", "base_url": "http://:11434"},
                {"runtime_type": "ollama", "base_url": "http://local host:11434"},
            ]
            for bad in bad_cases:
                # Test endpoint returns 422 with structured detail
                resp_test = await client.post("/api/settings/runtime/test", json=bad)
                self.assertEqual(resp_test.status_code, 422, f"Expected 422 for {bad}")
                self.assertIn("detail", resp_test.json())

                # Put endpoint returns 422 with structured detail
                resp_put = await client.put("/api/settings/runtime", json=bad)
                self.assertEqual(resp_put.status_code, 422, f"Expected 422 for {bad}")
                self.assertIn("detail", resp_put.json())

        await service.aclose()

    # 30. Settings GET and PUT expose valid backend-authoritative destination_class values
    async def test_settings_get_and_put_classification_values(self):
        cases = [
            ("http://127.0.0.1:11434", "local"),
            ("http://192.168.1.50:11434", "private_network"),
            ("https://93.184.216.34:443", "public_remote"),
        ]
        for url, expected_class in cases:
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump({"runtime_type": "ollama", "base_url": url, "schema_version": 1}, f)

            service = RuntimeService(config_path=self.config_path)
            await service.initialize()
            main.app.state.runtime_service = service
            main.app.state.runtime = service.get_runtime()
            main.app.state.http_client = service.get_http_client()

            with patch.object(service, "check_connection", new_callable=AsyncMock, return_value=(True, 5.0, None)):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=main.app),
                    base_url="http://127.0.0.1",
                    headers=self.auth_ctx.headers,
                ) as client:
                    resp = await client.get("/api/settings/runtime")
                    self.assertEqual(resp.status_code, 200)
                    data = resp.json()
                    self.assertEqual(data["destination_class"], expected_class)

            await service.aclose()

        # Blocked stored configuration must never receive a safe destination_class
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump({"runtime_type": "ollama", "base_url": "http://169.254.169.254", "schema_version": 1}, f)

        blocked_service = RuntimeService(config_path=self.config_path)
        await blocked_service.initialize()
        main.app.state.runtime_service = blocked_service
        main.app.state.runtime = blocked_service.get_runtime()
        main.app.state.http_client = blocked_service.get_http_client()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
            headers=self.auth_ctx.headers,
        ) as client:
            resp = await client.get("/api/settings/runtime")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data["config_source"], "error")
            self.assertIsNone(data["destination_class"])

        # PUT /api/settings/runtime updates and returns destination_class
        with patch.object(blocked_service, "test_connection", new_callable=AsyncMock, return_value=(True, 11.0, None)):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app),
                base_url="http://127.0.0.1",
                headers=self.auth_ctx.headers,
            ) as client:
                put_resp = await client.put(
                    "/api/settings/runtime",
                    json={"runtime_type": "ollama", "base_url": "http://192.168.1.88:11434"},
                )
                self.assertEqual(put_resp.status_code, 200)
                put_data = put_resp.json()
                self.assertEqual(put_data["destination_class"], "private_network")
                self.assertEqual(put_data["config_source"], "saved")

        await blocked_service.aclose()

    # 31. No redundant DNS lookup on Settings GET
    async def test_no_redundant_dns_lookup_on_settings_get(self):
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump({"runtime_type": "ollama", "base_url": "http://gpu-box.local:11434", "schema_version": 1}, f)

        dns_calls = 0

        def counting_resolver(host: str, port: int) -> list[ipaddress.IPv4Address]:
            nonlocal dns_calls
            dns_calls += 1
            return [ipaddress.ip_address("192.168.1.150")]

        service = RuntimeService(config_path=self.config_path)
        await service.initialize(resolver=counting_resolver)
        self.assertEqual(dns_calls, 1)
        main.app.state.runtime_service = service
        main.app.state.runtime = service.get_runtime()
        main.app.state.http_client = service.get_http_client()

        # When check_connection executes live check, default_dns_resolver is invoked at most once
        # (never duplicated just to compute destination_class)
        mock_adapter = MagicMock()
        mock_adapter.check_connection = AsyncMock(return_value=True)
        with (
            patch("services.endpoint_security.default_dns_resolver", side_effect=counting_resolver) as patched_dns,
            patch("services.runtime_service.create_runtime_adapter", return_value=mock_adapter),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app),
                base_url="http://127.0.0.1",
                headers=self.auth_ctx.headers,
            ) as client:
                resp = await client.get("/api/settings/runtime")
                self.assertEqual(resp.status_code, 200)
                data = resp.json()
                self.assertEqual(data["destination_class"], "private_network")
                self.assertEqual(patched_dns.call_count, 1)

        await service.aclose()

    # 32. Test Connection returns classification and structured error codes cleanly
    async def test_post_test_runtime_classification_and_error_codes(self):
        service = RuntimeService(config_path=self.config_path)
        await service.initialize()
        main.app.state.runtime_service = service
        main.app.state.runtime = service.get_runtime()
        main.app.state.http_client = service.get_http_client()

        mock_adapter = MagicMock()
        mock_adapter.check_connection = AsyncMock(return_value=True)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
            headers=self.auth_ctx.headers,
        ) as client:
            with patch("services.runtime_service.create_runtime_adapter", return_value=mock_adapter):
                r_local = await client.post(
                    "/api/settings/runtime/test",
                    json={"runtime_type": "ollama", "base_url": "http://127.0.0.1:11434"},
                )
                self.assertEqual(r_local.status_code, 200)
                self.assertEqual(r_local.json()["destination_class"], "local")
                self.assertIsNone(r_local.json()["error_code"])

                r_priv = await client.post(
                    "/api/settings/runtime/test",
                    json={"runtime_type": "ollama", "base_url": "http://10.0.0.15:11434"},
                )
                self.assertEqual(r_priv.status_code, 200)
                self.assertEqual(r_priv.json()["destination_class"], "private_network")
                self.assertIsNone(r_priv.json()["error_code"])

                r_pub = await client.post(
                    "/api/settings/runtime/test",
                    json={"runtime_type": "openai_compatible", "base_url": "https://93.184.216.34"},
                )
                self.assertEqual(r_pub.status_code, 200)
                self.assertEqual(r_pub.json()["destination_class"], "public_remote")
                self.assertIsNone(r_pub.json()["error_code"])

            # Blocked destination returns error_code="blocked_destination" and destination_class=None
            r_blocked = await client.post(
                "/api/settings/runtime/test",
                json={"runtime_type": "ollama", "base_url": "http://169.254.169.254"},
            )
            self.assertEqual(r_blocked.status_code, 200)
            d_blocked = r_blocked.json()
            self.assertFalse(d_blocked["connected"])
            self.assertIsNone(d_blocked["destination_class"])
            self.assertEqual(d_blocked["error_code"], "blocked_destination")

            # Resolution error returns error_code="resolution_error" and destination_class=None
            def failing_resolver(host: str, port: int):
                raise ResolutionError(f"Could not resolve hostname '{host}'")

            with patch("services.endpoint_security.default_dns_resolver", side_effect=failing_resolver):
                r_res = await client.post(
                    "/api/settings/runtime/test",
                    json={"runtime_type": "ollama", "base_url": "http://nonexistent.invalid:11434"},
                )
                self.assertEqual(r_res.status_code, 200)
                d_res = r_res.json()
                self.assertFalse(d_res["connected"])
                self.assertIsNone(d_res["destination_class"])
                self.assertEqual(d_res["error_code"], "resolution_error")

        await service.aclose()

    # 33. Concurrent Test Connection requests keep ContextVar details strictly isolated
    async def test_concurrent_test_connection_requests_isolated(self):
        from services.runtime_service import _test_connection_details, capture_test_connection_details

        service = RuntimeService(config_path=self.config_path)
        await service.initialize()
        main.app.state.runtime_service = service
        main.app.state.runtime = service.get_runtime()
        main.app.state.http_client = service.get_http_client()

        slow_entered = asyncio.Event()
        release_slow = asyncio.Event()

        def build_adapter(runtime_type, client, config=None):
            base = str(client.base_url)
            adapter = MagicMock()
            if "93.184.216.34" in base:
                async def slow_check():
                    slow_entered.set()
                    await release_slow.wait()
                    return True
                adapter.check_connection = slow_check
            elif "192.168.1.50" in base:
                adapter.check_connection = AsyncMock(return_value=False)
            else:
                adapter.check_connection = AsyncMock(return_value=True)
            return adapter

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
            headers=self.auth_ctx.headers,
        ) as client:
            with patch("services.runtime_service.create_runtime_adapter", side_effect=build_adapter):
                # Start slow public_remote request first; it pauses mid-flight inside check_connection
                task_pub = asyncio.create_task(
                    client.post(
                        "/api/settings/runtime/test",
                        json={"runtime_type": "openai_compatible", "base_url": "https://93.184.216.34"},
                    )
                )
                await slow_entered.wait()

                # Run blocked, local (healthy), and private_network (unhealthy) concurrently while slow is in-flight
                r_blocked, r_local, r_priv = await asyncio.gather(
                    client.post(
                        "/api/settings/runtime/test",
                        json={"runtime_type": "ollama", "base_url": "http://169.254.169.254"},
                    ),
                    client.post(
                        "/api/settings/runtime/test",
                        json={"runtime_type": "ollama", "base_url": "http://127.0.0.1:11434"},
                    ),
                    client.post(
                        "/api/settings/runtime/test",
                        json={"runtime_type": "ollama", "base_url": "http://192.168.1.50:11434"},
                    ),
                )

                release_slow.set()
                r_pub = await task_pub

        d_pub = r_pub.json()
        d_blocked = r_blocked.json()
        d_local = r_local.json()
        d_priv = r_priv.json()

        self.assertTrue(d_pub["connected"])
        self.assertEqual(d_pub["destination_class"], "public_remote")
        self.assertIsNone(d_pub["error_code"])

        self.assertFalse(d_blocked["connected"])
        self.assertIsNone(d_blocked["destination_class"])
        self.assertEqual(d_blocked["error_code"], "blocked_destination")

        self.assertTrue(d_local["connected"])
        self.assertEqual(d_local["destination_class"], "local")
        self.assertIsNone(d_local["error_code"])

        self.assertFalse(d_priv["connected"])
        self.assertEqual(d_priv["destination_class"], "private_network")
        self.assertEqual(d_priv["error_code"], "unhealthy_runtime")

        # Verify ContextVar is reset cleanly after normal completion and after exceptions
        self.assertIsNone(_test_connection_details.get())
        with self.assertRaises(RuntimeError):
            with capture_test_connection_details() as d:
                d["destination_class"] = "local"
                raise RuntimeError("boom")
        self.assertIsNone(_test_connection_details.get())

        await service.aclose()


if __name__ == "__main__":
    unittest.main()
