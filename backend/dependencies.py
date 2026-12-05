from collections.abc import AsyncGenerator, Iterator
import contextlib
from pathlib import Path
import sqlite3

from fastapi import HTTPException, Request, status

import conversation_storage
import model_registry
from runtimes.base import RuntimeAdapter
from services.auth_service import (
    AuthError,
    AuthService,
    InvalidCredentialsError,
    SESSION_COOKIE_NAME,
)


def get_auth_service(request: Request) -> AuthService:
    """Retrieve initialized AuthService from app state. Fails closed with 503 if uninitialized."""
    auth_service = getattr(request.app.state, "auth_service", None)
    if auth_service is None or not getattr(auth_service, "is_initialized", False):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service is not initialized. Ensure application lifespan has started.",
        )
    return auth_service


def _extract_bearer_token(request: Request) -> str | None:
    """
    Parse Authorization header strictly. Rejects duplicate Authorization headers
    and non-Bearer or malformed schemes rather than falling back to cookies.
    """
    auth_headers = request.headers.getlist("authorization")
    if not auth_headers:
        return None
    if len(auth_headers) > 1:
        raise InvalidCredentialsError("Multiple Authorization headers are not permitted.")

    raw = auth_headers[0].strip()
    scheme, sep, token = raw.partition(" ")
    if scheme.lower() != "bearer" or not sep or not token:
        raise InvalidCredentialsError("Invalid Authorization header format.")
    return token


async def resolve_request_auth(request: Request, auth_service: AuthService) -> str:
    """
    Verify incoming request credentials against AuthService.
    Explicit conflict policy: if both Bearer and session cookie are present,
    both must validate cleanly (no silent fallback when either mechanism fails).
    """
    bearer_token = _extract_bearer_token(request)
    has_cookie = SESSION_COOKIE_NAME in request.cookies
    cookie_value = request.cookies.get(SESSION_COOKIE_NAME)

    if bearer_token is None and not has_cookie:
        raise InvalidCredentialsError("Authentication required.")

    if bearer_token is not None:
        await auth_service.authenticate_token(bearer_token)
        if has_cookie:
            await auth_service.verify_session(cookie_value)
        return "bearer"

    await auth_service.verify_session(cookie_value)
    return "session"


async def require_auth(request: Request) -> str:
    """
    FastAPI dependency enforcing authenticated owner access on protected routes.
    Returns auth method ('bearer' or 'session') on success; fails closed with 401/503.
    """
    auth_service = get_auth_service(request)
    try:
        return await resolve_request_auth(request, auth_service)
    except AuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication credentials are missing, invalid, or expired.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


def get_runtime(request: Request) -> RuntimeAdapter:
    """Retrieve active runtime adapter from application state. Raises 503 if uninitialized."""
    runtime = getattr(request.app.state, "runtime", None)
    if runtime is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Runtime service is not initialized. Ensure application lifespan has started.",
        )
    return runtime


def get_registry_db_provider(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Explicit provider opening an active SQLite connection to model_registry.db."""
    return model_registry.get_connection(db_path)


@contextlib.contextmanager
def open_registry_db(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    """
    Context manager providing a short-lived SQLite connection to model_registry.db.

    Guarantees transactional commit on success, rollback on error, and
    deterministic connection closure immediately upon block exit.
    """
    connection = get_registry_db_provider(db_path)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def get_db_connection() -> contextlib.AbstractContextManager[sqlite3.Connection]:
    """Retrieve an active managed SQLite connection context to model_registry.db."""
    return open_registry_db()


def get_conversations_db_provider() -> sqlite3.Connection:
    """Explicit provider opening an active SQLite connection to conversations.db."""
    return conversation_storage.get_connection()


@contextlib.contextmanager
def open_conversations_db() -> Iterator[sqlite3.Connection]:
    """
    Context manager providing a short-lived SQLite connection to conversations.db.

    Guarantees the connection is deterministically closed immediately upon block exit.
    """
    connection = get_conversations_db_provider()
    try:
        yield connection
    finally:
        connection.close()


async def get_conversations_db_connection() -> AsyncGenerator[sqlite3.Connection, None]:
    """
    Provide a request-scoped SQLite connection to conversations.db on the event-loop thread.

    Tradeoff Documentation:
    SQLite operations run synchronously on the asyncio event loop thread. Because SQLite
    queries in OpenModelHub are indexed, point lookups and small transactional mutations
    taking sub-millisecond durations, executing directly on the event loop avoids
    thread-switching overhead and eliminates cross-thread affinity issues with Python's
    standard sqlite3 module. For high-concurrency multi-user deployments or CPU-intensive
    analytics, offloading to an asynchronous threadpool would be preferred.

    Guarantees connection cleanup on the same event-loop thread when the request concludes.
    """
    with open_conversations_db() as connection:
        yield connection
