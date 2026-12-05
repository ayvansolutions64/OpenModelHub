"""
OpenModelHub - Runtime Service (Milestone 107 Phase 107A, Milestone 110 Phase 110B)

Manages runtime client lifecycle, configuration state, connection testing,
and dynamic client reloading without requiring backend process restarts.
Uses centralized runtime adapter registry to construct provider-specific adapters.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import time
from typing import Any
import urllib.parse

import httpx

from config import (
    RuntimeConfig,
    get_config_path,
    get_default_config,
    load_runtime_config,
    save_runtime_config,
    validate_storage_path,
)
from runtimes.base import (
    PullProgressCallback,
    RuntimeAdapter,
    RuntimeCapabilities,
    RuntimeChatChunk,
    RuntimeChatRequest,
    RuntimeChatResult,
    RuntimeConnectionError,
    RuntimeResponseError,
    RuntimeStatusError,
)
from runtimes.registry import (
    create_runtime_adapter,
    is_supported_runtime,
)
from services.endpoint_security import (
    BlockedDestinationError,
    DNSResolver,
    EndpointSecurityError,
    ResolutionError,
    check_destination_safety,
    validate_runtime_destination,
)


class InertBlockedRuntime(RuntimeAdapter):
    """
    Fail-closed inert runtime adapter assigned when stored configuration is blocked.
    Rejects all runtime operations before any network activity.
    """

    def __init__(self, runtime_name: str, diagnostic: str) -> None:
        self._runtime_name = runtime_name
        self._diagnostic = diagnostic

    @property
    def runtime_name(self) -> str:
        return self._runtime_name

    @property
    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities()

    async def check_connection(self) -> bool:
        return False

    async def list_models(self) -> list[dict[str, Any]]:
        raise RuntimeConnectionError(self._diagnostic)

    async def chat(
        self, request: RuntimeChatRequest | dict[str, Any]
    ) -> RuntimeChatResult:
        raise RuntimeConnectionError(self._diagnostic)

    async def chat_stream(
        self, request: RuntimeChatRequest | dict[str, Any]
    ) -> AsyncIterator[RuntimeChatChunk]:
        raise RuntimeConnectionError(self._diagnostic)
        yield  # generator typing hint

    async def pull_model(
        self, model: str, on_progress: PullProgressCallback | None = None
    ) -> None:
        raise RuntimeConnectionError(self._diagnostic)

    async def delete_model(self, model: str) -> None:
        raise RuntimeConnectionError(self._diagnostic)


_test_connection_details: ContextVar[dict[str, str | None] | None] = ContextVar(
    "_test_connection_details",
    default=None,
)


@contextmanager
def capture_test_connection_details() -> Iterator[dict[str, str | None]]:
    """Capture validated destination classification and error_code from a connection test."""
    details: dict[str, str | None] = {}
    token = _test_connection_details.set(details)
    try:
        yield details
    finally:
        _test_connection_details.reset(token)


def _record_test_details(destination_class: str | None, error_code: str | None) -> None:
    details = _test_connection_details.get()
    if details is not None:
        details["destination_class"] = destination_class
        details["error_code"] = error_code


async def _probe_with_client(
    clean_type: str,
    base_url: str,
    connect_timeout: float,
    client: httpx.AsyncClient,
    destination_class: str,
    start_time: float,
) -> tuple[bool, float | None, str | None]:
    try:
        adapter = create_runtime_adapter(clean_type, client)
        connected = await adapter.check_connection()
        elapsed_ms = round((time.perf_counter() - start_time) * 1000, 1)
        if not connected:
            _record_test_details(destination_class, "unhealthy_runtime")
            return False, None, f"{clean_type.capitalize()} endpoint is reachable but reported unhealthy status."
        _record_test_details(destination_class, None)
        return True, elapsed_ms, None
    except httpx.ConnectTimeout:
        _record_test_details(destination_class, "connection_timeout")
        return False, None, f"Connection to {base_url} timed out after {connect_timeout}s."
    except httpx.ConnectError as exc:
        _record_test_details(destination_class, "connection_failed")
        return False, None, f"Could not connect to {base_url}: {exc}"
    except RuntimeStatusError as exc:
        _record_test_details(destination_class, "connection_failed")
        return False, None, str(exc)
    except httpx.HTTPStatusError as exc:
        if 300 <= exc.response.status_code < 400:
            _record_test_details(destination_class, "redirect_disallowed")
            return False, None, f"Runtime returned redirect status {exc.response.status_code}, which is disallowed for security."
        _record_test_details(destination_class, "connection_failed")
        return False, None, f"Runtime returned HTTP error {exc.response.status_code}."
    except RuntimeResponseError:
        _record_test_details(destination_class, "invalid_response")
        return False, None, f"Endpoint responded, but response does not match {clean_type.capitalize()} format."
    except Exception as exc:
        _record_test_details(destination_class, "connection_failed")
        return False, None, f"Connection failed: {exc}"


async def test_runtime_connection(
    runtime_type: str,
    base_url: str,
    connect_timeout: float = 5.0,
    test_client: httpx.AsyncClient | None = None,
    resolver: DNSResolver | None = None,
) -> tuple[bool, float | None, str | None]:
    """
    Test connectivity to a candidate runtime base URL using its registered adapter.

    Returns:
        tuple[bool, float | None, str | None]:
            - connected: True if endpoint responded with 200 OK and valid model data.
            - latency_ms: Round-trip response time in milliseconds if connected.
            - diagnostic: Error message or detail if connection failed.
    """
    clean_type = runtime_type.strip().lower() if isinstance(runtime_type, str) else ""
    if not is_supported_runtime(clean_type):
        _record_test_details(None, "unsupported_runtime")
        return False, None, f"Unsupported runtime type: '{runtime_type}'"

    # Destination security check BEFORE establishing any connection
    try:
        validation = validate_runtime_destination(base_url, resolver=resolver)
    except BlockedDestinationError as exc:
        _record_test_details(None, "blocked_destination")
        return False, None, f"Destination blocked by security policy: {exc}"
    except ResolutionError as exc:
        _record_test_details(None, "resolution_error")
        return False, None, f"Could not resolve host: {exc}"
    except Exception as exc:
        _record_test_details(None, "invalid_destination")
        return False, None, f"Invalid runtime destination: {exc}"

    start_time = time.perf_counter()

    if test_client is not None:
        return await _probe_with_client(
            clean_type=clean_type,
            base_url=base_url,
            connect_timeout=connect_timeout,
            client=test_client,
            destination_class=validation.destination_class,
            start_time=start_time,
        )

    timeout = httpx.Timeout(connect_timeout, connect=connect_timeout)
    async with httpx.AsyncClient(
        base_url=base_url,
        timeout=timeout,
        follow_redirects=False,
    ) as client:
        return await _probe_with_client(
            clean_type=clean_type,
            base_url=base_url,
            connect_timeout=connect_timeout,
            client=client,
            destination_class=validation.destination_class,
            start_time=start_time,
        )


class RuntimeService:
    def __init__(self, config_path: Path | None = None) -> None:
        self._config_path = (
            validate_storage_path(config_path)
            if config_path is not None
            else get_config_path()
        )
        self._lock = asyncio.Lock()
        self._config: RuntimeConfig = get_default_config()
        self._config_source: str = "default"
        self._config_error: str | None = None
        self._destination_class: str | None = None
        self._http_client: httpx.AsyncClient | None = None
        self._runtime: RuntimeAdapter | None = None

    @property
    def is_initialized(self) -> bool:
        return self._http_client is not None and self._runtime is not None

    async def initialize(self, resolver: DNSResolver | None = None) -> None:
        """Asynchronously initialize or refresh configuration and active runtime client."""
        async with self._lock:
            validated_path = validate_storage_path(self._config_path)
            config, source, error = load_runtime_config(validated_path)
            self._config = config
            self._config_source = source
            self._config_error = error
            self._destination_class = None

            # Stored destination security audit
            dest_safe = True
            dest_reason: str | None = None
            validated_class: str | None = None
            try:
                validation = validate_runtime_destination(config.base_url, resolver=resolver)
                validated_class = validation.destination_class
            except BlockedDestinationError as exc:
                dest_safe = False
                dest_reason = str(exc)
            except ResolutionError:
                # Startup tolerates temporarily unresolvable hostnames without marking a fake safe class
                dest_safe = True
                validated_class = None
            except Exception as exc:
                dest_safe = False
                dest_reason = str(exc)

            if not dest_safe:
                self._config_source = "error"
                self._config_error = f"Stored configuration base URL is blocked by security policy: {dest_reason}"
                self._destination_class = None
                # Fail closed: Do NOT connect to blocked destination and do NOT silently redirect to localhost!
                # Assign a truly inert runtime adapter and a disabled HTTP client.
                old_client = self._http_client
                self._http_client = httpx.AsyncClient(
                    base_url="http://127.0.0.1:11434",
                    transport=httpx.MockTransport(
                        lambda req: httpx.Response(
                            503,
                            text=f"Runtime network access blocked: {dest_reason}",
                        )
                    ),
                    follow_redirects=False,
                )
                self._runtime = InertBlockedRuntime(
                    runtime_name=config.runtime_type,
                    diagnostic=self._config_error,
                )
                if old_client is not None:
                    await old_client.aclose()
                return

            self._destination_class = None if source == "error" else validated_class
            await self._async_switch_client(config)

    async def _async_switch_client(self, config: RuntimeConfig) -> None:
        old_client = self._http_client
        timeout = httpx.Timeout(
            config.request_timeout_seconds,
            connect=config.connect_timeout_seconds,
        )
        new_client = httpx.AsyncClient(
            base_url=config.base_url,
            timeout=timeout,
            follow_redirects=False,
        )
        self._http_client = new_client
        self._runtime = create_runtime_adapter(config.runtime_type, new_client, config)

        if old_client is not None:
            await old_client.aclose()

    @property
    def config(self) -> RuntimeConfig:
        return self._config

    @property
    def config_source(self) -> str:
        return self._config_source

    @property
    def config_error(self) -> str | None:
        return self._config_error

    @property
    def destination_class(self) -> str | None:
        return self._destination_class

    def get_runtime(self) -> RuntimeAdapter:
        if self._runtime is None:
            raise RuntimeError(
                "RuntimeService has not been initialized. Ensure application lifespan has started."
            )
        return self._runtime

    def get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            raise RuntimeError(
                "RuntimeService has not been initialized. Ensure application lifespan has started."
            )
        return self._http_client

    async def update_config(
        self,
        new_config: RuntimeConfig,
        resolver: DNSResolver | None = None,
    ) -> None:
        """
        Persist new configuration atomically and switch active runtime client.
        Validates destination security before persisting or switching clients.
        No process restart required.
        """
        async with self._lock:
            validated_path = validate_storage_path(self._config_path)
            validation = validate_runtime_destination(new_config.base_url, resolver=resolver)
            save_runtime_config(new_config, validated_path)
            await self._async_switch_client(new_config)
            self._config = new_config
            self._config_source = "saved"
            self._config_error = None
            self._destination_class = validation.destination_class

    async def test_connection(
        self,
        runtime_type: str,
        base_url: str,
        connect_timeout: float = 5.0,
        resolver: DNSResolver | None = None,
    ) -> tuple[bool, float | None, str | None]:
        """Test candidate runtime connectivity."""
        return await test_runtime_connection(
            runtime_type=runtime_type,
            base_url=base_url,
            connect_timeout=connect_timeout,
            resolver=resolver,
        )

    async def check_connection(self) -> tuple[bool, float | None, str | None]:
        """Check connection to the current active runtime."""
        if self._config_source == "error":
            self._destination_class = None
            return False, None, self._config_error
        with capture_test_connection_details() as details:
            result = await self.test_connection(
                runtime_type=self._config.runtime_type,
                base_url=self._config.base_url,
                connect_timeout=self._config.connect_timeout_seconds,
            )
        if "destination_class" in details:
            self._destination_class = details["destination_class"]
        return result

    async def aclose(self) -> None:
        """Cleanly close active HTTP client on shutdown."""
        async with self._lock:
            if self._http_client is not None:
                await self._http_client.aclose()
                self._http_client = None
                self._runtime = None
