from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any


PullProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True)
class RuntimeCapabilities:
    """Immutable capability declarations for an AI runtime adapter."""

    supports_chat: bool = False
    supports_chat_stream: bool = False
    can_list_models: bool = False
    can_pull_models: bool = False
    can_delete_models: bool = False
    has_byte_progress: bool = False

    def to_dict(self) -> dict[str, bool]:
        return {
            "supports_chat": self.supports_chat,
            "supports_chat_stream": self.supports_chat_stream,
            "can_list_models": self.can_list_models,
            "can_pull_models": self.can_pull_models,
            "can_delete_models": self.can_delete_models,
            "has_byte_progress": self.has_byte_progress,
        }


@dataclass(frozen=True)
class RuntimeModel:
    """
    Normalized model structure discovered from a runtime.

    Fields other than model_id are optional to allow multiple AI runtimes to
    expose models without requiring Ollama-specific properties.
    The 'raw' field contains opaque provider metadata for internal adapter/debugging
    purposes and is not part of the generic public contract.
    """

    model_id: str
    name: str | None = None
    size: int | None = None
    digest: str | None = None
    format: str | None = None
    family: str | None = None
    parameter_size: str | None = None
    quantization: str | None = None
    capabilities: list[str] | None = None
    raw: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        display_name = self.name or self.model_id
        details: dict[str, Any] = {}
        if self.format is not None:
            details["format"] = self.format
        if self.family is not None:
            details["family"] = self.family
        if self.parameter_size is not None:
            details["parameter_size"] = self.parameter_size
        if self.quantization is not None:
            details["quantization_level"] = self.quantization

        return {
            "name": display_name,
            "model": self.model_id,
            "size": self.size if self.size is not None else 0,
            "digest": self.digest,
            "details": details,
            "capabilities": self.capabilities or [],
        }


@dataclass(frozen=True)
class RuntimeChatRequest:
    """Normalized chat request payload passed to runtime adapters."""

    model: str
    messages: list[dict[str, str]]
    temperature: float | None = None
    max_tokens: int | None = None


@dataclass(frozen=True)
class RuntimeChatResult:
    """
    Normalized completion result returned from non-streaming chat.

    The 'raw' field contains opaque provider metadata for internal adapter/debugging
    purposes and should not be inspected by generic routers.
    """

    content: str
    done: bool = True
    raw: dict[str, Any] | None = None


@dataclass(frozen=True)
class RuntimeChatChunk:
    """
    Normalized stream event chunk yielded from chat_stream.

    The 'raw' field contains opaque provider metadata for internal adapter/debugging
    purposes and should not be inspected by generic routers.
    """

    delta: str = ""
    done: bool = False
    raw: dict[str, Any] | None = None


class RuntimeErrorBase(Exception):
    """Base exception for runtime-independent failures."""


class RuntimeConnectionError(RuntimeErrorBase):
    """The runtime could not be reached or rejected an operation."""


class RuntimeTimeoutError(RuntimeErrorBase):
    """An operation exceeded its allowed time."""


class RuntimeStatusError(RuntimeConnectionError):
    """The runtime rejected a request with an HTTP error status."""


class RuntimeResponseError(RuntimeErrorBase):
    """The runtime returned an invalid or malformed response."""


class RuntimeCapabilityError(RuntimeErrorBase):
    """The requested operation is not supported by this runtime."""


class RuntimeAdapter(ABC):
    """Common interface for supported AI runtimes."""

    @property
    def capabilities(self) -> RuntimeCapabilities:
        """Return the runtime's supported capabilities."""
        return RuntimeCapabilities()

    @property
    @abstractmethod
    def runtime_name(self) -> str:
        """Return the runtime identifier."""
        raise NotImplementedError

    @abstractmethod
    async def check_connection(self) -> bool:
        """Return whether the runtime is reachable."""
        raise NotImplementedError

    @abstractmethod
    async def list_models(self) -> list[dict[str, Any]]:
        """Return models available through the runtime as normalized model dictionaries."""
        raise NotImplementedError

    @abstractmethod
    async def chat(
        self, request: RuntimeChatRequest | dict[str, Any]
    ) -> RuntimeChatResult:
        """Generate a response using the runtime."""
        raise NotImplementedError

    @abstractmethod
    async def chat_stream(
        self, request: RuntimeChatRequest | dict[str, Any]
    ) -> AsyncIterator[RuntimeChatChunk]:
        """Generate a streaming response using the runtime."""
        raise NotImplementedError
        yield  # generator typing hint

    async def delete_model(self, model: str) -> None:
        """Delete an installed model. Raises RuntimeCapabilityError if unsupported."""
        raise RuntimeCapabilityError(
            f"Runtime '{self.runtime_name}' does not support model deletion."
        )

    async def pull_model(
        self,
        model: str,
        on_progress: PullProgressCallback | None = None,
    ) -> None:
        """Pull a model while reporting progress updates. Raises RuntimeCapabilityError if unsupported."""
        raise RuntimeCapabilityError(
            f"Runtime '{self.runtime_name}' does not support model downloading."
        )
