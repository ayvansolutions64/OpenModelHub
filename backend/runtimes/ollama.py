from collections.abc import AsyncIterator
import json
from typing import Any

import httpx

from .base import (
    PullProgressCallback,
    RuntimeAdapter,
    RuntimeCapabilities,
    RuntimeChatChunk,
    RuntimeChatRequest,
    RuntimeChatResult,
    RuntimeConnectionError,
    RuntimeResponseError,
    RuntimeStatusError,
    RuntimeTimeoutError,
)


class OllamaRuntime(RuntimeAdapter):
    """Runtime adapter for a locally accessible Ollama server."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    @property
    def runtime_name(self) -> str:
        return "ollama"

    @property
    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(
            supports_chat=True,
            supports_chat_stream=True,
            can_list_models=True,
            can_pull_models=True,
            can_delete_models=True,
            has_byte_progress=True,
        )

    @staticmethod
    def _translate_http_error(exc: httpx.HTTPError) -> Exception:
        if isinstance(exc, httpx.TimeoutException):
            return RuntimeTimeoutError("The Ollama request timed out.")
        if isinstance(exc, httpx.HTTPStatusError):
            if exc.response is not None and 300 <= exc.response.status_code < 400:
                return RuntimeStatusError(
                    f"Runtime returned redirect status {exc.response.status_code}, which is disallowed for security."
                )
            return RuntimeStatusError("Ollama rejected the request.")
        return RuntimeConnectionError("Could not communicate with Ollama.")

    @staticmethod
    def _translate_chat_request(
        request: RuntimeChatRequest | dict[str, Any], stream: bool
    ) -> dict[str, Any]:
        if isinstance(request, RuntimeChatRequest):
            model = request.model
            messages = request.messages
            temperature = request.temperature
            max_tokens = request.max_tokens
            existing_options = None
        else:
            model = str(request.get("model", ""))
            messages = list(request.get("messages", []))
            temperature = request.get("temperature")
            max_tokens = request.get("max_tokens")
            existing_options = request.get("options") if isinstance(request.get("options"), dict) else None

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": stream,
        }

        options: dict[str, Any] = dict(existing_options) if existing_options else {}
        if temperature is not None:
            options["temperature"] = temperature
        if max_tokens is not None:
            options["num_predict"] = max_tokens
        if options:
            payload["options"] = options

        return payload

    async def check_connection(self) -> bool:
        models = await self.list_models()
        return isinstance(models, list)

    async def list_models(self) -> list[dict[str, Any]]:
        try:
            response = await self._client.get("/api/tags")
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPError as exc:
            raise self._translate_http_error(exc) from exc
        except ValueError as exc:
            raise RuntimeResponseError(
                "Ollama returned invalid model-list JSON."
            ) from exc

        if not isinstance(data, dict):
            raise RuntimeResponseError("Ollama returned an invalid response.")

        models = data.get("models", [])
        if not isinstance(models, list):
            raise RuntimeResponseError("Ollama returned an invalid model list.")

        if not all(isinstance(model, dict) for model in models):
            raise RuntimeResponseError("Ollama returned an invalid model entry.")

        normalized_models: list[dict[str, Any]] = []
        for model in models:
            model_id = model.get("name") or model.get("model") or ""
            details = model.get("details")
            details_dict = details if isinstance(details, dict) else {}
            entry: dict[str, Any] = {
                "name": model_id,
                "model": model.get("model") or model_id,
                "size": model.get("size", 0),
                "digest": model.get("digest"),
                "details": details_dict,
                "capabilities": model.get("capabilities", []),
            }
            normalized_models.append(entry)

        return normalized_models

    async def chat(
        self, request: RuntimeChatRequest | dict[str, Any]
    ) -> RuntimeChatResult:
        payload = self._translate_chat_request(request, stream=False)
        try:
            response = await self._client.post(
                "/api/chat",
                json=payload,
                timeout=httpx.Timeout(180.0, connect=5.0),
            )
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPError as exc:
            raise self._translate_http_error(exc) from exc
        except ValueError as exc:
            raise RuntimeResponseError(
                "Ollama returned invalid chat JSON."
            ) from exc

        if not isinstance(data, dict):
            raise RuntimeResponseError("Ollama returned an invalid chat response.")

        assistant_message = data.get("message", {})
        content = (
            assistant_message.get("content", "")
            if isinstance(assistant_message, dict)
            else ""
        )
        done = bool(data.get("done", True))
        return RuntimeChatResult(content=content, done=done, raw=data)

    async def chat_stream(
        self, request: RuntimeChatRequest | dict[str, Any]
    ) -> AsyncIterator[RuntimeChatChunk]:
        payload = self._translate_chat_request(request, stream=True)

        try:
            async with self._client.stream(
                "POST",
                "/api/chat",
                json=payload,
                timeout=httpx.Timeout(180.0, connect=5.0),
            ) as response:
                response.raise_for_status()

                async for line in response.aiter_lines():
                    if not line.strip():
                        continue

                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise RuntimeResponseError(
                            "Ollama returned invalid chat-stream JSON."
                        ) from exc

                    if not isinstance(data, dict):
                        raise RuntimeResponseError(
                            "Ollama returned an invalid stream chunk."
                        )

                    if data.get("error"):
                        raise RuntimeResponseError(str(data["error"]))

                    message_obj = data.get("message", {})
                    delta = (
                        message_obj.get("content", "")
                        if isinstance(message_obj, dict)
                        else ""
                    )
                    done = bool(data.get("done", False))

                    yield RuntimeChatChunk(delta=delta, done=done, raw=data)
        except httpx.HTTPError as exc:
            raise self._translate_http_error(exc) from exc

    async def delete_model(self, model: str) -> None:
        try:
            response = await self._client.request(
                "DELETE",
                "/api/delete",
                json={"name": model},
                timeout=30.0,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise self._translate_http_error(exc) from exc

    async def pull_model(
        self,
        model: str,
        on_progress: PullProgressCallback,
    ) -> None:
        try:
            async with self._client.stream(
                "POST",
                "/api/pull",
                json={"name": model, "stream": True},
                timeout=None,
            ) as response:
                response.raise_for_status()

                async for line in response.aiter_lines():
                    if not line.strip():
                        continue

                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise RuntimeResponseError(
                            "Ollama returned invalid pull-response JSON."
                        ) from exc

                    if not isinstance(data, dict):
                        raise RuntimeResponseError(
                            "Ollama returned an invalid pull response."
                        )

                    if data.get("error"):
                        raise RuntimeResponseError(str(data["error"]))

                    await on_progress(data)
        except httpx.HTTPError as exc:
            raise self._translate_http_error(exc) from exc
