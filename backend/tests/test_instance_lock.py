"""
OpenModelHub - Single-Instance Data Directory Lock Tests (Milestone 113 Phase 113S-3)

Verifies OS-level single-instance protection (`DataDirInstanceLock`), fail-closed
storage/symlink/ACL validation, FastAPI lifespan acquisition/release ordering,
multi-process contention and crash recovery, and auth/runtime lifecycle integrity
using isolated temporary directories and synthetic test state.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
from pathlib import Path
import queue
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx

BACKEND_DIR = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from isolation_bootstrap import (
    bootstrap_isolated_test_env,
    capture_production_file_hashes,
    isolated_subprocess_env,
    verify_production_files_unchanged,
)

bootstrap_isolated_test_env()

import config
from config import (
    ENV_DATA_DIR,
    ENV_REQUIRE_ISOLATED_DATA_DIR,
    PRODUCTION_DATA_DIR,
    DataDirConfigError,
    IsolationViolationError,
)
import conversation_storage
import main
import model_registry
from services.auth_service import AuthService, AuthStateError, InvalidSessionError
from services.instance_lock import DataDirInstanceLock, INSTANCE_LOCK_FILENAME, InstanceLockError
from services.runtime_service import RuntimeService


_SECRET_TERMS = ("owner_token", "signing_key", "token_hash", "token_salt", "Authorization")


def _spawn_python_holder(code: str, *, data_dir: Path, extra_env: dict[str, str] | None = None) -> subprocess.Popen[str]:
    env = isolated_subprocess_env(data_dir=data_dir, require_isolated="1")
    if extra_env:
        env.update(extra_env)
    return subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=str(BACKEND_DIR),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _read_ready_json(proc: subprocess.Popen[str], timeout: float = 15.0) -> dict[str, object]:
    assert proc.stdout is not None
    result_queue: queue.Queue[str] = queue.Queue(maxsize=1)

    def _reader() -> None:
        try:
            assert proc.stdout is not None
            result_queue.put(proc.stdout.readline())
        except Exception:
            result_queue.put("")

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()
    try:
        deadline_line = result_queue.get(timeout=timeout)
    except queue.Empty as exc:
        proc.kill()
        out_rest, err_rest = proc.communicate(timeout=5)
        raise AssertionError(
            f"Subprocess timed out waiting for READY handshake: stdout={out_rest!r} stderr={err_rest!r}"
        ) from exc

    if not deadline_line:
        stderr_tail = proc.stderr.read() if proc.stderr else ""
        raise AssertionError(
            f"Subprocess exited before READY handshake (rc={proc.poll()}): {stderr_tail}"
        )
    return json.loads(deadline_line.strip())


def _read_lockfile_text(lock_path: Path) -> str:
    """
    Read lockfile JSON text safely even while Windows mandatory byte-range lock holds byte 0.
    """
    fd = os.open(str(lock_path), os.O_RDONLY)
    try:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            raw = os.read(fd, 4096)
        except OSError:
            os.lseek(fd, 1, os.SEEK_SET)
            raw = b" " + os.read(fd, 4096)
        return raw.decode("utf-8")
    finally:
        os.close(fd)


def _stop_holder_cleanly(proc: subprocess.Popen[str]) -> tuple[int, str, str]:
    try:
        if proc.stdin:
            try:
                proc.stdin.write("STOP\n")
                proc.stdin.flush()
                proc.stdin.close()
            except OSError:
                pass
        stdout_rest, stderr_rest = proc.communicate(timeout=15)
        return proc.returncode, stdout_rest, stderr_rest
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


class InstanceLockTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._prod_before = capture_production_file_hashes()
        self.temp_dir = tempfile.TemporaryDirectory(prefix="omh_lock_test_")
        self.root = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        try:
            self.temp_dir.cleanup()
        except OSError:
            shutil.rmtree(self.root, ignore_errors=True)
        verify_production_files_unchanged(self._prod_before)

    # 1. Exclusive ownership across independent subprocesses & different-dir concurrency
    def test_exclusive_ownership_and_different_dir_concurrency(self) -> None:
        dir_a = self.root / "dir_a"
        dir_b = self.root / "dir_b"

        holder_code = """
import json, sys
from services.instance_lock import DataDirInstanceLock
lock = DataDirInstanceLock().acquire()
print(json.dumps({"status": "READY", "pid": lock.metadata["pid"], "lock": str(lock.lock_path)}), flush=True)
sys.stdin.readline()
lock.release()
print("RELEASED_CLEAN", flush=True)
"""
        proc_a = _spawn_python_holder(holder_code, data_dir=dir_a)
        proc_b = None
        try:
            ready_a = _read_ready_json(proc_a)
            self.assertEqual(ready_a["status"], "READY")
            holder_pid = int(ready_a["pid"])
            lock_path_a = dir_a / INSTANCE_LOCK_FILENAME
            self.assertTrue(lock_path_a.is_file())

            # Second independent process targeting dir_a must fail immediately with InstanceLockError
            contend_code = """
import sys
from services.instance_lock import DataDirInstanceLock, InstanceLockError
try:
    DataDirInstanceLock().acquire()
except InstanceLockError as exc:
    print(f"LOCK_ERROR:{exc}", flush=True)
    sys.exit(42)
raise AssertionError("Contending process unexpectedly acquired held lock")
"""
            proc_contend = subprocess.run(
                [sys.executable, "-c", contend_code],
                cwd=str(BACKEND_DIR),
                env=isolated_subprocess_env(data_dir=dir_a, require_isolated="1"),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc_contend.returncode, 42, proc_contend.stderr)
            self.assertIn("LOCK_ERROR:", proc_contend.stdout)
            self.assertIn(".openmodelhub.lock", proc_contend.stdout)
            self.assertIn(f"holding_pid={holder_pid}", proc_contend.stdout)

            # Separate process targeting dir_b runs concurrently without interference
            proc_b = _spawn_python_holder(holder_code, data_dir=dir_b)
            ready_b = _read_ready_json(proc_b)
            self.assertEqual(ready_b["status"], "READY")
            self.assertNotEqual(ready_b["pid"], holder_pid)
            self.assertTrue((dir_b / INSTANCE_LOCK_FILENAME).is_file())

            # Holder A remained healthy & undisturbed while B held dir_b and contend failed on dir_a
            self.assertIsNone(proc_a.poll())
        finally:
            if proc_b is not None:
                rc_b, out_b, err_b = _stop_holder_cleanly(proc_b)
                self.assertEqual(rc_b, 0, err_b)
                self.assertIn("RELEASED_CLEAN", out_b)
            rc_a, out_a, err_a = _stop_holder_cleanly(proc_a)
            self.assertEqual(rc_a, 0, err_a)
            self.assertIn("RELEASED_CLEAN", out_a)

        # After holder A cleanly exited, a third process acquires dir_a cleanly (lockfile preserved on disk)
        self.assertTrue((dir_a / INSTANCE_LOCK_FILENAME).is_file())
        reacquire = subprocess.run(
            [
                sys.executable,
                "-c",
                "from services.instance_lock import DataDirInstanceLock\nwith DataDirInstanceLock() as l:\n    assert l.is_locked\nprint('OK')\n",
            ],
            cwd=str(BACKEND_DIR),
            env=isolated_subprocess_env(data_dir=dir_a, require_isolated="1"),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(reacquire.returncode, 0, reacquire.stderr)
        self.assertIn("OK", reacquire.stdout)

    # 2. Failed contending lifespan does NOT create DB/auth/config files in locked data_dir
    def test_failed_second_lifespan_leaves_no_partial_db_or_auth_artifacts(self) -> None:
        iso_dir = self.root / "locked_empty"
        iso_dir.mkdir()

        # Process 1 holds raw DataDirInstanceLock BEFORE creating DB/auth files
        holder_code = """
import json, sys
from services.instance_lock import DataDirInstanceLock
with DataDirInstanceLock() as lock:
    print(json.dumps({"status": "READY", "pid": lock.metadata["pid"]}), flush=True)
    sys.stdin.readline()
"""
        holder = _spawn_python_holder(holder_code, data_dir=iso_dir)
        try:
            ready = _read_ready_json(holder)
            self.assertEqual(ready["status"], "READY")
            lock_text_before = _read_lockfile_text(iso_dir / INSTANCE_LOCK_FILENAME)

            contender_code = """
import asyncio, sys
import main
from services.instance_lock import InstanceLockError
async def run():
    try:
        async with main.lifespan(main.app):
            raise AssertionError("Second lifespan unexpectedly entered")
    except InstanceLockError as exc:
        print("CONTEND_BLOCKED:", type(exc).__name__)
        sys.exit(0)
asyncio.run(run())
"""
            res = subprocess.run(
                [sys.executable, "-c", contender_code],
                cwd=str(BACKEND_DIR),
                env=isolated_subprocess_env(data_dir=iso_dir, require_isolated="1"),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("CONTEND_BLOCKED: InstanceLockError", res.stdout)

            # Contender did NOT touch databases, auth secrets, or config
            for forbidden_artifact in (
                "model_registry.db",
                "conversations.db",
                "auth.json",
                ".owner_token",
                "config.json",
            ):
                self.assertFalse((iso_dir / forbidden_artifact).exists(), forbidden_artifact)

            self.assertEqual(_read_lockfile_text(iso_dir / INSTANCE_LOCK_FILENAME), lock_text_before)
        finally:
            _stop_holder_cleanly(holder)

        # Verify holder's lockfile metadata survived contender attempts cleanly
        parsed = json.loads((iso_dir / INSTANCE_LOCK_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(parsed["pid"], ready["pid"])

    # 3. Same-instance re-acquire, idempotent release, and lockfile non-deletion
    def test_same_process_contention_double_acquire_and_idempotent_release(self) -> None:
        iso_dir = self.root / "same_proc"
        lock1 = DataDirInstanceLock(data_dir=iso_dir)
        lock2 = DataDirInstanceLock(data_dir=iso_dir)

        lock1.acquire()
        self.assertTrue(lock1.is_locked)
        try:
            with self.assertRaises(InstanceLockError):
                lock1.acquire()
            with self.assertRaises(InstanceLockError):
                lock2.acquire()
            self.assertFalse(lock2.is_locked)
        finally:
            lock1.release()

        self.assertFalse(lock1.is_locked)
        # Idempotent repeated release() must succeed cleanly and preserve lockfile on disk
        lock1.release()
        lock1.release()
        self.assertTrue((iso_dir / INSTANCE_LOCK_FILENAME).is_file())

        lock2.acquire()
        self.assertTrue(lock2.is_locked)
        lock2.release()

    # 4. Abrupt SIGKILL / TerminateProcess crash recovery in real subprocesses
    def test_crash_recovery_after_sigkill_without_lockfile_deletion(self) -> None:
        iso_dir = self.root / "crash_recovery"

        crasher_code = """
import asyncio, json
import main
import conversation_storage as storage
async def run():
    async with main.lifespan(main.app):
        conn = storage.get_connection()
        try:
            conv = storage.create_conversation(conn, model="llama3", title="InFlight")
            op = storage.start_generation_operation(
                conn,
                operation_id="op-crash-recovery-1",
                conversation_id=conv["id"],
                model="llama3",
                user_prompt="hi",
            )
            op_id = op["operation_id"]
        finally:
            conn.close()
        lock = main.app.state.instance_lock
        print(json.dumps({"status": "READY", "pid": lock.metadata["pid"], "op_id": op_id}), flush=True)
        await asyncio.sleep(60)
asyncio.run(run())
"""
        proc = _spawn_python_holder(crasher_code, data_dir=iso_dir)
        try:
            ready = _read_ready_json(proc)
            self.assertEqual(ready["status"], "READY")
            crashed_pid = int(ready["pid"])
            op_id = str(ready["op_id"])

            # Hard-kill holding process without releasing lock cleanly
            proc.kill()
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)

        lock_file = iso_dir / INSTANCE_LOCK_FILENAME
        self.assertTrue(lock_file.is_file())

        # Immediate next startup acquires lock without manual lockfile cleanup AND recovers DB op
        recover_code = f"""
import asyncio, json
import main
import conversation_storage as storage
async def run():
    async with main.lifespan(main.app):
        conn = storage.get_connection()
        try:
            op = storage.get_generation_operation(conn, {op_id!r})
            assert op["status"] == "interrupted", op
        finally:
            conn.close()
        lock = main.app.state.instance_lock
        assert lock is not None and lock.is_locked
        print(json.dumps({{"recovered": True, "new_pid": lock.metadata["pid"]}}))
asyncio.run(run())
"""
        rec = subprocess.run(
            [sys.executable, "-c", recover_code],
            cwd=str(BACKEND_DIR),
            env=isolated_subprocess_env(data_dir=iso_dir, require_isolated="1"),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(rec.returncode, 0, rec.stderr)
        rec_info = json.loads(rec.stdout.strip().splitlines()[-1])
        self.assertTrue(rec_info["recovered"])
        self.assertNotEqual(rec_info["new_pid"], crashed_pid)

        final_meta = json.loads(lock_file.read_text(encoding="utf-8"))
        self.assertEqual(final_meta["pid"], rec_info["new_pid"])

    # 5. Stale live-PID or corrupt lockfile still acquires safely without unlink race
    def test_stale_live_pid_or_garbage_lockfile_overwritten_after_lock_acquire(self) -> None:
        iso_dir = self.root / "stale_metadata"
        iso_dir.mkdir()
        lock_file = iso_dir / INSTANCE_LOCK_FILENAME

        # Even if stale JSON contains our OWN live PID (os.getpid()) or garbage text,
        # OS advisory lock availability is authoritative (no unsafe PID liveness heuristic).
        lock_file.write_text(
            json.dumps({"pid": os.getpid(), "acquired_at": "2020-01-01T00:00:00Z"}),
            encoding="utf-8",
        )
        if os.name != "nt":
            os.chmod(lock_file, 0o600)

        with DataDirInstanceLock(data_dir=iso_dir) as lock:
            self.assertTrue(lock.is_locked)
            meta = json.loads(_read_lockfile_text(lock_file))
            self.assertEqual(meta["pid"], os.getpid())
            self.assertNotEqual(meta["acquired_at"], "2020-01-01T00:00:00Z")

        # Corrupt / non-JSON text inside pre-existing lockfile
        lock_file.write_bytes(b"\xff\xfeCORRUPT_GARBAGE_BYTES\x00")
        with DataDirInstanceLock(data_dir=iso_dir) as lock2:
            self.assertTrue(lock2.is_locked)
            meta2 = json.loads(_read_lockfile_text(lock_file))
            self.assertEqual(meta2["schema_version"], 1)
            self.assertEqual(meta2["pid"], os.getpid())

    # 6. Pre-lock/in-use metadata integrity, confidentiality, and restrictive permissions
    def test_lockfile_confidentiality_non_secret_content_and_broad_acl_rejection(self) -> None:
        iso_dir = self.root / "acl_checks"
        with DataDirInstanceLock(data_dir=iso_dir) as lock:
            raw_text = _read_lockfile_text(lock.lock_path)
            parsed = json.loads(raw_text)
            self.assertEqual(
                set(parsed.keys()),
                {"schema_version", "pid", "acquired_at", "platform"},
            )
            self.assertEqual(parsed["pid"], os.getpid())
            for term in _SECRET_TERMS:
                self.assertNotIn(term, raw_text)

            if os.name == "nt":
                acl_proc = subprocess.run(
                    ["icacls", str(lock.lock_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(acl_proc.returncode, 0)
                acl_lower = acl_proc.stdout.lower()
                for forbidden in ("everyone:", "builtin\\users:", "authenticated users:"):
                    self.assertNotIn(forbidden, acl_lower)
            else:
                self.assertEqual(os.lstat(lock.lock_path).st_mode & 0o077, 0)

        # Pre-existing broad ACL / permissions must fail closed without truncating file contents
        tampered_marker = '{"tampered":true}'
        lock_file = iso_dir / INSTANCE_LOCK_FILENAME
        lock_file.write_text(tampered_marker, encoding="utf-8")
        if os.name == "nt":
            for bad_principal in ("BUILTIN\\Users:(R)", "Everyone:(F)"):
                fake_proc = unittest.mock.MagicMock(
                    returncode=0,
                    stdout=f"{lock_file} {bad_principal}\nSuccessfully processed 1 files.\n",
                    stderr="",
                )
                with patch("services.instance_lock.subprocess.run", return_value=fake_proc):
                    bad_lock = DataDirInstanceLock(data_dir=iso_dir)
                    with self.assertRaises(InstanceLockError):
                        bad_lock.acquire()
                    self.assertFalse(bad_lock.is_locked)
                self.assertEqual(lock_file.read_text(encoding="utf-8"), tampered_marker)
        else:
            os.chmod(lock_file, 0o644)
            bad_lock = DataDirInstanceLock(data_dir=iso_dir)
            with self.assertRaises(InstanceLockError):
                bad_lock.acquire()
            self.assertFalse(bad_lock.is_locked)
            self.assertEqual(lock_file.read_text(encoding="utf-8"), tampered_marker)

    # 7. Symlink, NTFS reparse-point, directory-at-lockfile, traversal & isolation rejection
    def test_symlink_reparse_directory_traversal_and_isolation_enforcement(self) -> None:
        iso_dir = self.root / "security_iso"
        iso_dir.mkdir()
        lock_dir_conflict = iso_dir / INSTANCE_LOCK_FILENAME
        lock_dir_conflict.mkdir()
        with self.assertRaises((DataDirConfigError, InstanceLockError)):
            DataDirInstanceLock(data_dir=iso_dir).acquire()
        lock_dir_conflict.rmdir()

        # Reparse-point flag simulation on data_dir and lock_path
        real_lstat = os.lstat

        class FakeReparseStat:
            def __init__(self, base: os.stat_result) -> None:
                self.st_mode = base.st_mode
                self.st_dev = base.st_dev
                self.st_ino = base.st_ino
                self.st_file_attributes = (getattr(base, "st_file_attributes", 0) or 0) | getattr(
                    stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
                )

        reparse_dir = self.root / "reparse_dir"
        reparse_dir.mkdir()

        def patched_lstat_dir(path_arg, *args, **kwargs):
            res = real_lstat(path_arg, *args, **kwargs)
            if Path(path_arg).name == "reparse_dir":
                return FakeReparseStat(res)
            return res

        with patch("os.lstat", side_effect=patched_lstat_dir):
            with self.assertRaises((DataDirConfigError, IsolationViolationError)):
                DataDirInstanceLock(data_dir=reparse_dir).acquire()
        self.assertFalse((reparse_dir / INSTANCE_LOCK_FILENAME).exists())

        # Reparse point at .openmodelhub.lock itself
        lock_file = iso_dir / INSTANCE_LOCK_FILENAME
        lock_file.write_text("seed", encoding="utf-8")

        def patched_lstat_file(path_arg, *args, **kwargs):
            res = real_lstat(path_arg, *args, **kwargs)
            if Path(path_arg).name == INSTANCE_LOCK_FILENAME and Path(path_arg).parent == iso_dir:
                return FakeReparseStat(res)
            return res

        with patch("os.lstat", side_effect=patched_lstat_file):
            with self.assertRaises((DataDirConfigError, IsolationViolationError)):
                DataDirInstanceLock(data_dir=iso_dir).acquire()
        lock_file.unlink()

        # Real OS symlink check if current OS user can create symlinks
        symlink_lock = iso_dir / "sym_dir"
        symlink_lock.mkdir()
        sym_file = symlink_lock / INSTANCE_LOCK_FILENAME
        try:
            os.symlink(PRODUCTION_DATA_DIR / "model_registry.db", sym_file)
        except (OSError, NotImplementedError):
            pass
        else:
            with self.assertRaises((DataDirConfigError, IsolationViolationError, InstanceLockError)):
                DataDirInstanceLock(data_dir=symlink_lock).acquire()

        # Unsafe relative / traversal alias to production data rejected under isolation mode
        traversal_alias = Path(str(BACKEND_DIR)) / "data" / ".." / "data"
        with self.assertRaises(IsolationViolationError):
            DataDirInstanceLock(data_dir=traversal_alias)
        with self.assertRaises(IsolationViolationError):
            DataDirInstanceLock(lock_path=traversal_alias / INSTANCE_LOCK_FILENAME)

        # Missing OPENMODELHUB_DATA_DIR or production data dir under isolation mode fails BEFORE lock creation
        with patch.dict(
            os.environ,
            {ENV_REQUIRE_ISOLATED_DATA_DIR: "1"},
        ):
            saved_dir = os.environ.pop(ENV_DATA_DIR, None)
            try:
                with self.assertRaises(IsolationViolationError):
                    DataDirInstanceLock()
            finally:
                if saved_dir is not None:
                    os.environ[ENV_DATA_DIR] = saved_dir

        with patch.dict(
            os.environ,
            {ENV_DATA_DIR: str(PRODUCTION_DATA_DIR), ENV_REQUIRE_ISOLATED_DATA_DIR: "1"},
        ):
            with self.assertRaises(IsolationViolationError):
                DataDirInstanceLock()
        verify_production_files_unchanged(self._prod_before)

        # Invalid OPENMODELHUB_DATA_DIR rejected before mkdir or lockfile creation
        with patch.dict(
            os.environ,
            {ENV_DATA_DIR: "   ", ENV_REQUIRE_ISOLATED_DATA_DIR: "1"},
        ):
            with self.assertRaises(DataDirConfigError):
                DataDirInstanceLock()

        # Verify no bypass environment variables exist in instance_lock or main
        src_lock = inspect.getsource(sys.modules["services.instance_lock"])
        src_main = inspect.getsource(main)
        for env_hint in ("DISABLE_LOCK", "BYPASS_LOCK", "SKIP_LOCK", "IGNORE_LOCK", "DISABLE_INSTANCE_LOCK"):
            self.assertNotIn(env_hint, src_lock)
            self.assertNotIn(env_hint, src_main)

    # 8. Lock-bypass env vars ignored even if injected externally
    def test_hypothetical_bypass_env_vars_have_zero_effect(self) -> None:
        iso_dir = self.root / "no_bypass"
        holder_code = """
import json, sys
from services.instance_lock import DataDirInstanceLock
with DataDirInstanceLock() as l:
    print(json.dumps({"status": "READY", "pid": l.metadata["pid"]}), flush=True)
    sys.stdin.readline()
"""
        proc = _spawn_python_holder(holder_code, data_dir=iso_dir)
        try:
            _read_ready_json(proc)
            bypass_env = {
                "OPENMODELHUB_DISABLE_LOCK": "1",
                "OPENMODELHUB_BYPASS_INSTANCE_LOCK": "true",
                "OPENMODELHUB_SKIP_INSTANCE_LOCK": "1",
            }
            contend = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import asyncio, main; asyncio.run(main.lifespan(main.app).__aenter__())",
                ],
                cwd=str(BACKEND_DIR),
                env={**isolated_subprocess_env(data_dir=iso_dir, require_isolated="1"), **bypass_env},
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertNotEqual(contend.returncode, 0)
            self.assertIn("InstanceLockError", contend.stderr)
        finally:
            _stop_holder_cleanly(proc)

    # 9. Fork ownership guard preserves parent's kernel lock if inherited fd released by child PID
    def test_fork_child_pid_release_closes_without_unlocking_parent(self) -> None:
        iso_dir = self.root / "fork_guard"
        lock = DataDirInstanceLock(data_dir=iso_dir).acquire()
        fake_fd = lock._fd
        assert fake_fd is not None
        parent_pid = os.getpid()

        unlock_calls: list[str] = []
        close_calls: list[int] = []
        real_close = os.close

        def tracked_close(fd_arg: int) -> None:
            close_calls.append(fd_arg)
            real_close(fd_arg)

        if os.name == "nt":
            with (
                patch("services.instance_lock.os.getpid", return_value=parent_pid + 9999),
                patch("services.instance_lock.msvcrt.locking", side_effect=lambda *a: unlock_calls.append("unlock")),
                patch("services.instance_lock.os.close", side_effect=tracked_close),
            ):
                lock.release()
        else:
            with (
                patch("services.instance_lock.os.getpid", return_value=parent_pid + 9999),
                patch("services.instance_lock.fcntl.flock", side_effect=lambda *a: unlock_calls.append("unlock")),
                patch("services.instance_lock.os.close", side_effect=tracked_close),
            ):
                lock.release()

        self.assertEqual(unlock_calls, [])
        self.assertEqual(close_calls, [fake_fd])
        self.assertFalse(lock.is_locked)

    # 10. Lifespan ordering: lock acquired BEFORE DB/auth/runtime, released LAST after teardown
    async def test_lifespan_startup_and_shutdown_ordering(self) -> None:
        iso_dir = self.root / "lifespan_order"
        events: list[str] = []

        orig_acquire = DataDirInstanceLock.acquire
        orig_release = DataDirInstanceLock.release
        orig_activate = config.activate_storage_paths
        orig_deactivate = config.deactivate_storage_paths
        orig_init_reg = model_registry.initialize_registry
        orig_init_conv = conversation_storage.initialize_database
        orig_auth_init = AuthService.initialize
        orig_rt_init = RuntimeService.initialize
        orig_rt_close = RuntimeService.aclose

        def wrapped_acquire(self_lock):
            events.append("lock.acquire")
            return orig_acquire(self_lock)

        def wrapped_release(self_lock):
            events.append("lock.release")
            return orig_release(self_lock)

        def wrapped_activate(paths):
            events.append("config.activate")
            return orig_activate(paths)

        def wrapped_deactivate(prev=None):
            events.append("config.deactivate")
            return orig_deactivate(prev)

        def wrapped_reg(db_path=None):
            events.append("registry.init")
            return orig_init_reg(db_path)

        def wrapped_conv(db_path=None):
            events.append("conversations.init")
            return orig_init_conv(db_path)

        async def wrapped_auth(self_auth):
            events.append("auth.init")
            return await orig_auth_init(self_auth)

        async def wrapped_rt_init(self_rt):
            events.append("runtime.init")
            return await orig_rt_init(self_rt)

        async def wrapped_rt_close(self_rt):
            events.append("runtime.aclose")
            return await orig_rt_close(self_rt)

        with (
            patch.dict(
                os.environ,
                {ENV_DATA_DIR: str(iso_dir), ENV_REQUIRE_ISOLATED_DATA_DIR: "1"},
            ),
            patch.object(DataDirInstanceLock, "acquire", wrapped_acquire),
            patch.object(DataDirInstanceLock, "release", wrapped_release),
            patch("main.config.activate_storage_paths", side_effect=wrapped_activate),
            patch("main.config.deactivate_storage_paths", side_effect=wrapped_deactivate),
            patch("main.initialize_registry", side_effect=wrapped_reg),
            patch("main.conversation_storage.initialize_database", side_effect=wrapped_conv),
            patch.object(AuthService, "initialize", wrapped_auth),
            patch.object(RuntimeService, "initialize", wrapped_rt_init),
            patch.object(RuntimeService, "aclose", wrapped_rt_close),
        ):
            async with main.lifespan(main.app):
                self.assertIsNotNone(main.app.state.instance_lock)
                self.assertTrue(main.app.state.instance_lock.is_locked)

                token = await main.app.state.auth_service.read_owner_token_for_recovery()
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=main.app),
                    base_url="http://127.0.0.1:8000",
                    headers={"Authorization": f"Bearer {token}"},
                ) as client:
                    r_auth = await client.get("/api/auth/status")
                    self.assertEqual(r_auth.status_code, 200)
                    r_cfg = await client.get("/api/settings/runtime")
                    self.assertEqual(r_cfg.status_code, 200)

        self.assertIsNone(main.app.state.instance_lock)
        self.assertEqual(events[0], "lock.acquire")
        self.assertEqual(events[-1], "lock.release")
        self.assertLess(events.index("lock.acquire"), events.index("config.activate"))
        self.assertLess(events.index("lock.acquire"), events.index("registry.init"))
        self.assertLess(events.index("lock.acquire"), events.index("conversations.init"))
        self.assertLess(events.index("lock.acquire"), events.index("auth.init"))
        self.assertLess(events.index("lock.acquire"), events.index("runtime.init"))
        self.assertLess(events.index("runtime.aclose"), events.index("config.deactivate"))
        self.assertLess(events.index("config.deactivate"), events.index("lock.release"))

    # 11. Failure and asyncio.CancelledError inside lifespan deterministically release lock
    async def test_lifespan_init_failure_and_cancellation_release_lock(self) -> None:
        iso_dir = self.root / "fail_and_cancel"
        iso_dir.mkdir()

        with patch.dict(
            os.environ,
            {ENV_DATA_DIR: str(iso_dir), ENV_REQUIRE_ISOLATED_DATA_DIR: "1"},
        ):
            # Case A: AuthStateError during initialize() releases lock cleanly
            (iso_dir / "auth.json").write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(AuthStateError):
                async with main.lifespan(main.app):
                    pass
            self.assertIsNone(main.app.state.instance_lock)
            self.assertIsNone(config.get_active_storage_paths())
            with DataDirInstanceLock(data_dir=iso_dir) as probe_lock:
                self.assertTrue(probe_lock.is_locked)
            (iso_dir / "auth.json").unlink()

            # Case B: asyncio.CancelledError during AuthService.initialize() releases lock
            with patch.object(AuthService, "initialize", side_effect=asyncio.CancelledError()):
                with self.assertRaises(asyncio.CancelledError):
                    async with main.lifespan(main.app):
                        pass
            self.assertIsNone(main.app.state.instance_lock)
            with DataDirInstanceLock(data_dir=iso_dir) as probe_lock2:
                self.assertTrue(probe_lock2.is_locked)

            # Case C: Cancelled while running inside lifespan body
            entered = asyncio.Event()

            async def run_and_wait() -> None:
                async with main.lifespan(main.app):
                    entered.set()
                    await asyncio.Future()

            task = asyncio.create_task(run_and_wait())
            await entered.wait()
            self.assertIsNotNone(main.app.state.instance_lock)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertIsNone(main.app.state.instance_lock)
            with DataDirInstanceLock(data_dir=iso_dir) as probe_lock3:
                self.assertTrue(probe_lock3.is_locked)

    # 12. Multi-worker env fails before lockfile or DB creation
    async def test_multi_worker_config_fails_before_lockfile_creation(self) -> None:
        iso_dir = self.root / "multiworker"
        for var in ("WEB_CONCURRENCY", "UVICORN_WORKERS"):
            with patch.dict(
                os.environ,
                {ENV_DATA_DIR: str(iso_dir), ENV_REQUIRE_ISOLATED_DATA_DIR: "1", var: "2"},
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    async with main.lifespan(main.app):
                        pass
                self.assertIn("single-worker execution", str(ctx.exception))
        self.assertFalse(iso_dir.exists())

    # 13. Auth concurrency, token rotation, and session revocation across real subprocesses
    def test_auth_concurrency_rotation_and_revocation_under_instance_lock(self) -> None:
        iso_dir = self.root / "auth_subproc"

        holder_code = """
import asyncio, json, sys
import main

async def run():
    async with main.lifespan(main.app):
        auth = main.app.state.auth_service
        old_token = await auth.read_owner_token_for_recovery()
        sess_revoked, _ = await auth.create_session(old_token)
        new_token = await auth.rotate_token(old_token)
        sess_active, _ = await auth.create_session(new_token)
        print(
            json.dumps({
                "status": "READY",
                "pid": main.app.state.instance_lock.metadata["pid"],
                "old_token": old_token,
                "new_token": new_token,
                "sess_revoked": sess_revoked,
                "sess_active": sess_active,
            }),
            flush=True,
        )
        await asyncio.to_thread(sys.stdin.readline)

asyncio.run(run())
"""
        proc_holder = _spawn_python_holder(holder_code, data_dir=iso_dir)
        try:
            info = _read_ready_json(proc_holder)
            self.assertEqual(info["status"], "READY")

            auth_before = hashlib.sha256((iso_dir / "auth.json").read_bytes()).hexdigest()
            owner_before = hashlib.sha256((iso_dir / ".owner_token").read_bytes()).hexdigest()

            # Contending second FastAPI app process cannot touch auth.json or .owner_token
            contender_code = """
import asyncio, sys
import main
from services.instance_lock import InstanceLockError
async def run():
    try:
        async with main.lifespan(main.app):
            raise AssertionError("Contender unexpectedly started")
    except InstanceLockError:
        print("AUTH_CONTENTION_BLOCKED")
        sys.exit(0)
asyncio.run(run())
"""
            contend = subprocess.run(
                [sys.executable, "-c", contender_code],
                cwd=str(BACKEND_DIR),
                env=isolated_subprocess_env(data_dir=iso_dir, require_isolated="1"),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(contend.returncode, 0, contend.stderr)
            self.assertIn("AUTH_CONTENTION_BLOCKED", contend.stdout)
            self.assertEqual(hashlib.sha256((iso_dir / "auth.json").read_bytes()).hexdigest(), auth_before)
            self.assertEqual(hashlib.sha256((iso_dir / ".owner_token").read_bytes()).hexdigest(), owner_before)
        finally:
            rc, _, err = _stop_holder_cleanly(proc_holder)
            self.assertEqual(rc, 0, err)

        # After owner exits, restarted process inherits rotated credentials and revoked session epoch cleanly
        verify_restart_code = f"""
import asyncio
import main
from services.auth_service import InvalidSessionError

async def run():
    async with main.lifespan(main.app):
        auth = main.app.state.auth_service
        assert await auth.verify_token({info['old_token']!r}) is False
        assert await auth.verify_token({info['new_token']!r}) is True
        try:
            await auth.verify_session({info['sess_revoked']!r})
            raise AssertionError("Revoked session was accepted")
        except InvalidSessionError:
            pass
        claims = await auth.verify_session({info['sess_active']!r})
        assert claims.session_epoch >= 2
        print("RESTART_AUTH_OK")

asyncio.run(run())
"""
        restarted = subprocess.run(
            [sys.executable, "-c", verify_restart_code],
            cwd=str(BACKEND_DIR),
            env=isolated_subprocess_env(data_dir=iso_dir, require_isolated="1"),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        self.assertIn("RESTART_AUTH_OK", restarted.stdout)


if __name__ == "__main__":
    unittest.main()
