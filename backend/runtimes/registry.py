"""
OpenModelHub - Runtime Registry and Factory (Milestone 110 Phase 110B)

Provides a centralized, non-reflective registry of supported AI runtime adapters
and factory methods for dynamic instantiation and connection validation.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable
import httpx

from runtimes.base import RuntimeAdapter, RuntimeCapabilities

if TYPE_CHECKING:
    from config import RuntimeConfig

RuntimeFactory = Callable[[httpx.AsyncClient | None, "RuntimeConfig | None"], RuntimeAdapter]


def _create_ollama_runtime(
    client: httpx.AsyncClient | None = None,
    config: RuntimeConfig | None = None,
) -> RuntimeAdapter:
    from runtimes.ollama import OllamaRuntime
    return OllamaRuntime(client)


def _create_openai_compatible_runtime(
    client: httpx.AsyncClient | None = None,
    config: RuntimeConfig | None = None,
) -> RuntimeAdapter:
    from runtimes.openai_compatible import OpenAICompatibleRuntime
    return OpenAICompatibleRuntime(client, config)


RUNTIME_ADAPTER_FACTORIES: dict[str, RuntimeFactory] = {
    "ollama": _create_ollama_runtime,
    "openai_compatible": _create_openai_compatible_runtime,
}

RUNTIME_DEFAULT_BASE_URLS: dict[str, str] = {
    "ollama": "http://127.0.0.1:11434",
    "openai_compatible": "http://127.0.0.1:1234",
}


def register_runtime_factory(
    runtime_type: str,
    factory: RuntimeFactory,
    default_base_url: str | None = None,
) -> None:
    """
    Register a runtime adapter factory.

    NOTE: Production runtime registration is deterministic and immutable during normal
    operation. This function is reserved exclusively for test harnesses and mock fixtures.
    """
    clean_type = runtime_type.strip().lower()
    RUNTIME_ADAPTER_FACTORIES[clean_type] = factory
    if default_base_url is not None:
        RUNTIME_DEFAULT_BASE_URLS[clean_type] = default_base_url


def unregister_runtime_factory(runtime_type: str) -> None:
    """
    Unregister a runtime adapter factory.

    NOTE: Reserved exclusively for test harness cleanup to preserve deterministic state.
    """
    clean_type = runtime_type.strip().lower()
    RUNTIME_ADAPTER_FACTORIES.pop(clean_type, None)
    RUNTIME_DEFAULT_BASE_URLS.pop(clean_type, None)


def get_supported_runtime_types() -> set[str]:
    """Return set of registered runtime type identifiers."""
    return set(RUNTIME_ADAPTER_FACTORIES.keys())


def is_supported_runtime(runtime_type: str | None) -> bool:
    """Return whether a runtime type identifier is registered."""
    return (
        isinstance(runtime_type, str)
        and runtime_type.strip().lower() in RUNTIME_ADAPTER_FACTORIES
    )


def get_default_base_url_for_runtime(runtime_type: str) -> str:
    """Return default base URL for a registered runtime type."""
    clean_type = runtime_type.strip().lower() if isinstance(runtime_type, str) else ""
    return RUNTIME_DEFAULT_BASE_URLS.get(clean_type, "http://127.0.0.1:11434")


def get_supported_runtimes_discovery() -> list[dict[str, str]]:
    """
    Return deterministic list of supported runtime descriptors for discovery.

    Each item contains canonical runtime_type and its default_base_url.
    Source of truth is RUNTIME_ADAPTER_FACTORIES and RUNTIME_DEFAULT_BASE_URLS.
    """
    types = sorted(RUNTIME_ADAPTER_FACTORIES.keys())
    if "ollama" in types:
        types.remove("ollama")
        types.insert(0, "ollama")
    return [
        {
            "runtime_type": rt,
            "default_base_url": get_default_base_url_for_runtime(rt),
        }
        for rt in types
    ]


def get_runtime_capabilities(runtime_type: str | None) -> RuntimeCapabilities:
    """
    Return declared capabilities for a supported runtime, or conservative defaults if unknown.

    Enables status endpoints to reflect configured runtime capabilities even when the
    active adapter is uninitialized or temporarily offline.
    """
    if not runtime_type or not is_supported_runtime(runtime_type):
        return RuntimeCapabilities()
    try:
        adapter = create_runtime_adapter(runtime_type)
        return adapter.capabilities
    except Exception:
        return RuntimeCapabilities()


def create_runtime_adapter(
    runtime_type: str,
    client: httpx.AsyncClient | None = None,
    config: RuntimeConfig | None = None,
) -> RuntimeAdapter:
    """Construct an active runtime adapter instance for the specified runtime type."""
    clean_type = runtime_type.strip().lower() if isinstance(runtime_type, str) else ""
    factory = RUNTIME_ADAPTER_FACTORIES.get(clean_type)
    if factory is None:
        supported = ", ".join(sorted(f"'{r}'" for r in RUNTIME_ADAPTER_FACTORIES))
        raise ValueError(
            f"Unsupported runtime type: '{runtime_type}'. Supported runtimes: {supported}."
        )
    return factory(client, config)
