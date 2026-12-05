"""
OpenModelHub - Settings REST API Router (Milestone 107 Phase 107A)

Exposes endpoints for runtime networking configuration, active endpoint diagnostics,
live connection testing, and dynamic runtime reconfiguration.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status

from config import ConfigValidationError, RuntimeConfig
from dependencies import require_auth
from runtimes.registry import get_supported_runtimes_discovery
from schemas import (
    RuntimeSettingsResponse,
    RuntimeSettingsTestRequest,
    RuntimeSettingsTestResponse,
    RuntimeSettingsUpdateRequest,
)
from services.runtime_service import (
    RuntimeService,
    capture_test_connection_details,
    test_runtime_connection,
)

router = APIRouter(
    prefix="/api/settings",
    tags=["Settings"],
    dependencies=[Depends(require_auth)],
)


def _get_runtime_service(request: Request) -> RuntimeService:
    service = getattr(request.app.state, "runtime_service", None)
    if service is None or not getattr(service, "is_initialized", False):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Runtime service is not initialized. Ensure application lifespan has started.",
        )
    return service


@router.get(
    "/runtime",
    response_model=RuntimeSettingsResponse,
    summary="Get current runtime configuration and live connection status",
)
async def get_runtime_settings(request: Request) -> RuntimeSettingsResponse:
    service = _get_runtime_service(request)
    config = service.config
    source = service.config_source

    connected, latency_ms, diagnostic = await service.check_connection()

    return RuntimeSettingsResponse(
        runtime_type=config.runtime_type,
        base_url=config.base_url,
        connect_timeout_seconds=config.connect_timeout_seconds,
        request_timeout_seconds=config.request_timeout_seconds,
        config_source=source,
        connected=connected,
        latency_ms=latency_ms,
        diagnostic=diagnostic,
        destination_class=getattr(service, "destination_class", None),
        supported_runtimes=get_supported_runtimes_discovery(),
    )


@router.post(
    "/runtime/test",
    response_model=RuntimeSettingsTestResponse,
    summary="Test connectivity to a candidate runtime without saving",
)
async def test_runtime_settings(
    payload: RuntimeSettingsTestRequest,
    request: Request,
) -> RuntimeSettingsTestResponse:
    service = _get_runtime_service(request)
    with capture_test_connection_details() as details:
        connected, latency_ms, diagnostic = await service.test_connection(
            runtime_type=payload.runtime_type,
            base_url=payload.base_url,
            connect_timeout=payload.connect_timeout_seconds,
        )

    return RuntimeSettingsTestResponse(
        connected=connected,
        latency_ms=latency_ms,
        diagnostic=diagnostic,
        normalized_base_url=payload.base_url,
        destination_class=details.get("destination_class"),
        error_code=details.get("error_code"),
    )


@router.put(
    "/runtime",
    response_model=RuntimeSettingsResponse,
    summary="Validate, test, and save new runtime configuration",
)
async def update_runtime_settings(
    payload: RuntimeSettingsUpdateRequest,
    request: Request,
) -> RuntimeSettingsResponse:
    service = _get_runtime_service(request)

    # 1. Test connectivity before persisting
    connected, latency_ms, diagnostic = await service.test_connection(
        runtime_type=payload.runtime_type,
        base_url=payload.base_url,
        connect_timeout=payload.connect_timeout_seconds,
    )

    if not connected:
        # Reject update and preserve existing active configuration
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Could not connect to runtime at '{payload.base_url}': {diagnostic or 'Connection failed'}",
        )

    # 2. Persist and switch active client dynamically
    new_config = RuntimeConfig(
        runtime_type=payload.runtime_type,
        base_url=payload.base_url,
        connect_timeout_seconds=payload.connect_timeout_seconds,
        request_timeout_seconds=payload.request_timeout_seconds,
    )

    await service.update_config(new_config)

    # 3. Synchronize app state pointers for full backward compatibility
    request.app.state.runtime = service.get_runtime()
    request.app.state.http_client = service.get_http_client()

    return RuntimeSettingsResponse(
        runtime_type=new_config.runtime_type,
        base_url=new_config.base_url,
        connect_timeout_seconds=new_config.connect_timeout_seconds,
        request_timeout_seconds=new_config.request_timeout_seconds,
        config_source="saved",
        connected=True,
        latency_ms=latency_ms,
        diagnostic=None,
        destination_class=getattr(service, "destination_class", None),
        supported_runtimes=get_supported_runtimes_discovery(),
    )
