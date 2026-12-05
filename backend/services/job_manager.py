"""
OpenModelHub - Async Job Manager (Milestone 109 Phase 109C)

Provides durable SQLite-backed model download lifecycle management, progress throttling,
running task observation, and restart recovery reconciliation.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import model_registry
from runtimes.base import (
    RuntimeAdapter,
    RuntimeConnectionError,
    RuntimeResponseError,
    RuntimeStatusError,
    RuntimeTimeoutError,
)

logger = logging.getLogger(__name__)

# Task handles to avoid garbage collection and enable observation
_running_tasks: dict[str, asyncio.Task[Any]] = {}


def track_pull_task(job_id: str, task: asyncio.Task[Any]) -> None:
    """Track an active pull task handle to prevent GC and log unhandled exceptions."""
    _running_tasks[job_id] = task

    def _done(t: asyncio.Task[Any]) -> None:
        _running_tasks.pop(job_id, None)
        if not t.cancelled():
            exc = t.exception()
            if exc:
                logger.error("Unhandled error in pull task for job %s: %s", job_id, exc)

    task.add_done_callback(_done)


def get_running_task(job_id: str) -> asyncio.Task[Any] | None:
    """Return the running task handle for a given job ID if currently active in this process."""
    return _running_tasks.get(job_id)


async def run_model_pull(
    job_id: str,
    model: str,
    runtime: RuntimeAdapter | None = None,
) -> None:
    """
    Execute a model pull using the specified runtime adapter, persisting lifecycle states
    and throttled progress updates to model_registry.db.
    """
    if runtime is None:
        raise RuntimeError("Runtime adapter must be provided to run_model_pull.")

    # 1. Transition job to 'downloading'
    model_registry.mark_pull_job_downloading(job_id, message="Starting model download.")

    last_persisted_progress = 0.0
    last_persisted_message = "Starting model download."

    async def update_progress(data: dict[str, Any]) -> None:
        nonlocal last_persisted_progress, last_persisted_message

        status_msg = data.get("status", "Downloading model")
        completed = data.get("completed")
        total = data.get("total")

        new_progress = last_persisted_progress
        if (
            isinstance(completed, (int, float))
            and isinstance(total, (int, float))
            and total > 0
        ):
            new_progress = round(completed / total * 100, 1)

        # Progress write throttle strategy:
        # Write to SQLite only when status message changes, progress changes by at least 0.5%,
        # or download reaches 100%. This limits write amplification during rapid chunk streams
        # while keeping UI progress smooth and deterministic across sparse test events.
        should_write = (
            status_msg != last_persisted_message
            or abs(new_progress - last_persisted_progress) >= 0.5
            or new_progress >= 100.0
        )

        if should_write:
            model_registry.update_pull_job_progress(
                job_id=job_id,
                progress=new_progress,
                completed_bytes=int(completed) if isinstance(completed, (int, float)) else 0,
                total_bytes=int(total) if isinstance(total, (int, float)) else None,
                message=status_msg,
            )
            last_persisted_progress = new_progress
            last_persisted_message = status_msg

    try:
        await runtime.pull_model(model, update_progress)
        model_registry.mark_pull_job_completed(
            job_id=job_id,
            message="Model download completed.",
            progress=100.0,
        )
        model_registry.prune_terminal_pull_jobs()

        # Automatic post-pull registry reconciliation (Milestone 109 Phase 109D)
        try:
            runtime_name = getattr(runtime, "runtime_name", "ollama")
            discovered_models = await runtime.list_models()
            model_registry.sync_runtime_models(
                runtime=runtime_name,
                runtime_models=discovered_models,
            )
        except Exception as sync_exc:
            logger.error(
                "Registry reconciliation failed after successful pull of model '%s': %s",
                model,
                sync_exc,
                exc_info=True,
            )
    except Exception as exc:
        error_text = str(exc) or "Model download failed."
        model_registry.mark_pull_job_failed(
            job_id=job_id,
            error_message=error_text,
            message=error_text,
        )
        model_registry.prune_terminal_pull_jobs()


async def recover_stale_pull_jobs(
    runtime: RuntimeAdapter | None = None,
) -> list[dict[str, Any]]:
    """
    Startup reconciliation of pull jobs left in 'queued' or 'downloading' status.

    Bounded: performs at most one list_models() discovery call across all stale jobs.
    If model is found installed in runtime: marks job 'completed'.
    If model is not found installed: marks job 'interrupted'.
    If runtime is offline or inspection fails: marks job 'interrupted' without claiming model failed.
    Never blocks or prevents application startup.
    """
    active_jobs = model_registry.list_active_pull_jobs()
    if not active_jobs:
        return []

    reconciled: list[dict[str, Any]] = []

    if runtime is None:
        for job in active_jobs:
            updated = model_registry.mark_pull_job_interrupted(
                job_id=job["id"],
                message=(
                    "Download interrupted: backend restarted and runtime was not configured. "
                    "Final runtime installation state could not be confirmed."
                ),
                error_message="Runtime unavailable during restart recovery.",
            )
            if updated:
                reconciled.append(updated)
        model_registry.prune_terminal_pull_jobs()
        return reconciled

    try:
        installed_models = await runtime.list_models()
        installed_names = {
            name
            for item in installed_models
            for name in (item.get("name"), item.get("model"))
            if isinstance(name, str)
        }
        for job in active_jobs:
            if job["model"] in installed_names:
                updated = model_registry.mark_pull_job_completed(
                    job_id=job["id"],
                    message="Model found installed after backend restart.",
                    progress=100.0,
                )
            else:
                updated = model_registry.mark_pull_job_interrupted(
                    job_id=job["id"],
                    message=(
                        "Download interrupted: backend restarted while pull was in progress. "
                        "Model was not confirmed installed."
                    ),
                    error_message="Worker interrupted by backend restart.",
                )
            if updated:
                reconciled.append(updated)

        # Automatic registry reconciliation for models confirmed installed during recovery
        try:
            runtime_name = getattr(runtime, "runtime_name", "ollama")
            model_registry.sync_runtime_models(
                runtime=runtime_name,
                runtime_models=installed_models,
            )
        except Exception as sync_exc:
            logger.error(
                "Registry reconciliation failed during startup recovery: %s",
                sync_exc,
                exc_info=True,
            )

    except (RuntimeConnectionError, RuntimeTimeoutError, RuntimeResponseError, Exception) as exc:
        logger.warning("Runtime unreachable during pull job recovery: %s", exc)
        for job in active_jobs:
            updated = model_registry.mark_pull_job_interrupted(
                job_id=job["id"],
                message=(
                    "Download interrupted: backend restarted and runtime could not be inspected. "
                    "Final runtime installation state could not be confirmed."
                ),
                error_message=f"Runtime inspection failed during recovery: {exc}",
            )
            if updated:
                reconciled.append(updated)

    model_registry.prune_terminal_pull_jobs()
    return reconciled
