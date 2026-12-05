from collections.abc import AsyncIterator
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.responses import StreamingResponse

import conversation_storage as storage
from dependencies import get_runtime, open_conversations_db, require_auth
from runtimes.base import (
    RuntimeAdapter,
    RuntimeChatChunk,
    RuntimeChatRequest,
    RuntimeChatResult,
    RuntimeConnectionError,
    RuntimeErrorBase,
    RuntimeResponseError,
    RuntimeStatusError,
    RuntimeTimeoutError,
)
from schemas import ChatRequest
from services import generation_manager

router = APIRouter(tags=["Chat"], dependencies=[Depends(require_auth)])


def _normalize_conversation(request_body: ChatRequest) -> list[dict[str, str]]:
    """Normalize legacy single-message or multi-turn messages into standard message dicts."""
    conversation: list[dict[str, str]] = []
    if request_body.messages is not None:
        conversation = [
            {"role": m.role, "content": m.content}
            for m in request_body.messages
        ]
    elif request_body.message is not None:
        conversation = [{"role": "user", "content": request_body.message.strip()}]

    system_prompt = request_body.system_prompt.strip()
    if system_prompt:
        if conversation and conversation[0]["role"] == "system":
            conversation[0]["content"] = system_prompt
        else:
            conversation.insert(0, {"role": "system", "content": system_prompt})

    return conversation


async def _verify_installed_model(runtime: RuntimeAdapter, model: str) -> None:
    runtime_name = getattr(runtime, "runtime_name", "runtime")
    try:
        installed_models = await runtime.list_models()
    except (RuntimeConnectionError, RuntimeTimeoutError, RuntimeResponseError) as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Could not verify installed models in {runtime_name.capitalize()}.",
        ) from exc

    installed_names = {
        name
        for item in installed_models
        for name in (item.get("name"), item.get("model"))
        if isinstance(name, str)
    }

    if model not in installed_names:
        raise HTTPException(
            status_code=404,
            detail=f"The requested model is not installed in {runtime_name.capitalize()}.",
        )


@router.post("/api/chat")
async def chat(request_body: ChatRequest, request: Request):
    model = request_body.model
    runtime: RuntimeAdapter = get_runtime(request)

    if not runtime.capabilities.supports_chat:
        raise HTTPException(
            status_code=405,
            detail=f"Runtime '{runtime.runtime_name}' does not support chat generation.",
        )

    await _verify_installed_model(runtime, model)
    conversation = _normalize_conversation(request_body)
    chat_request = RuntimeChatRequest(
        model=model,
        messages=conversation,
        temperature=request_body.temperature,
        max_tokens=request_body.max_tokens,
    )

    try:
        data = await runtime.chat(chat_request)
    except RuntimeTimeoutError as exc:
        raise HTTPException(
            status_code=504,
            detail="The model took too long to respond. Try a shorter prompt.",
        ) from exc
    except RuntimeStatusError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"{runtime.runtime_name.capitalize()} could not generate a response for this request.",
        ) from exc
    except (RuntimeConnectionError, RuntimeTimeoutError, RuntimeResponseError) as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Could not communicate with {runtime.runtime_name.capitalize()} or parse its response.",
        ) from exc

    if not isinstance(data, RuntimeChatResult):
        raise HTTPException(
            status_code=502,
            detail=f"{runtime.runtime_name.capitalize()} returned an invalid response.",
        )

    content = data.content
    done = data.done

    if not isinstance(content, str) or not content.strip():
        raise HTTPException(
            status_code=502,
            detail="The model returned an empty response.",
        )

    return {
        "model": model,
        "response": content,
        "done": done,
    }


@router.post("/api/chat/stream")
async def chat_stream(
    request_body: ChatRequest,
    request: Request,
):
    model = request_body.model
    runtime: RuntimeAdapter = get_runtime(request)

    if not runtime.capabilities.supports_chat_stream:
        raise HTTPException(
            status_code=405,
            detail=f"Runtime '{runtime.runtime_name}' does not support streaming chat.",
        )

    # Verification before stream initiation guarantees proper HTTP status codes (404/502)
    await _verify_installed_model(runtime, model)
    conversation = _normalize_conversation(request_body)
    chat_request = RuntimeChatRequest(
        model=model,
        messages=conversation,
        temperature=request_body.temperature,
        max_tokens=request_body.max_tokens,
    )

    conv_id = request_body.conversation_id
    op_id = request_body.operation_id

    # If persistence identifiers provided, validate and start operation in DB
    if conv_id and op_id:
        with open_conversations_db() as db:
            conv = storage.get_conversation(db, conv_id)
            if not conv:
                raise HTTPException(
                    status_code=404,
                    detail=f"Conversation {conv_id} not found.",
                )
            if conv["model"] != model:
                raise HTTPException(
                    status_code=409,
                    detail=f"Requested model '{model}' does not match conversation model '{conv['model']}'.",
                )

            fingerprint = storage.compute_payload_fingerprint(
                {
                    "model": model,
                    "messages": conversation,
                    "temperature": request_body.temperature,
                    "max_tokens": request_body.max_tokens,
                }
            )
            user_prompt = None
            if not request_body.retry_user_message_id:
                if request_body.message:
                    user_prompt = request_body.message.strip()
                elif request_body.messages:
                    user_prompt = request_body.messages[-1].content.strip()

            try:
                storage.start_generation_operation(
                    db,
                    operation_id=op_id,
                    conversation_id=conv_id,
                    model=model,
                    user_prompt=user_prompt,
                    user_message_id=request_body.retry_user_message_id,
                    payload_fingerprint=fingerprint,
                )
            except storage.ActiveOperationError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except storage.DuplicateOperationError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except storage.ConflictingOperationError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except storage.MessageNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc

    active_gen = None
    if conv_id and op_id:
        active_gen = generation_manager.register_active_generation(conv_id, op_id)

    async def event_generator() -> AsyncIterator[str]:
        terminal_emitted = False
        accumulated_text = ""
        assistant_started = False
        completed_successfully = False

        try:
            async for chunk in runtime.chat_stream(chat_request):
                if active_gen and active_gen.cancel_event.is_set():
                    break
                if await request.is_disconnected():
                    break

                if not isinstance(chunk, RuntimeChatChunk):
                    yield f"event: error\ndata: {json.dumps({'error': 'Malformed chunk from runtime.'})}\n\n"
                    terminal_emitted = True
                    break

                delta = chunk.delta
                done = chunk.done

                if delta:
                    if conv_id and op_id and not assistant_started:
                        try:
                            with open_conversations_db() as db:
                                storage.transition_operation_to_streaming(db, op_id)
                            assistant_started = True
                        except (storage.ActiveOperationError, storage.OperationNotFoundError, storage.OperationFinishedError):
                            pass
                    accumulated_text += delta
                    if active_gen:
                        active_gen.accumulated_content = accumulated_text
                    yield f"event: delta\ndata: {json.dumps({'content': delta})}\n\n"

                if done:
                    completed_successfully = True
                    break

            if not terminal_emitted:
                if completed_successfully:
                    # Finalize in database BEFORE yielding done event
                    if conv_id and op_id:
                        with open_conversations_db() as db:
                            storage.finalize_generation_operation(
                                db,
                                operation_id=op_id,
                                assistant_content=accumulated_text,
                                status="completed",
                            )
                    yield f"event: done\ndata: {json.dumps({'model': model, 'done': True})}\n\n"
                    terminal_emitted = True
                elif active_gen and active_gen.is_cancelled_by_user:
                    # User explicitly requested cancellation
                    if conv_id and op_id:
                        try:
                            with open_conversations_db() as db:
                                storage.cancel_generation_operation(
                                    db,
                                    operation_id=op_id,
                                    accumulated_content=accumulated_text,
                                )
                        except (storage.OperationFinishedError, storage.OperationNotFoundError):
                            pass
                elif await request.is_disconnected():
                    # Network socket disconnected unexpectedly
                    if conv_id and op_id:
                        try:
                            with open_conversations_db() as db:
                                storage.cancel_generation_operation(
                                    db,
                                    operation_id=op_id,
                                    accumulated_content=accumulated_text,
                                )
                        except (storage.OperationFinishedError, storage.OperationNotFoundError):
                            pass
                else:
                    # Stream finished without explicit done flag
                    if conv_id and op_id:
                        with open_conversations_db() as db:
                            storage.finalize_generation_operation(
                                db,
                                operation_id=op_id,
                                assistant_content=accumulated_text,
                                status="completed",
                            )
                    yield f"event: done\ndata: {json.dumps({'model': model, 'done': True})}\n\n"
                    terminal_emitted = True

        except (RuntimeErrorBase, Exception) as exc:
            if conv_id and op_id:
                try:
                    with open_conversations_db() as db:
                        storage.finalize_generation_operation(
                            db,
                            operation_id=op_id,
                            assistant_content=accumulated_text,
                            status="failed",
                            error_message=str(exc),
                        )
                except Exception:
                    pass
            yield f"event: error\ndata: {json.dumps({'error': str(exc) or 'Streaming generation failed.'})}\n\n"
        finally:
            if op_id:
                generation_manager.unregister_active_generation(op_id)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
