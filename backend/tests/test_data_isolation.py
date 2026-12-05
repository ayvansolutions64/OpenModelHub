"""
OpenModelHub - Centralized Data Path & Fail-Closed Test Isolation Suite (Milestone 113 Phase 113S-2)

Deterministically verifies centralized OPENMODELHUB_DATA_DIR resolution,
removal of stale import-time bindings, lifecycle path immutability,
fail-closed OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR enforcement across all storage
entrypoints, subprocess inheritance, and production data integrity.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from isolation_bootstrap import (
    bootstrap_isolated_test_env,
    capture_production_file_hashes,
    isolated_subprocess_env,
    verify_production_files_unchanged,
)

bootstrap_isolated_test_env()

import config
from config import (
    DataDirConfigError,
    ENV_DATA_DIR,
    ENV_REQUIRE_ISOLATED_DATA_DIR,
    IsolationViolationError,
    PRODUCTION_DATA_DIR,
    RuntimeConfig,
    get_auth_path,
    get_config_path,
    get_conversations_db_path,
    get_data_dir,
    get_instance_lock_path,
    get_model_registry_db_path,
    get_owner_token_path,
    is_path_in_production_data,
    load_runtime_config,
    resolve_storage_paths,
    save_runtime_config,
)
import conversation_storage
import main
import model_registry
import services.auth_service as auth_service_mod
import services.runtime_service as runtime_service_mod
from services.auth_service import AuthService
from services.runtime_service import RuntimeService


class CentralizedDataIsolationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.prod_before = capture_production_file_hashes()
        self.temp_dir = tempfile.TemporaryDirectory(prefix="omh_s2_test_")
        self.root = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        config.deactivate_storage_paths(None)
        verify_production_files_unchanged(self.prod_before)
        self.temp_dir.cleanup()

    # 1 & 20. Normal production path resolution when isolation env vars are unset
    def test_default_production_resolution_in_normal_mode(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ENV_DATA_DIR, None)
            os.environ.pop(ENV_REQUIRE_ISOLATED_DATA_DIR, None)

            paths = resolve_storage_paths()
            self.assertEqual(
                os.path.normcase(str(paths.data_dir)),
                os.path.normcase(os.path.abspath(str(PRODUCTION_DATA_DIR))),
            )
            self.assertEqual(paths.config_path, paths.data_dir / "config.json")
            self.assertEqual(paths.conversations_db_path, paths.data_dir / "conversations.db")
            self.assertEqual(paths.model_registry_db_path, paths.data_dir / "model_registry.db")
            self.assertEqual(paths.auth_path, paths.data_dir / "auth.json")
            self.assertEqual(paths.owner_token_path, paths.data_dir / ".owner_token")
            self.assertEqual(paths.instance_lock_path, paths.data_dir / ".openmodelhub.lock")

    # 2, 10, 11, 12, 13. Explicit OPENMODELHUB_DATA_DIR redirects all storage paths
    async def test_explicit_data_dir_override_and_isolation(self) -> None:
        iso_dir = self.root / "isolated_store"
        iso_dir.mkdir()
        with patch.dict(
            os.environ,
            {ENV_DATA_DIR: str(iso_dir), ENV_REQUIRE_ISOLATED_DATA_DIR: "1"},
        ):
            paths = resolve_storage_paths()
            self.assertEqual(os.path.normcase(str(paths.data_dir)), os.path.normcase(str(iso_dir.resolve())))
            self.assertEqual(get_data_dir(), paths.data_dir)
            self.assertEqual(get_config_path(), paths.config_path)
            self.assertEqual(get_conversations_db_path(), paths.conversations_db_path)
            self.assertEqual(get_model_registry_db_path(), paths.model_registry_db_path)
            self.assertEqual(get_auth_path(), paths.auth_path)
            self.assertEqual(get_owner_token_path(), paths.owner_token_path)
            self.assertEqual(get_instance_lock_path(), paths.instance_lock_path)

            # Runtime config round-trip writes only to iso_dir
            save_runtime_config(RuntimeConfig(base_url="http://127.0.0.1:11434"))
            self.assertTrue((iso_dir / "config.json").is_file())
            cfg, src, _ = load_runtime_config()
            self.assertEqual(src, "saved")
            self.assertEqual(cfg.base_url, "http://127.0.0.1:11434")

            # Model registry writes only to iso_dir
            model_registry.initialize_registry()
            job = model_registry.create_pull_job(job_id="iso-job-1", runtime="ollama", model="tinyllama:1.1b")
            self.assertEqual(job["id"], "iso-job-1")
            self.assertTrue((iso_dir / "model_registry.db").is_file())

            # Conversation storage writes only to iso_dir
            conversation_storage.initialize_database()
            conn = conversation_storage.get_connection()
            try:
                conv = conversation_storage.create_conversation(conn, model="tinyllama:1.1b", title="Iso")
                self.assertEqual(conv["title"], "Iso")
            finally:
                conn.close()
            self.assertTrue((iso_dir / "conversations.db").is_file())

            # AuthService writes only to iso_dir
            auth = AuthService()
            await auth.initialize()
            token = await auth.read_owner_token_for_recovery()
            self.assertTrue(await auth.verify_token(token))
            self.assertTrue((iso_dir / "auth.json").is_file())
            self.assertTrue((iso_dir / ".owner_token").is_file())

    # 3. Missing required isolation directory fails closed
    def test_missing_data_dir_when_isolation_required_fails_closed(self) -> None:
        with patch.dict(os.environ, {ENV_REQUIRE_ISOLATED_DATA_DIR: "1"}, clear=False):
            os.environ.pop(ENV_DATA_DIR, None)
            with self.assertRaises(IsolationViolationError):
                resolve_storage_paths()
            with self.assertRaises(IsolationViolationError):
                model_registry.initialize_registry()
            with self.assertRaises(IsolationViolationError):
                conversation_storage.initialize_database()
            with self.assertRaises(IsolationViolationError):
                RuntimeService()
            with self.assertRaises(IsolationViolationError):
                AuthService()

    # 4. Empty, whitespace, null-byte, or non-directory OPENMODELHUB_DATA_DIR rejected
    def test_empty_or_invalid_configured_data_dir_rejected(self) -> None:
        file_target = self.root / "not_a_dir.txt"
        file_target.write_text("x", encoding="utf-8")

        for bad_val in ("", "   ", "\t\n", str(file_target)):
            for flag_val in ("0", "1"):
                with patch.dict(
                    os.environ,
                    {ENV_DATA_DIR: bad_val, ENV_REQUIRE_ISOLATED_DATA_DIR: flag_val},
                ):
                    with self.assertRaises(DataDirConfigError):
                        resolve_storage_paths()

        with self.assertRaises(DataDirConfigError):
            config.validate_storage_path("bad\x00path")
        with self.assertRaises(DataDirConfigError):
            config.build_storage_paths("bad\x00path")

    # 5. Invalid isolation flag values fail closed instead of disabling protection
    def test_invalid_isolation_flag_values_fail_closed(self) -> None:
        iso_dir = self.root / "valid_iso"
        iso_dir.mkdir()
        for bad_flag in ("", "   ", "maybe", "2", "enable", "trueish"):
            with patch.dict(
                os.environ,
                {ENV_DATA_DIR: str(iso_dir), ENV_REQUIRE_ISOLATED_DATA_DIR: bad_flag},
            ):
                with self.assertRaises(IsolationViolationError):
                    resolve_storage_paths()

    # 6 & 7. Production directory, nested paths, relative aliases rejected; sibling name allowed
    def test_production_path_and_aliases_rejected_canonical_comparison(self) -> None:
        iso_dir = self.root / "safe_iso"
        iso_dir.mkdir()
        prod_sub = PRODUCTION_DATA_DIR / "nested_probe"
        prod_relative = Path(__file__).resolve().parent / ".." / "data"

        # Sibling directory whose string prefix resembles backend/data must NOT trigger false positive
        sibling_path = PRODUCTION_DATA_DIR.parent / "data_isolated_probe"
        self.assertFalse(is_path_in_production_data(sibling_path))
        self.assertTrue(is_path_in_production_data(PRODUCTION_DATA_DIR))
        self.assertTrue(is_path_in_production_data(prod_sub))
        self.assertTrue(is_path_in_production_data(prod_relative))
        self.assertTrue(is_path_in_production_data(str(PRODUCTION_DATA_DIR).upper()))

        for bad_dir in (PRODUCTION_DATA_DIR, prod_sub, prod_relative):
            with patch.dict(
                os.environ,
                {ENV_DATA_DIR: str(bad_dir), ENV_REQUIRE_ISOLATED_DATA_DIR: "1"},
            ):
                with self.assertRaises(IsolationViolationError):
                    resolve_storage_paths()

        self.assertFalse(prod_sub.exists())

    # 8 & Negative verification: explicit production DB override raises BEFORE sqlite3.connect
    def test_explicit_production_db_override_raises_before_sqlite_connect(self) -> None:
        iso_dir = self.root / "iso_for_negative"
        iso_dir.mkdir()
        with patch.dict(
            os.environ,
            {ENV_DATA_DIR: str(iso_dir), ENV_REQUIRE_ISOLATED_DATA_DIR: "1"},
        ):
            prod_reg = PRODUCTION_DATA_DIR / "model_registry.db"
            prod_conv = PRODUCTION_DATA_DIR / "conversations.db"
            prod_new = PRODUCTION_DATA_DIR / "should_not_exist.db"

            with patch("sqlite3.connect") as spy_connect:
                with self.assertRaises(IsolationViolationError):
                    model_registry.get_connection(prod_reg)
                with self.assertRaises(IsolationViolationError):
                    model_registry.initialize_registry(prod_new)
                with self.assertRaises(IsolationViolationError):
                    conversation_storage.get_connection(prod_conv)
                with self.assertRaises(IsolationViolationError):
                    conversation_storage.initialize_database(prod_new)

                # Even monkeypatching module DATABASE_PATH to production must fail before sqlite3.connect
                with patch.object(model_registry, "DATABASE_PATH", prod_reg):
                    with self.assertRaises(IsolationViolationError):
                        model_registry.get_connection()
                with patch.object(conversation_storage, "DATABASE_PATH", prod_conv):
                    with self.assertRaises(IsolationViolationError):
                        conversation_storage.get_connection()

                self.assertEqual(spy_connect.call_count, 0)
            self.assertFalse(prod_new.exists())

    # Negative verification: AuthService and RuntimeService/config reject production paths before secret/file writes
    async def test_explicit_production_auth_and_config_overrides_rejected_before_io(self) -> None:
        iso_dir = self.root / "iso_auth_cfg"
        iso_dir.mkdir()
        with patch.dict(
            os.environ,
            {ENV_DATA_DIR: str(iso_dir), ENV_REQUIRE_ISOLATED_DATA_DIR: "1"},
        ):
            prod_auth = PRODUCTION_DATA_DIR / "auth.json"
            prod_token = PRODUCTION_DATA_DIR / ".owner_token"
            prod_cfg = PRODUCTION_DATA_DIR / "config.json"

            with self.assertRaises(IsolationViolationError):
                AuthService(auth_path=prod_auth, owner_token_path=prod_token)
            with self.assertRaises(IsolationViolationError):
                AuthService(auth_path=iso_dir / "auth.json", owner_token_path=prod_token)
            with self.assertRaises(IsolationViolationError):
                load_runtime_config(prod_cfg)
            with self.assertRaises(IsolationViolationError):
                save_runtime_config(RuntimeConfig(), prod_cfg)
            with self.assertRaises(IsolationViolationError):
                RuntimeService(config_path=prod_cfg)

            self.assertFalse(prod_auth.exists())
            self.assertFalse(prod_token.exists())
            self.assertFalse(prod_cfg.exists())

    # 9. Imported stale-path behavior removed: consumers reflect updated OPENMODELHUB_DATA_DIR
    async def test_no_stale_imported_path_bindings(self) -> None:
        self.assertFalse(hasattr(config, "DATA_DIR"))
        self.assertFalse(hasattr(config, "CONFIG_PATH"))
        self.assertFalse(hasattr(runtime_service_mod, "CONFIG_PATH"))
        self.assertFalse(hasattr(auth_service_mod, "DEFAULT_AUTH_PATH"))
        self.assertFalse(hasattr(auth_service_mod, "DEFAULT_OWNER_TOKEN_PATH"))
        self.assertFalse(hasattr(model_registry, "DATA_DIR"))
        self.assertFalse(hasattr(conversation_storage, "DATA_DIR"))

        dir_a = self.root / "dir_a"
        dir_b = self.root / "dir_b"
        dir_a.mkdir()
        dir_b.mkdir()

        with patch.dict(
            os.environ,
            {ENV_DATA_DIR: str(dir_a), ENV_REQUIRE_ISOLATED_DATA_DIR: "1"},
        ):
            rs_a = RuntimeService()
            auth_a = AuthService()
            self.assertEqual(rs_a._config_path, get_config_path())
            self.assertEqual(auth_a._auth_path, dir_a.resolve() / "auth.json")

        # Switching env without re-importing modules redirects newly created consumers to dir_b
        with patch.dict(
            os.environ,
            {ENV_DATA_DIR: str(dir_b), ENV_REQUIRE_ISOLATED_DATA_DIR: "1"},
        ):
            rs_b = RuntimeService()
            auth_b = AuthService()
            await auth_b.initialize()
            self.assertEqual(rs_b._config_path, dir_b.resolve() / "config.json")
            self.assertEqual(auth_b._auth_path, dir_b.resolve() / "auth.json")
            self.assertTrue((dir_b / "auth.json").is_file())
            self.assertFalse((dir_a / "auth.json").exists())

    # 14 & 15. Subprocess inheritance & failed isolation startup before DB/auth access
    def test_subprocess_isolation_success_and_fail_closed_startup(self) -> None:
        sub_dir = self.root / "sub_isolated"
        sub_dir.mkdir()

        # Success case: child process imports main and runs lifespan strictly in sub_dir
        code_ok = """
import asyncio
import main
async def go():
    async with main.lifespan(main.app):
        sp = main.app.state.storage_paths
        assert sp is not None
        assert sp.auth_path.is_file()
        assert sp.owner_token_path.is_file()
        assert sp.model_registry_db_path.is_file()
        assert sp.conversations_db_path.is_file()
        print("OK_DIR:", sp.data_dir)
asyncio.run(go())
"""
        ok_proc = subprocess.run(
            [sys.executable, "-c", code_ok],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=isolated_subprocess_env(data_dir=sub_dir, require_isolated="1"),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
        self.assertIn("OK_DIR:", ok_proc.stdout)
        self.assertTrue((sub_dir / "auth.json").is_file())
        self.assertTrue((sub_dir / "model_registry.db").is_file())
        self.assertTrue((sub_dir / "conversations.db").is_file())

        # Failure cases: missing OPENMODELHUB_DATA_DIR or production path fail lifespan BEFORE DB/secret creation
        for bad_env_override in (None, str(PRODUCTION_DATA_DIR)):
            bad_env = isolated_subprocess_env(data_dir=sub_dir, require_isolated="1")
            if bad_env_override is None:
                bad_env.pop(ENV_DATA_DIR, None)
            else:
                bad_env[ENV_DATA_DIR] = bad_env_override

            code_fail = """
import asyncio
import main
from config import IsolationViolationError
async def go():
    try:
        async with main.lifespan(main.app):
            raise AssertionError("Should have failed before entering lifespan")
    except IsolationViolationError as exc:
        print("CAUGHT_ISOLATION:", type(exc).__name__)
asyncio.run(go())
"""
            fail_proc = subprocess.run(
                [sys.executable, "-c", code_fail],
                cwd=str(Path(__file__).resolve().parents[1]),
                env=bad_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(fail_proc.returncode, 0, fail_proc.stderr)
            self.assertIn("CAUGHT_ISOLATION: IsolationViolationError", fail_proc.stdout)

    # 17. Active lifecycle consistency: env mutation during running lifespan does NOT redirect storage
    async def test_consistent_paths_within_single_application_lifecycle(self) -> None:
        dir_live = self.root / "live_cycle"
        dir_other = self.root / "other_cycle"
        dir_live.mkdir()
        dir_other.mkdir()

        with patch.dict(
            os.environ,
            {ENV_DATA_DIR: str(dir_live), ENV_REQUIRE_ISOLATED_DATA_DIR: "1"},
        ):
            async with main.lifespan(main.app):
                expected = main.app.state.storage_paths
                self.assertEqual(get_data_dir(), expected.data_dir)

                # Mutate env mid-lifespan
                os.environ[ENV_DATA_DIR] = str(dir_other)

                self.assertEqual(get_data_dir(), expected.data_dir)
                self.assertEqual(get_config_path(), expected.config_path)
                self.assertEqual(get_conversations_db_path(), expected.conversations_db_path)
                self.assertEqual(get_model_registry_db_path(), expected.model_registry_db_path)
                self.assertEqual(get_auth_path(), expected.auth_path)

                await main.app.state.runtime_service.update_config(
                    RuntimeConfig(base_url="http://127.0.0.1:11434")
                )
                self.assertTrue((dir_live / "config.json").is_file())
                self.assertFalse((dir_other / "config.json").exists())

    # 18. Windows/Linux path normalization (forward slashes, trailing separators)
    def test_cross_platform_path_normalization(self) -> None:
        iso_dir = self.root / "norm_dir"
        iso_dir.mkdir()
        slashed = iso_dir.as_posix() + "///"
        with patch.dict(
            os.environ,
            {ENV_DATA_DIR: slashed, ENV_REQUIRE_ISOLATED_DATA_DIR: "YES"},
        ):
            paths = resolve_storage_paths()
            self.assertEqual(os.path.normcase(str(paths.data_dir)), os.path.normcase(str(iso_dir.resolve())))

    # 19. Symlink / NTFS reparse-point rejection
    def test_symlink_and_reparse_point_rejected(self) -> None:
        iso_dir = self.root / "real_iso"
        iso_dir.mkdir()
        fake_reparse = self.root / "reparse_iso"
        fake_reparse.mkdir()

        real_lstat = os.lstat

        class FakeReparseStat:
            def __init__(self, base: os.stat_result) -> None:
                self.st_mode = base.st_mode
                self.st_file_attributes = base.st_file_attributes | getattr(
                    stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
                )

        def patched_lstat(path_arg, *args, **kwargs):
            res = real_lstat(path_arg, *args, **kwargs)
            if Path(path_arg).name == "reparse_iso":
                return FakeReparseStat(res)
            return res

        with patch("config.os.lstat", side_effect=patched_lstat):
            with patch.dict(
                os.environ,
                {ENV_DATA_DIR: str(fake_reparse), ENV_REQUIRE_ISOLATED_DATA_DIR: "1"},
            ):
                with self.assertRaises((DataDirConfigError, IsolationViolationError)):
                    resolve_storage_paths()

        # If OS supports creating an actual directory symlink pointing at production data, verify rejection too
        link_path = self.root / "symlink_to_prod"
        try:
            os.symlink(PRODUCTION_DATA_DIR, link_path, target_is_directory=True)
        except OSError:
            return

        try:
            with patch.dict(
                os.environ,
                {ENV_DATA_DIR: str(link_path), ENV_REQUIRE_ISOLATED_DATA_DIR: "1"},
            ):
                with self.assertRaises(IsolationViolationError):
                    resolve_storage_paths()
        finally:
            try:
                link_path.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    unittest.main()
