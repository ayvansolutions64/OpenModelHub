"""
OpenModelHub - OpenAI-Compatible Runtime Adapter (Milestone 111 Phase 111B)

Provides a concrete RuntimeAdapter implementation for local and remote OpenAI-compatible
inference servers (e.g., LM Studio, llama.cpp server, vLLM, LocalAI).
Uses /v1/models and /v1/chat/completions contracts without assuming Ollama-specific behaviors.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
from typing import TYPE_CHECKING, Any

import httpx

from .base import (
    RuntimeAdapter,
    RuntimeCapabilities,
    RuntimeChatChunk,
    RuntimeChatRequest,
    RuntimeChatResult,
    RuntimeConnectionError,
    RuntimeModel,
    RuntimeResponseError,
    RuntimeStatusError,
    RuntimeTimeoutError,
)

if TYPE_CHECKING:
    from config import RuntimeConfig


class OpenAICompatibleRuntime(RuntimeAdapter):
    """Runtime adapter for an OpenAI-compatible local or network runtime server."""

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        config: RuntimeConfig | None = None,
    ) -> None:
        self._client = client
        self._config = config

    @property
    def runtime_name(self) -> str:
        return "openai_compatible"

    @property
    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(
            supports_chat=True,
            supports_chat_stream=True,
            can_list_models=True,
            can_pull_models=False,
            can_delete_models=False,
            has_byte_progress=False,
        )

    def _get_timeout(self) -> httpx.Timeout:
        if self._config is not None:
            return httpx.Timeout(
                self._config.request_timeout_seconds,
                connect=self._config.connect_timeout_seconds,
            )
        return httpx.Timeout(180.0, connect=5.0)

    @staticmethod
    def _translate_http_error(exc: httpx.HTTPError) -> Exception:
        if isinstance(exc, httpx.TimeoutException):
            return RuntimeTimeoutError(
                "The OpenAI-compatible runtime request timed out."
            )
        if isinstance(exc, httpx.HTTPStatusError):
            if exc.response is not None and 300 <= exc.response.status_code < 400:
                return RuntimeStatusError(
                    f"Runtime returned redirect status {exc.response.status_code}, which is disallowed for security."
                )
            status_code = (
                exc.response.status_code if exc.response is not None else "unknown"
            )
            msg = f"OpenAI-compatible runtime rejected the request with status {status_code}."
            try:
                if exc.response is not None:
                    body = exc.response.json()
                    if isinstance(body, dict) and "error" in body:
                        err = body["error"]
                        if isinstance(err, dict) and "message" in err:
                            msg = f"OpenAI-compatible runtime rejected the request ({status_code}): {err['message']}"
                        elif isinstance(err, str):
                            msg = f"OpenAI-compatible runtime rejected the request ({status_code}): {err}"
            except Exception:
                pass
            return RuntimeStatusError(msg)
        return RuntimeConnectionError(
            f"Could not communicate with OpenAI-compatible runtime: {exc}"
        )

    @staticmethod
    def _translate_chat_request(
        request: RuntimeChatRequest | dict[str, Any], stream: bool
    ) -> dict[str, Any]:
        if isinstance(request, RuntimeChatRequest):
            model = request.model
            messages = request.messages
            temperature = request.temperature
            max_tokens = request.max_tokens
        else:
            model = str(request.get("model", ""))
            messages = list(request.get("messages", []))
            temperature = request.get("temperature")
            max_tokens = request.get("max_tokens")

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": stream,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens

        return payload

    async def check_connection(self) -> bool:
        models = await self.list_models()
        return isinstance(models, list)

    async def list_models(self) -> list[dict[str, Any]]:
        if self._client is None:
            raise RuntimeConnectionError(
                "OpenAI-compatible client is not initialized."
            )

        try:
            response = await self._client.get("/v1/models")
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPError as exc:
            raise self._translate_http_error(exc) from exc
        except ValueError as exc:
            raise RuntimeResponseError(
                "OpenAI-compatible runtime returned invalid model-list JSON."
            ) from exc

        if not isinstance(data, dict):
            raise RuntimeResponseError(
                "OpenAI-compatible runtime returned an invalid response."
            )

        models_data = data.get("data")
        if not isinstance(models_data, list):
            raise RuntimeResponseError(
                "OpenAI-compatible runtime returned an invalid model list."
            )

        normalized_models: list[dict[str, Any]] = []
        for item in models_data:
            if not isinstance(item, dict):
                raise RuntimeResponseError(
                    "OpenAI-compatible runtime returned an invalid model entry."
                )
            model_id = item.get("id")
            if not isinstance(model_id, str) or not model_id.strip():
                raise RuntimeResponseError(
                    "OpenAI-compatible runtime returned a model entry without a valid id."
                )

            clean_id = model_id.strip()
            model_obj = RuntimeModel(
                model_id=clean_id,
                name=clean_id,
                raw=item,
            )
            normalized_models.append(model_obj.to_dict())

        return normalized_models

    async def chat(
        self, request: RuntimeChatRequest | dict[str, Any]
    ) -> RuntimeChatResult:
        if self._client is None:
            raise RuntimeConnectionError(
                "OpenAI-compatible client is not initialized."
            )

        payload = self._translate_chat_request(request, stream=False)
        timeout = self._get_timeout()

        try:
            response = await self._client.post(
                "/v1/chat/completions",
                json=payload,
                timeout=timeout,
            )
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPError as exc:
            raise self._translate_http_error(exc) from exc
        except ValueError as exc:
            raise RuntimeResponseError(
                "OpenAI-compatible runtime returned invalid chat JSON."
            ) from exc

        if not isinstance(data, dict):
            raise RuntimeResponseError(
                "OpenAI-compatible runtime returned an invalid chat response."
            )

        if data.get("error"):
            error_val = data["error"]
            msg = (
                error_val.get("message")
                if isinstance(error_val, dict)
                else str(error_val)
            )
            raise RuntimeResponseError(
                msg or "OpenAI-compatible runtime reported an error."
            )

        choices = data.get("choices")
        if not isinstance(choices, list) or len(choices) == 0:
            raise RuntimeResponseError(
                "OpenAI-compatible runtime returned invalid or empty choices."
            )

        first_choice = choices[0]
        if not isinstance(first_choice, dict):
            raise RuntimeResponseError(
                "OpenAI-compatible runtime returned an invalid choice entry."
            )

        message = first_choice.get("message")
        if not isinstance(message, dict):
            raise RuntimeResponseError(
                "OpenAI-compatible runtime returned a choice without a message."
            )

        content = message.get("content", "")
        if content is None:
            content = ""
        elif not isinstance(content, str):
            content = str(content)

        return RuntimeChatResult(content=content, done=True, raw=data)

    async def chat_stream(
        self, request: RuntimeChatRequest | dict[str, Any]
    ) -> AsyncIterator[RuntimeChatChunk]:
        if self._client is None:
            raise RuntimeConnectionError(
                "OpenAI-compatible client is not initialized."
            )

        payload = self._translate_chat_request(request, stream=True)
        timeout = self._get_timeout()

        emitted_terminal = False

        try:
            async with self._client.stream(
                "POST",
                "/v1/chat/completions",
                json=payload,
                timeout=timeout,
            ) as response:
                response.raise_for_status()

                async for line in response.aiter_lines():
                    stripped = line.strip()
                    if not stripped:
                        continue

                    if stripped.startswith(":"):
                        continue

                    if not stripped.startswith("data:"):
                        continue

                    payload_str = stripped[5:].strip()

                    if emitted_terminal:
                        if payload_str == "[DONE]":
                            break
                        continue

                    if payload_str == "[DONE]":
                        yield RuntimeChatChunk(delta="", done=True)
                        emitted_terminal = True
                        break

                    try:
                        data = json.loads(payload_str)
                    except json.JSONDecodeError as exc:
                        raise RuntimeResponseError(
                            "OpenAI-compatible runtime returned invalid chat-stream JSON."
                        ) from exc

                    if not isinstance(data, dict):
                        raise RuntimeResponseError(
                            "OpenAI-compatible runtime returned an invalid stream chunk."
                        )

                    if data.get("error"):
                        error_val = data["error"]
                        msg = (
                            error_val.get("message")
                            if isinstance(error_val, dict)
                            else str(error_val)
                        )
                        raise RuntimeResponseError(
                            msg or "OpenAI-compatible runtime stream error."
                        )

                    choices = data.get("choices")
                    if not isinstance(choices, list) or len(choices) == 0:
                        continue

                    first_choice = choices[0]
                    if not isinstance(first_choice, dict):
                        continue

                    delta_obj = first_choice.get("delta")
                    delta_content = ""
                    if isinstance(delta_obj, dict):
                        c = delta_obj.get("content")
                        if isinstance(c, str):
                            delta_content = c

                    finish_reason = first_choice.get("finish_reason")

                    if finish_reason is not None:
                        emitted_terminal = True
                        yield RuntimeChatChunk(delta=delta_content, done=True, raw=data)
                    else:
                        if delta_content:
                            yield RuntimeChatChunk(delta=delta_content, done=False, raw=data)

            if not emitted_terminal:
                raise RuntimeResponseError(
                    "Stream ended before completion."
                )

        except httpx.HTTPError as exc:
            raise self._translate_http_error(exc) from exc
