from fastapi import APIRouter, Depends, Request

from dependencies import require_auth
from runtimes.base import (
    RuntimeAdapter,
    RuntimeCapabilities,
    RuntimeConnectionError,
    RuntimeResponseError,
    RuntimeTimeoutError,
)
from runtimes.registry import get_runtime_capabilities
from schemas import RuntimeStatusResponse

router = APIRouter(tags=["Runtime"], dependencies=[Depends(require_auth)])


@router.get("/api/runtime/status", response_model=RuntimeStatusResponse, response_model_exclude_none=True)
async def runtime_status(request: Request):
    runtime_service = getattr(request.app.state, "runtime_service", None)
    configured_runtime = (
        runtime_service.config.runtime_type
        if runtime_service and hasattr(runtime_service, "config")
        else "ollama"
    )

    if runtime_service is not None and getattr(runtime_service, "config_source", None) == "error":
        return {
            "runtime": configured_runtime,
            "status": "disconnected",
            "model_count": 0,
            "message": runtime_service.config_error or "Runtime configuration is invalid or blocked by security policy.",
            "capabilities": RuntimeCapabilities().to_dict(),
        }

    runtime: RuntimeAdapter | None = getattr(request.app.state, "runtime", None)
    if runtime is None:
        return {
            "runtime": configured_runtime,
            "status": "disconnected",
            "model_count": 0,
            "message": "Runtime service is not initialized.",
            "capabilities": get_runtime_capabilities(configured_runtime).to_dict(),
        }

    runtime_name = runtime.runtime_name
    capabilities = runtime.capabilities.to_dict()

    try:
        models = await runtime.list_models()
        return {
            "runtime": runtime_name,
            "status": "connected",
            "model_count": len(models),
            "capabilities": capabilities,
        }

    except (RuntimeConnectionError, RuntimeTimeoutError, RuntimeResponseError):
        return {
            "runtime": runtime_name,
            "status": "disconnected",
            "model_count": 0,
            "message": f"{runtime_name.capitalize()} is not reachable or returned an invalid response.",
            "capabilities": capabilities,
        }
