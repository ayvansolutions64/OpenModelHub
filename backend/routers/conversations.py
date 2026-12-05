"""
OpenModelHub - Conversations REST API Router (Task 106 Phase 2B)

Exposes endpoints for conversation session lifecycle management, message history
retrieval, session renaming, cascade deletion, and generation cancellation.
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Query, status

import conversation_storage as storage
from dependencies import get_conversations_db_connection, require_auth
from schemas import (
    ConversationCreateRequest,
    ConversationDetailResponse,
    ConversationResponse,
    ConversationUpdateRequest,
    MessageResponse,
    OperationCancelResponse,
)
from services import generation_manager

router = APIRouter(
    prefix="/api/conversations",
    tags=["Conversations"],
    dependencies=[Depends(require_auth)],
)


@router.post(
    "",
    response_model=ConversationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new conversation session",
)
async def create_conversation(
    payload: ConversationCreateRequest,
    db: sqlite3.Connection = Depends(get_conversations_db_connection),
) -> ConversationResponse:
    title = payload.title or "New Chat"
    record = storage.create_conversation(db, model=payload.model, title=title)
    return ConversationResponse(**record)


@router.get(
    "",
    response_model=list[ConversationResponse],
    summary="List conversations ordered by last active descending",
)
async def list_conversations(
    model: str | None = Query(default=None, description="Filter conversations by model"),
    limit: int = Query(default=100, ge=1, le=500),
    db: sqlite3.Connection = Depends(get_conversations_db_connection),
) -> list[ConversationResponse]:
    records = storage.list_conversations(db, model=model, limit=limit)
    return [ConversationResponse(**r) for r in records]


@router.get(
    "/{conversation_id}",
    response_model=ConversationDetailResponse,
    summary="Get conversation metadata and ordered messages",
)
async def get_conversation(
    conversation_id: str,
    db: sqlite3.Connection = Depends(get_conversations_db_connection),
) -> ConversationDetailResponse:
    conv = storage.get_conversation(db, conversation_id)
    if not conv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Conversation {conversation_id} not found.",
        )

    messages = storage.get_conversation_messages(db, conversation_id)
    return ConversationDetailResponse(
        id=conv["id"],
        model=conv["model"],
        title=conv["title"],
        title_source=conv.get("title_source", "default"),
        created_at=conv["created_at"],
        updated_at=conv["updated_at"],
        messages=[MessageResponse(**m) for m in messages],
    )


@router.patch(
    "/{conversation_id}",
    response_model=ConversationResponse,
    summary="Rename conversation title",
)
async def update_conversation(
    conversation_id: str,
    payload: ConversationUpdateRequest,
    db: sqlite3.Connection = Depends(get_conversations_db_connection),
) -> ConversationResponse:
    try:
        updated = storage.update_conversation_title(db, conversation_id, payload.title)
    except storage.ConversationNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    conv = storage.get_conversation(db, conversation_id)
    if not conv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Conversation {conversation_id} not found.",
        )
    return ConversationResponse(**conv)


@router.delete(
    "/{conversation_id}",
    summary="Cascade-delete a conversation and all its messages",
)
async def delete_conversation(
    conversation_id: str,
    force: bool = Query(default=False),
    db: sqlite3.Connection = Depends(get_conversations_db_connection),
) -> dict[str, object]:
    conv = storage.get_conversation(db, conversation_id)
    if not conv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Conversation {conversation_id} not found.",
        )

    try:
        storage.delete_conversation(db, conversation_id, force=force)
    except storage.ActiveOperationError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    return {"deleted": True, "id": conversation_id}


@router.post(
    "/{conversation_id}/operations/{operation_id}/cancel",
    response_model=OperationCancelResponse,
    summary="Explicitly cancel an active generation operation",
)
async def cancel_operation(
    conversation_id: str,
    operation_id: str,
    db: sqlite3.Connection = Depends(get_conversations_db_connection),
) -> OperationCancelResponse:
    conv = storage.get_conversation(db, conversation_id)
    if not conv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Conversation {conversation_id} not found.",
        )

    op = storage.get_generation_operation(db, operation_id)
    if not op or op["conversation_id"] != conversation_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Operation {operation_id} not found in conversation {conversation_id}.",
        )

    # 1. Signal in-memory active stream
    generation_manager.signal_cancellation(conversation_id, operation_id)

    # 2. Check if already concluded in database
    if op["status"] in ("completed", "cancelled", "failed", "interrupted"):
        return OperationCancelResponse(
            cancelled=True,
            operation_id=operation_id,
            status=op["status"],
        )

    # 3. Update database status to cancelled
    try:
        storage.cancel_generation_operation(db, operation_id)
    except (storage.OperationFinishedError, storage.OperationNotFoundError):
        pass

    return OperationCancelResponse(
        cancelled=True,
        operation_id=operation_id,
        status="cancelled",
    )
