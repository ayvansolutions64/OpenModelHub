import json
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request

from dependencies import get_db_connection, get_runtime, require_auth
import model_registry
from runtimes.base import (
    RuntimeAdapter,
    RuntimeConnectionError,
    RuntimeResponseError,
    RuntimeTimeoutError,
)
from schemas import RegistryModelRequest

router = APIRouter(tags=["Registry"], dependencies=[Depends(require_auth)])


async def sync_active_runtime_models(
    runtime: RuntimeAdapter,
    connection: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """
    Synchronize models from the active runtime into the model registry.

    Validates can_list_models capability, queries normalized models,
    and reconciles them under runtime.runtime_name.
    """
    if not runtime.capabilities.can_list_models:
        raise HTTPException(
            status_code=405,
            detail=f"Runtime '{runtime.runtime_name}' does not support model listing.",
        )

    try:
        discovered_models = await runtime.list_models()
    except (RuntimeConnectionError, RuntimeTimeoutError, RuntimeResponseError) as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Could not retrieve installed models from {runtime.runtime_name.capitalize()}.",
        ) from exc

    runtime_name = getattr(runtime, "runtime_name", "runtime")
    if connection is not None:
        return model_registry.sync_runtime_models(
            connection=connection,
            runtime=runtime_name,
            runtime_models=discovered_models,
        )

    with get_db_connection() as conn:
        return model_registry.sync_runtime_models(
            connection=conn,
            runtime=runtime_name,
            runtime_models=discovered_models,
        )


@router.post("/api/registry/sync")
async def sync_registry(request: Request):
    """
    Synchronize models from the currently active runtime into the registry.
    """
    runtime: RuntimeAdapter = get_runtime(request)
    return await sync_active_runtime_models(runtime)


@router.post("/api/registry/sync/ollama")
async def sync_ollama_models(request: Request):
    """
    Legacy Ollama-specific synchronization endpoint.

    Verifies that the active runtime is Ollama before synchronizing.
    """
    runtime: RuntimeAdapter = get_runtime(request)
    if runtime.runtime_name != "ollama":
        raise HTTPException(
            status_code=400,
            detail=f"Active runtime is '{runtime.runtime_name}', not 'ollama'. Use POST /api/registry/sync for generic runtime synchronization.",
        )
    return await sync_active_runtime_models(runtime)


@router.post("/api/registry/models", status_code=201)
async def register_model(request: RegistryModelRequest):
    canonical_name = request.canonical_name.strip()
    display_name = request.display_name.strip()
    source_name = request.source.strip()

    if not canonical_name or not display_name or not source_name:
        raise HTTPException(
            status_code=422,
            detail="Canonical name, display name, and source cannot be blank.",
        )

    try:
        with get_db_connection() as connection:
            cursor = connection.execute(
                """
                INSERT INTO models (
                    canonical_name,
                    display_name,
                    source,
                    model_format,
                    description,
                    metadata_json
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    canonical_name,
                    display_name,
                    source_name,
                    request.model_format,
                    request.description,
                    json.dumps(request.metadata),
                ),
            )
            model_id = cursor.lastrowid

            row = connection.execute(
                """
                SELECT
                    id,
                    canonical_name,
                    display_name,
                    source,
                    model_format,
                    description,
                    metadata_json,
                    created_at,
                    updated_at
                FROM models
                WHERE id = ?
                """,
                (model_id,),
            ).fetchone()

            registered_model = dict(row)
            registered_model["metadata"] = json.loads(
                registered_model.pop("metadata_json")
            )
            registered_model["installations"] = []

    except sqlite3.IntegrityError as exc:
        raise HTTPException(
            status_code=409,
            detail="A model with this canonical name is already registered.",
        ) from exc

    return {"model": registered_model}


@router.get("/api/registry/models")
async def list_registered_models():
    with get_db_connection() as connection:
        model_rows = connection.execute(
            """
            SELECT
                id,
                canonical_name,
                display_name,
                source,
                model_format,
                description,
                metadata_json,
                created_at,
                updated_at
            FROM models
            ORDER BY display_name COLLATE NOCASE
            """
        ).fetchall()

        registered_models = []

        for row in model_rows:
            model = dict(row)
            model["metadata"] = json.loads(model.pop("metadata_json"))

            installations = connection.execute(
                """
                SELECT
                    id,
                    runtime,
                    runtime_model_id,
                    install_path,
                    status,
                    installed_at,
                    metadata_json,
                    created_at,
                    updated_at
                FROM model_installations
                WHERE model_id = ?
                ORDER BY runtime, runtime_model_id
                """,
                (model["id"],),
            ).fetchall()

            model["installations"] = []
            for installation_row in installations:
                installation = dict(installation_row)
                installation["metadata"] = json.loads(
                    installation.pop("metadata_json")
                )
                model["installations"].append(installation)

            registered_models.append(model)

    return {
        "models": registered_models,
        "count": len(registered_models),
    }
