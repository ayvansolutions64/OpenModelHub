import asyncio
import re
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request

from dependencies import get_db_connection, get_runtime, require_auth
import model_registry
from runtimes.base import (
    RuntimeAdapter,
    RuntimeConnectionError,
    RuntimeResponseError,
    RuntimeStatusError,
    RuntimeTimeoutError,
)
from schemas import (
    ActivePullJobsResponse,
    ModelDeleteRequest,
    ModelPullJobResponse,
    ModelPullRequest,
)
from services.job_manager import run_model_pull, track_pull_task

router = APIRouter(tags=["Models"], dependencies=[Depends(require_auth)])


@router.get("/api/models")
async def list_models(request: Request):
    runtime: RuntimeAdapter = get_runtime(request)

    try:
        models = await runtime.list_models()
        return {
            "runtime": runtime.runtime_name,
            "models": models,
            "count": len(models),
        }

    except (RuntimeConnectionError, RuntimeTimeoutError, RuntimeResponseError) as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Could not retrieve models from {runtime.runtime_name.capitalize()}.",
        ) from exc


@router.post("/api/models/pull", status_code=202)
async def start_model_pull(request_body: ModelPullRequest, request: Request):
    model = request_body.model.strip()

    runtime: RuntimeAdapter = get_runtime(request)

    if not runtime.capabilities.can_pull_models:
        raise HTTPException(
            status_code=405,
            detail=f"Runtime '{runtime.runtime_name}' does not support model downloading.",
        )

    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", model):
        raise HTTPException(
            status_code=422,
            detail=f"Invalid model identifier. Use a valid {runtime.runtime_name.capitalize()} model name.",
        )

    try:
        installed_models = await runtime.list_models()
    except (RuntimeConnectionError, RuntimeTimeoutError, RuntimeResponseError) as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Could not verify installed models in {runtime.runtime_name.capitalize()}.",
        ) from exc

    installed_names = {
        name
        for item in installed_models
        for name in (item.get("name"), item.get("model"))
        if isinstance(name, str)
    }

    if model in installed_names:
        raise HTTPException(
            status_code=409,
            detail="This model is already installed.",
        )

    runtime_name = getattr(runtime, "runtime_name", "ollama")
    job_id = str(uuid4())

    try:
        job = model_registry.create_pull_job(
            job_id=job_id,
            runtime=runtime_name,
            model=model,
            status="queued",
            message="Starting model download.",
        )
    except model_registry.DuplicateActiveJobError as exc:
        raise HTTPException(
            status_code=409,
            detail="A download for this model is already in progress.",
        ) from exc

    task = asyncio.create_task(run_model_pull(job_id, model, runtime=runtime))
    track_pull_task(job_id, task)

    return job


@router.get("/api/models/pull/active")
async def get_active_pull_jobs(request: Request):
    runtime: RuntimeAdapter = get_runtime(request)
    runtime_name = getattr(runtime, "runtime_name", "ollama")
    active_jobs = model_registry.list_active_pull_jobs(runtime=runtime_name)
    primary_active_job = active_jobs[0] if active_jobs else None
    return {
        "active_job": primary_active_job,
        "jobs": active_jobs,
        "count": len(active_jobs),
    }


@router.get("/api/models/pull/{job_id}")
async def get_model_pull_status(job_id: str):
    job = model_registry.get_pull_job(job_id)

    if job is None:
        raise HTTPException(status_code=404, detail="Download job not found.")

    return job


@router.post("/api/models/delete")
async def delete_model(request_body: ModelDeleteRequest, request: Request):
    model = request_body.model.strip()

    runtime: RuntimeAdapter = get_runtime(request)

    if not runtime.capabilities.can_delete_models:
        raise HTTPException(
            status_code=405,
            detail=f"Runtime '{runtime.runtime_name}' does not support model deletion.",
        )

    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", model):
        raise HTTPException(
            status_code=422,
            detail="Invalid model identifier.",
        )

    runtime_name = getattr(runtime, "runtime_name", "ollama")

    active_job = model_registry.get_active_pull_job(runtime=runtime_name, model=model)
    if active_job is not None:
        raise HTTPException(
            status_code=409,
            detail="This model cannot be removed while its download is in progress.",
        )

    try:
        installed_models = await runtime.list_models()
    except (RuntimeConnectionError, RuntimeTimeoutError, RuntimeResponseError) as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Could not verify installed models in {runtime.runtime_name.capitalize()}.",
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
            detail=f"The requested model is not installed in {runtime.runtime_name.capitalize()}.",
        )

    try:
        await runtime.delete_model(model)
    except RuntimeStatusError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"{runtime.runtime_name.capitalize()} rejected the model deletion request.",
        ) from exc
    except (RuntimeConnectionError, RuntimeTimeoutError, RuntimeResponseError) as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Could not communicate with {runtime.runtime_name.capitalize()} to remove the model.",
        ) from exc

    with get_db_connection() as connection:
        connection.execute(
            """
            UPDATE model_installations
            SET status = 'removed',
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE runtime = ?
              AND runtime_model_id = ?
            """,
            (runtime_name, model),
        )

    return {
        "status": "deleted",
        "model": model,
        "message": "Model removed successfully.",
    }
