import logging
import os
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

import config
from config import ConfigValidationError, RuntimeConfig
import conversation_storage
import model_registry
from model_registry import initialize_registry
from routers import auth, chat, conversations, health, models, registry, runtime, settings
from runtimes.ollama import OllamaRuntime
from schemas import (
    ChatMessageItem,
    ChatRequest,
    ConversationCreateRequest,
    ConversationDetailResponse,
    ConversationResponse,
    ConversationUpdateRequest,
    MessageResponse,
    ModelDeleteRequest,
    ModelPullRequest,
    OperationCancelResponse,
    RegistryModelRequest,
    RuntimeSettingsResponse,
    RuntimeSettingsTestRequest,
    RuntimeSettingsTestResponse,
    RuntimeSettingsUpdateRequest,
)
from services.access_security import AccessIntegrityMiddleware
from services.auth_service import AuthService
from services.instance_lock import DataDirInstanceLock
from services.maintenance_state import assert_no_incomplete_maintenance
from services.job_manager import (
    recover_stale_pull_jobs,
    run_model_pull,
)
from services.runtime_service import RuntimeService

# Preserved for backward compatibility with existing tests and scripts
OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
OLLAMA_TIMEOUT = 5.0
_ENABLE_DOCS = os.environ.get("OPENMODELHUB_ENABLE_DOCS", "").strip().lower() in ("1", "true", "yes")


def _assert_single_worker_process() -> None:
    """Reject multi-worker Uvicorn configs because auth/job/generation state is single-process."""
    for env_var in ("WEB_CONCURRENCY", "UVICORN_WORKERS"):
        raw_workers = os.environ.get(env_var)
        if raw_workers:
            try:
                worker_count = int(raw_workers)
            except ValueError as exc:
                raise RuntimeError(f"Invalid worker count in {env_var}: {raw_workers!r}") from exc
            if worker_count > 1:
                raise RuntimeError(
                    f"Unsupported multi-worker configuration ({env_var}={worker_count}). "
                    "OpenModelHub requires single-worker execution (--workers 1)."
                )


def get_connection():
    """Return a database connection via model_registry (supports testing monkeypatches)."""
    return model_registry.get_connection()


def get_conversations_connection():
    """Return a database connection via conversation_storage (supports testing monkeypatches)."""
    return conversation_storage.get_connection()


@asynccontextmanager
async def lifespan(app: FastAPI):
    _assert_single_worker_process()

    storage_paths = config.resolve_storage_paths()
    instance_lock = DataDirInstanceLock(
        data_dir=storage_paths.data_dir,
        lock_path=storage_paths.instance_lock_path,
    )
    instance_lock.acquire()

    previous_storage_paths = None
    runtime_service: RuntimeService | None = None
    try:
        # Fail closed before activating storage paths or opening any SQLite connection
        # if a database rollback maintenance marker exists, is corrupt, or is unsafe.
        assert_no_incomplete_maintenance(storage_paths.data_dir)
        previous_storage_paths = config.activate_storage_paths(storage_paths)
        app.state.instance_lock = instance_lock
        app.state.storage_paths = storage_paths

        # Initialize model registry
        initialize_registry(storage_paths.model_registry_db_path)
        # Initialize conversations database & migrations
        conversation_storage.initialize_database(storage_paths.conversations_db_path)
        # Recover any interrupted operations from unexpected previous process termination
        recovery_conn = conversation_storage.get_connection(storage_paths.conversations_db_path)
        try:
            conversation_storage.recover_interrupted_operations(recovery_conn)
        finally:
            recovery_conn.close()

        auth_service = AuthService(
            auth_path=storage_paths.auth_path,
            owner_token_path=storage_paths.owner_token_path,
        )
        await auth_service.initialize()
        app.state.auth_service = auth_service

        runtime_service = RuntimeService(config_path=storage_paths.config_path)
        await runtime_service.initialize()
        app.state.runtime_service = runtime_service
        app.state.http_client = runtime_service.get_http_client()
        app.state.runtime = runtime_service.get_runtime()

        # Recover stale model pull jobs from unexpected previous process termination
        try:
            await recover_stale_pull_jobs(app.state.runtime)
        except Exception as exc:
            logging.getLogger("uvicorn.error").warning("Pull job recovery failed: %s", exc)

        yield
    finally:
        cleanup_errors: list[BaseException] = []
        if runtime_service is not None:
            try:
                await runtime_service.aclose()
            except BaseException as exc:
                cleanup_errors.append(exc)
        app.state.runtime_service = None
        app.state.http_client = None
        app.state.runtime = None
        app.state.auth_service = None
        app.state.storage_paths = None
        config.deactivate_storage_paths(previous_storage_paths)
        app.state.instance_lock = None
        try:
            instance_lock.release()
        except BaseException as exc:
            cleanup_errors.append(exc)
        if cleanup_errors:
            logging.getLogger("uvicorn.error").warning(
                "Error during lifespan cleanup: %s",
                cleanup_errors[0],
            )


app = FastAPI(
    title="OpenModelHub API",
    description="Local-first API for managing open-source AI runtimes and models.",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs" if _ENABLE_DOCS else None,
    redoc_url="/redoc" if _ENABLE_DOCS else None,
    openapi_url="/openapi.json" if _ENABLE_DOCS else None,
)

# Explicit initial state before lifespan startup
app.state.instance_lock = None
app.state.storage_paths = None
app.state.auth_service = None
app.state.runtime_service = None
app.state.http_client = None
app.state.runtime = None

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)
app.add_middleware(AccessIntegrityMiddleware)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    if request.url.path.startswith("/api/auth"):
        return JSONResponse(
            status_code=422,
            content={"detail": "Invalid authentication request payload."},
            headers={"Cache-Control": "no-store"},
        )
    return await request_validation_exception_handler(request, exc)


@app.exception_handler(ConfigValidationError)
async def config_validation_exception_handler(request: Request, exc: ConfigValidationError):
    return JSONResponse(
        status_code=422,
        content={"detail": str(exc)},
    )

app.include_router(health.router)
app.include_router(auth.router)
app.include_router(runtime.router)
app.include_router(models.router)
app.include_router(registry.router)
app.include_router(conversations.router)
app.include_router(chat.router)
app.include_router(settings.router)

# Compatibility exports for existing tests and external consumers
__all__ = [
    "app",
    "get_connection",
    "get_conversations_connection",
    "OllamaRuntime",
    "AuthService",
    "RuntimeService",
    "RuntimeConfig",
    "run_model_pull",
    "ModelPullRequest",
    "ModelDeleteRequest",
    "RegistryModelRequest",
    "ChatMessageItem",
    "ChatRequest",
    "ConversationCreateRequest",
    "ConversationUpdateRequest",
    "ConversationResponse",
    "ConversationDetailResponse",
    "MessageResponse",
    "OperationCancelResponse",
    "RuntimeSettingsResponse",
    "RuntimeSettingsUpdateRequest",
    "RuntimeSettingsTestRequest",
    "RuntimeSettingsTestResponse",
    "OLLAMA_BASE_URL",
    "OLLAMA_TIMEOUT",
]
