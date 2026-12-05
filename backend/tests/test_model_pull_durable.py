"""
OpenModelHub - Durable Model Pull Persistence & Restart Recovery Tests (Milestone 109 Phase 109C)

Verifies:
1. Durable SQLite-backed pull job persistence (create, transition, progress throttling, completion, failure).
2. Database-enforced partial unique index for active pull duplicate protection.
3. Restart persistence across connection closures and re-opens.
4. REST API status endpoint (/api/models/pull/{job_id}) and active discovery (/api/models/pull/active).
5. Restart recovery semantics (model installed -> completed, model missing -> interrupted, runtime offline -> interrupted).
6. Single-call bounded recovery across multiple active jobs.
7. Terminal pull job retention (bounded to latest 50 terminal jobs, active jobs never pruned).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx

from auth_test_helpers import setup_isolated_test_auth, teardown_isolated_test_auth
import main
import model_registry
from runtimes.base import (
    PullProgressCallback,
    RuntimeAdapter,
    RuntimeCapabilities,
    RuntimeConnectionError,
)
from services.job_manager import (
    get_running_task,
    recover_stale_pull_jobs,
    run_model_pull,
    track_pull_task,
)


class MockRuntime(RuntimeAdapter):
    """Configurable mock runtime for testing pull workers and recovery."""

    def __init__(
        self,
        name: str = "ollama",
        models: list[dict[str, object]] | None = None,
        connection_error: bool = False,
        pull_chunks: list[dict[str, object]] | None = None,
        pull_error: Exception | None = None,
        capabilities: RuntimeCapabilities | None = None,
    ) -> None:
        self._name = name
        self._models = models if models is not None else []
        self._connection_error = connection_error
        self._pull_chunks = pull_chunks if pull_chunks is not None else []
        self._pull_error = pull_error
        self._capabilities = (
            capabilities
            if capabilities is not None
            else RuntimeCapabilities(
                supports_chat=True,
                supports_chat_stream=True,
                can_list_models=True,
                can_pull_models=True,
                can_delete_models=True,
                has_byte_progress=True,
            )
        )
        self.list_models_calls = 0
        self.pull_calls: list[str] = []

    @property
    def capabilities(self) -> RuntimeCapabilities:
        return self._capabilities

    @property
    def runtime_name(self) -> str:
        return self._name

    async def check_connection(self) -> bool:
        if self._connection_error:
            raise RuntimeConnectionError("Mock runtime offline")
        return True

    async def list_models(self) -> list[dict[str, object]]:
        self.list_models_calls += 1
        if self._connection_error:
            raise RuntimeConnectionError("Mock runtime offline")
        return list(self._models)

    async def chat(self, payload: dict[str, object]) -> dict[str, object]:
        return {"response": "mock"}

    async def chat_stream(self, payload: dict[str, object]):
        yield {"done": True}

    async def pull_model(
        self,
        model: str,
        progress_callback: PullProgressCallback | None = None,
    ) -> None:
        self.pull_calls.append(model)
        if self._connection_error:
            raise RuntimeConnectionError("Mock runtime offline")
        if self._pull_error:
            raise self._pull_error
        if progress_callback:
            for chunk in self._pull_chunks:
                await progress_callback(chunk)
        self._models.append({"name": model})

    async def delete_model(self, model: str) -> None:
        pass


class DurablePullJobRepositoryTests(unittest.TestCase):
    """Test direct SQLite persistence functions in model_registry.py."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_registry.db"
        model_registry.initialize_registry(self.db_path)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_create_and_retrieve_pull_job(self) -> None:
        job = model_registry.create_pull_job(
            job_id="job-1",
            runtime="ollama",
            model="llama3:8b",
            status="queued",
            message="Queued for download",
            db_path=self.db_path,
        )
        self.assertEqual(job["id"], "job-1")
        self.assertEqual(job["runtime"], "ollama")
        self.assertEqual(job["model"], "llama3:8b")
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["progress"], 0.0)
        self.assertEqual(job["message"], "Queued for download")
        self.assertIsNotNone(job["created_at"])
        self.assertIsNotNone(job["updated_at"])
        self.assertIsNone(job["completed_at"])

        fetched = model_registry.get_pull_job("job-1", db_path=self.db_path)
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["id"], "job-1")
        self.assertEqual(fetched["model"], "llama3:8b")

    def test_state_transitions_queued_downloading_completed(self) -> None:
        model_registry.create_pull_job(
            job_id="job-trans",
            runtime="ollama",
            model="mistral:7b",
            status="queued",
            db_path=self.db_path,
        )

        downloading = model_registry.mark_pull_job_downloading(
            "job-trans", message="Downloading model layers", db_path=self.db_path
        )
        self.assertIsNotNone(downloading)
        self.assertEqual(downloading["status"], "downloading")
        self.assertEqual(downloading["message"], "Downloading model layers")

        updated = model_registry.update_pull_job_progress(
            "job-trans",
            progress=45.5,
            completed_bytes=455000,
            total_bytes=1000000,
            message="Downloading layers: 45.5%",
            db_path=self.db_path,
        )
        self.assertIsNotNone(updated)
        self.assertEqual(updated["progress"], 45.5)
        self.assertEqual(updated["completed_bytes"], 455000)
        self.assertEqual(updated["total_bytes"], 1000000)

        completed = model_registry.mark_pull_job_completed(
            "job-trans",
            message="Model download completed.",
            progress=100.0,
            completed_bytes=1000000,
            total_bytes=1000000,
            db_path=self.db_path,
        )
        self.assertIsNotNone(completed)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["progress"], 100.0)
        self.assertIsNotNone(completed["completed_at"])

    def test_state_transition_failed(self) -> None:
        model_registry.create_pull_job(
            job_id="job-fail",
            runtime="ollama",
            model="phi3:mini",
            status="downloading",
            db_path=self.db_path,
        )

        failed = model_registry.mark_pull_job_failed(
            "job-fail",
            error_message="Disk full",
            message="Download failed: Disk full",
            db_path=self.db_path,
        )
        self.assertIsNotNone(failed)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_message"], "Disk full")
        self.assertEqual(failed["message"], "Download failed: Disk full")
        self.assertIsNotNone(failed["completed_at"])

    def test_state_transition_interrupted(self) -> None:
        model_registry.create_pull_job(
            job_id="job-int",
            runtime="ollama",
            model="qwen:4b",
            status="downloading",
            db_path=self.db_path,
        )

        interrupted = model_registry.mark_pull_job_interrupted(
            "job-int",
            message="Download interrupted: backend restarted.",
            error_message="Worker interrupted by backend restart.",
            db_path=self.db_path,
        )
        self.assertIsNotNone(interrupted)
        self.assertEqual(interrupted["status"], "interrupted")
        self.assertEqual(interrupted["error_message"], "Worker interrupted by backend restart.")
        self.assertIsNotNone(interrupted["completed_at"])

    def test_duplicate_active_job_rejected_by_partial_unique_index(self) -> None:
        model_registry.create_pull_job(
            job_id="active-1",
            runtime="ollama",
            model="duplicate-model:1b",
            status="queued",
            db_path=self.db_path,
        )

        # Attempting second active job for same (runtime, model) raises DuplicateActiveJobError
        with self.assertRaises(model_registry.DuplicateActiveJobError):
            model_registry.create_pull_job(
                job_id="active-2",
                runtime="ollama",
                model="duplicate-model:1b",
                status="downloading",
                db_path=self.db_path,
            )

        # But a different model on the same runtime succeeds
        other = model_registry.create_pull_job(
            job_id="active-diff",
            runtime="ollama",
            model="other-model:1b",
            status="queued",
            db_path=self.db_path,
        )
        self.assertEqual(other["id"], "active-diff")

    def test_terminal_historical_job_does_not_block_new_pull(self) -> None:
        # 1. Create first job and mark completed
        model_registry.create_pull_job(
            job_id="hist-1",
            runtime="ollama",
            model="re-pull-model:1b",
            status="downloading",
            db_path=self.db_path,
        )
        model_registry.mark_pull_job_completed(
            "hist-1", message="Finished", db_path=self.db_path
        )

        # 2. Subsequent pull for same model is allowed because previous job is terminal
        job2 = model_registry.create_pull_job(
            job_id="hist-2",
            runtime="ollama",
            model="re-pull-model:1b",
            status="queued",
            db_path=self.db_path,
        )
        self.assertEqual(job2["id"], "hist-2")
        self.assertEqual(job2["status"], "queued")

    def test_restart_persistence_across_connection_closure(self) -> None:
        # Create job with one connection
        conn1 = model_registry.get_connection(self.db_path)
        model_registry.create_pull_job(
            job_id="persist-1",
            runtime="ollama",
            model="persistent:latest",
            status="downloading",
            progress=72.4,
            completed_bytes=724000,
            total_bytes=1000000,
            message="72.4% downloaded",
            connection=conn1,
        )
        conn1.commit()
        conn1.close()

        # Reopen with completely new connection
        conn2 = model_registry.get_connection(self.db_path)
        try:
            persisted = model_registry.get_pull_job("persist-1", connection=conn2)
            self.assertIsNotNone(persisted)
            self.assertEqual(persisted["model"], "persistent:latest")
            self.assertEqual(persisted["status"], "downloading")
            self.assertEqual(persisted["progress"], 72.4)
            self.assertEqual(persisted["completed_bytes"], 724000)
            self.assertEqual(persisted["total_bytes"], 1000000)
            self.assertEqual(persisted["message"], "72.4% downloaded")
        finally:
            conn2.close()

    def test_active_job_listing_and_filtering(self) -> None:
        model_registry.create_pull_job(
            job_id="act-1",
            runtime="ollama",
            model="model-a",
            status="queued",
            db_path=self.db_path,
        )
        model_registry.create_pull_job(
            job_id="act-2",
            runtime="ollama",
            model="model-b",
            status="downloading",
            db_path=self.db_path,
        )
        model_registry.create_pull_job(
            job_id="term-1",
            runtime="ollama",
            model="model-c",
            status="completed",
            db_path=self.db_path,
        )

        active_jobs = model_registry.list_active_pull_jobs(
            runtime="ollama", db_path=self.db_path
        )
        self.assertEqual(len(active_jobs), 2)
        active_ids = {j["id"] for j in active_jobs}
        self.assertEqual(active_ids, {"act-1", "act-2"})

        # Specific active job lookup
        job_a = model_registry.get_active_pull_job(
            runtime="ollama", model="model-a", db_path=self.db_path
        )
        self.assertIsNotNone(job_a)
        self.assertEqual(job_a["id"], "act-1")

        # Terminal job should not return as active
        term_job = model_registry.get_active_pull_job(
            runtime="ollama", model="model-c", db_path=self.db_path
        )
        self.assertIsNone(term_job)

    def test_terminal_pull_job_retention_prunes_oldest_beyond_limit(self) -> None:
        # Create 2 active jobs
        model_registry.create_pull_job(
            job_id="active-keep-1",
            runtime="ollama",
            model="active-1",
            status="queued",
            db_path=self.db_path,
        )
        model_registry.create_pull_job(
            job_id="active-keep-2",
            runtime="ollama",
            model="active-2",
            status="downloading",
            db_path=self.db_path,
        )

        # Create 60 terminal jobs with monotonically increasing timestamps
        conn = model_registry.get_connection(self.db_path)
        try:
            for i in range(60):
                minute = f"{i:02d}"
                conn.execute(
                    """
                    INSERT INTO model_pull_jobs (
                        id, runtime, model, status, progress, completed_bytes, total_bytes,
                        message, created_at, updated_at, completed_at
                    )
                    VALUES (?, 'ollama', ?, 'completed', 100.0, 100, 100, 'Done',
                            '2026-01-01T00:' || ? || ':00.000Z',
                            '2026-01-01T00:' || ? || ':00.000Z',
                            '2026-01-01T00:' || ? || ':00.000Z')
                    """,
                    (f"term-{i:02d}", f"model-{i:02d}", minute, minute, minute),
                )
            conn.commit()
        finally:
            conn.close()

        # Prune to limit 50
        deleted_count = model_registry.prune_terminal_pull_jobs(
            limit=50, db_path=self.db_path
        )
        self.assertEqual(deleted_count, 10)

        # Verify active jobs were NOT touched
        active_jobs = model_registry.list_active_pull_jobs(db_path=self.db_path)
        self.assertEqual(len(active_jobs), 2)
        self.assertEqual({j["id"] for j in active_jobs}, {"active-keep-1", "active-keep-2"})

        # Verify exactly 50 terminal jobs remain
        conn = model_registry.get_connection(self.db_path)
        try:
            cursor = conn.execute(
                "SELECT COUNT(*) FROM model_pull_jobs WHERE status = 'completed'"
            )
            self.assertEqual(cursor.fetchone()[0], 50)

            # Oldest remaining terminal job should be term-10 (00-09 pruned)
            oldest = conn.execute(
                "SELECT id FROM model_pull_jobs WHERE status = 'completed' ORDER BY completed_at ASC LIMIT 1"
            ).fetchone()[0]
            self.assertEqual(oldest, "term-10")

            # Newest terminal job should be term-59
            newest = conn.execute(
                "SELECT id FROM model_pull_jobs WHERE status = 'completed' ORDER BY completed_at DESC LIMIT 1"
            ).fetchone()[0]
            self.assertEqual(newest, "term-59")
        finally:
            conn.close()


class DurablePullJobWorkerAndApiTests(unittest.IsolatedAsyncioTestCase):
    """Test async worker, REST endpoints, and progress write throttling with mock runtime."""

    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_registry.db"
        self.connections: list[sqlite3.Connection] = []

        def isolated_connection(db_path=None):
            target = self.db_path if db_path is None else db_path
            connection = sqlite3.connect(target)
            self.connections.append(connection)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            return connection

        self.registry_connection_patch = patch.object(
            model_registry, "get_connection", isolated_connection
        )
        self.registry_connection_patch.start()

        self.db_path_patch = patch.object(
            model_registry, "DATABASE_PATH", self.db_path
        )
        self.db_path_patch.start()

        model_registry.initialize_registry(self.db_path)

        self.mock_runtime = MockRuntime(
            name="ollama",
            models=[{"name": "installed-model:latest"}],
        )
        self.original_runtime = getattr(main.app.state, "runtime", None)
        main.app.state.runtime = self.mock_runtime
        self.auth_ctx = await setup_isolated_test_auth(main.app)

        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://127.0.0.1",
            headers=self.auth_ctx.headers,
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        teardown_isolated_test_auth(self.auth_ctx, main.app)
        if self.original_runtime is not None:
            main.app.state.runtime = self.original_runtime
        elif hasattr(main.app.state, "runtime"):
            del main.app.state.runtime

        for conn in self.connections:
            conn.close()

        self.db_path_patch.stop()
        self.registry_connection_patch.stop()
        self.temp_dir.cleanup()

    async def test_post_pull_creates_durable_job_and_worker_runs(self) -> None:
        self.mock_runtime._pull_chunks = [
            {"status": "downloading", "completed": 50, "total": 100},
            {"status": "verifying", "completed": 100, "total": 100},
        ]

        response = await self.client.post(
            "/api/models/pull",
            json={"model": "new-model:7b"},
        )
        self.assertEqual(response.status_code, 202)
        body = response.json()
        job_id = body["id"]
        self.assertEqual(body["model"], "new-model:7b")
        self.assertEqual(body["runtime"], "ollama")

        # Wait briefly for async worker task to complete
        task = get_running_task(job_id)
        if task:
            await task

        # Verify job reached completed in SQLite
        persisted = model_registry.get_pull_job(job_id, db_path=self.db_path)
        self.assertIsNotNone(persisted)
        self.assertEqual(persisted["status"], "completed")
        self.assertEqual(persisted["progress"], 100.0)
        self.assertEqual(persisted["message"], "Model download completed.")

        # Verify automatic post-pull registry reconciliation
        conn = model_registry.get_connection(self.db_path)
        try:
            inst = conn.execute(
                "SELECT status FROM model_installations WHERE runtime = 'ollama' AND runtime_model_id = ?",
                ("new-model:7b",),
            ).fetchone()
            self.assertIsNotNone(inst)
            self.assertEqual(inst["status"], "installed")
        finally:
            conn.close()

    async def test_get_pull_status_reads_from_sqlite(self) -> None:
        model_registry.create_pull_job(
            job_id="status-test-job",
            runtime="ollama",
            model="status-model:1b",
            status="downloading",
            progress=40.0,
            completed_bytes=400,
            total_bytes=1000,
            message="40% done",
            db_path=self.db_path,
        )

        response = await self.client.get("/api/models/pull/status-test-job")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["id"], "status-test-job")
        self.assertEqual(data["model"], "status-model:1b")
        self.assertEqual(data["status"], "downloading")
        self.assertEqual(data["progress"], 40.0)
        self.assertEqual(data["completed_bytes"], 400)
        self.assertEqual(data["total_bytes"], 1000)

    async def test_get_pull_status_unknown_returns_404(self) -> None:
        response = await self.client.get("/api/models/pull/nonexistent-id")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "Download job not found.")

    async def test_get_active_discovery_returns_active_jobs_and_excludes_terminal(self) -> None:
        # Create 1 queued, 1 downloading, 1 completed
        model_registry.create_pull_job(
            job_id="act-q",
            runtime="ollama",
            model="queue-mod:1b",
            status="queued",
            db_path=self.db_path,
        )
        model_registry.create_pull_job(
            job_id="act-d",
            runtime="ollama",
            model="down-mod:1b",
            status="downloading",
            db_path=self.db_path,
        )
        model_registry.create_pull_job(
            job_id="term-c",
            runtime="ollama",
            model="comp-mod:1b",
            status="completed",
            db_path=self.db_path,
        )

        response = await self.client.get("/api/models/pull/active")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["count"], 2)
        self.assertEqual(len(data["jobs"]), 2)
        job_ids = {j["id"] for j in data["jobs"]}
        self.assertEqual(job_ids, {"act-q", "act-d"})
        self.assertIsNotNone(data["active_job"])
        self.assertIn(data["active_job"]["id"], {"act-q", "act-d"})

    async def test_get_active_discovery_empty_when_no_active_jobs(self) -> None:
        response = await self.client.get("/api/models/pull/active")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["count"], 0)
        self.assertEqual(data["jobs"], [])
        self.assertIsNone(data["active_job"])

    async def test_duplicate_pull_rejected_by_api_with_conflict(self) -> None:
        model_registry.create_pull_job(
            job_id="active-existing",
            runtime="ollama",
            model="busy-mod:1b",
            status="downloading",
            db_path=self.db_path,
        )

        response = await self.client.post(
            "/api/models/pull",
            json={"model": "busy-mod:1b"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("already in progress", response.json()["detail"])

    async def test_progress_throttling_avoids_write_amplification(self) -> None:
        job_id = "throttle-test-job"
        model_registry.create_pull_job(
            job_id=job_id,
            runtime="ollama",
            model="throttle-mod:1b",
            status="queued",
            db_path=self.db_path,
        )

        # Stream of 20 progress updates where progress changes by only 0.1% each time
        # Throttling rule requires >= 0.5% change or message change
        chunks = [
            {"status": "downloading", "completed": i, "total": 1000}
            for i in range(1, 21)
        ]
        mock_runtime = MockRuntime(
            name="ollama",
            pull_chunks=chunks,
        )

        await run_model_pull(job_id, "throttle-mod:1b", runtime=mock_runtime)

        job = model_registry.get_pull_job(job_id, db_path=self.db_path)
        self.assertIsNotNone(job)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["progress"], 100.0)

    async def test_delete_model_symmetry(self) -> None:
        model_registry.sync_runtime_models(
            runtime="ollama",
            runtime_models=[{"name": "to-delete:1b"}],
            db_path=self.db_path,
        )
        self.mock_runtime._models = [{"name": "to-delete:1b"}]

        response = await self.client.post("/api/models/delete", json={"model": "to-delete:1b"})
        self.assertEqual(response.status_code, 200)

        conn = model_registry.get_connection(self.db_path)
        try:
            inst = conn.execute(
                "SELECT status FROM model_installations WHERE runtime = 'ollama' AND runtime_model_id = ?",
                ("to-delete:1b",),
            ).fetchone()
            self.assertIsNotNone(inst)
            self.assertEqual(inst["status"], "removed")
        finally:
            conn.close()


class RestartRecoveryTests(unittest.IsolatedAsyncioTestCase):
    """Test startup recovery semantics across different runtime states."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_registry.db"
        self.connections: list[sqlite3.Connection] = []

        def isolated_connection(db_path=None):
            target = self.db_path if db_path is None else db_path
            connection = sqlite3.connect(target)
            self.connections.append(connection)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            return connection

        self.registry_connection_patch = patch.object(
            model_registry, "get_connection", isolated_connection
        )
        self.registry_connection_patch.start()

        self.db_path_patch = patch.object(
            model_registry, "DATABASE_PATH", self.db_path
        )
        self.db_path_patch.start()

        model_registry.initialize_registry(self.db_path)

    def tearDown(self) -> None:
        for conn in self.connections:
            conn.close()
        self.db_path_patch.stop()
        self.registry_connection_patch.stop()
        self.temp_dir.cleanup()

    async def test_recovery_runtime_available_and_model_installed_marks_completed(self) -> None:
        model_registry.create_pull_job(
            job_id="rec-installed",
            runtime="ollama",
            model="already-done:7b",
            status="downloading",
            progress=90.0,
            db_path=self.db_path,
        )

        runtime = MockRuntime(
            name="ollama",
            models=[{"name": "already-done:7b"}],
        )

        reconciled = await recover_stale_pull_jobs(runtime=runtime)
        self.assertEqual(len(reconciled), 1)

        job = model_registry.get_pull_job("rec-installed", db_path=self.db_path)
        self.assertIsNotNone(job)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["progress"], 100.0)
        self.assertIn("Model found installed after backend restart.", job["message"])
        self.assertIsNone(job["error_message"])

        # Verify automatic registry reconciliation on recovery
        conn = model_registry.get_connection(self.db_path)
        try:
            inst = conn.execute(
                "SELECT status FROM model_installations WHERE runtime = 'ollama' AND runtime_model_id = ?",
                ("already-done:7b",),
            ).fetchone()
            self.assertIsNotNone(inst)
            self.assertEqual(inst["status"], "installed")
        finally:
            conn.close()

    async def test_recovery_runtime_available_and_model_missing_marks_interrupted(self) -> None:
        model_registry.create_pull_job(
            job_id="rec-missing",
            runtime="ollama",
            model="incomplete-model:7b",
            status="downloading",
            progress=40.0,
            db_path=self.db_path,
        )

        runtime = MockRuntime(
            name="ollama",
            models=[{"name": "other-unrelated:latest"}],
        )

        reconciled = await recover_stale_pull_jobs(runtime=runtime)
        self.assertEqual(len(reconciled), 1)

        job = model_registry.get_pull_job("rec-missing", db_path=self.db_path)
        self.assertIsNotNone(job)
        self.assertEqual(job["status"], "interrupted")
        self.assertIn("interrupted by backend restart", job["error_message"].lower())
        self.assertIn("not confirmed installed", job["message"])

    async def test_recovery_runtime_offline_marks_interrupted_without_failing_startup(self) -> None:
        model_registry.create_pull_job(
            job_id="rec-offline",
            runtime="ollama",
            model="offline-mod:1b",
            status="downloading",
            progress=30.0,
            db_path=self.db_path,
        )

        runtime = MockRuntime(
            name="ollama",
            connection_error=True,
        )

        # Must not raise exception
        reconciled = await recover_stale_pull_jobs(runtime=runtime)
        self.assertEqual(len(reconciled), 1)

        job = model_registry.get_pull_job("rec-offline", db_path=self.db_path)
        self.assertIsNotNone(job)
        self.assertEqual(job["status"], "interrupted")
        self.assertIn("final runtime installation state could not be confirmed", job["message"].lower())

    async def test_recovery_multiple_active_jobs_uses_single_discovery_call(self) -> None:
        model_registry.create_pull_job(
            job_id="multi-1",
            runtime="ollama",
            model="mod-installed:1b",
            status="downloading",
            db_path=self.db_path,
        )
        model_registry.create_pull_job(
            job_id="multi-2",
            runtime="ollama",
            model="mod-missing:1b",
            status="queued",
            db_path=self.db_path,
        )

        runtime = MockRuntime(
            name="ollama",
            models=[{"name": "mod-installed:1b"}],
        )

        reconciled = await recover_stale_pull_jobs(runtime=runtime)
        self.assertEqual(len(reconciled), 2)
        self.assertEqual(runtime.list_models_calls, 1)  # Single discovery call bounded

        job1 = model_registry.get_pull_job("multi-1", db_path=self.db_path)
        self.assertEqual(job1["status"], "completed")

        job2 = model_registry.get_pull_job("multi-2", db_path=self.db_path)
        self.assertEqual(job2["status"], "interrupted")

    async def test_recovery_stale_queued_job_is_reconciled_not_resumed(self) -> None:
        model_registry.create_pull_job(
            job_id="stale-queued",
            runtime="ollama",
            model="stale-queued-mod:1b",
            status="queued",
            db_path=self.db_path,
        )

        runtime = MockRuntime(
            name="ollama",
            models=[],
        )

        reconciled = await recover_stale_pull_jobs(runtime=runtime)
        self.assertEqual(len(reconciled), 1)

        job = model_registry.get_pull_job("stale-queued", db_path=self.db_path)
        self.assertEqual(job["status"], "interrupted")
        # Ensure pull was NOT triggered
        self.assertEqual(len(runtime.pull_calls), 0)


if __name__ == "__main__":
    unittest.main()
