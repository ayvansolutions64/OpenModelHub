"""
OpenModelHub - Backend Access Security Tests (Milestone 113 Phase 113B)

Tests AuthService, RequestIntegrityPolicy, AccessIntegrityMiddleware, credential
file confidentiality/reparse protections, atomic persistence, session revocation,
and Git exclusion in isolated temporary directories with synthetic credentials.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from isolation_bootstrap import bootstrap_isolated_test_env

bootstrap_isolated_test_env()

import conversation_storage as storage
import dependencies
import main
import model_registry
from runtimes.base import (
    RuntimeAdapter,
    RuntimeCapabilities,
    RuntimeChatChunk,
    RuntimeChatRequest,
    RuntimeChatResult,
)
from services.runtime_service import RuntimeService

from services.access_security import (
    AccessIntegrityMiddleware,
    AccessPolicyError,
    DEFAULT_ALLOWED_HOSTS,
    DEFAULT_ALLOWED_ORIGINS,
    RequestIntegrityPolicy,
    canonicalize_origin,
    parse_host_header,
)
from services.auth_service import (
    AuthNotInitializedError,
    AuthPermissionError,
    AuthPersistenceError,
    AuthService,
    AuthStateError,
    InvalidCredentialsError,
    InvalidSessionError,
    SESSION_COOKIE_NAME,
)


class FakeClock:
    def __init__(self, now: float = 1_700_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class AuthServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.auth_path = self.root / "auth.json"
        self.token_path = self.root / ".owner_token"
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    # 1. Secure token generation & verifier persistence
    async def test_secure_token_generation_and_no_plaintext_in_auth_json(self):
        service = AuthService(
            auth_path=self.auth_path,
            owner_token_path=self.token_path,
            time_fn=self.clock,
        )
        await service.initialize()

        self.assertTrue(service.is_initialized)
        self.assertTrue(self.auth_path.exists())
        self.assertTrue(self.token_path.exists())

        raw_token = await service.read_owner_token_for_recovery()
        self.assertGreaterEqual(len(raw_token), 43)  # 256-bit urlsafe base64 >= 43 chars
        self.assertTrue(raw_token.isascii())

        auth_raw = self.auth_path.read_text(encoding="utf-8")
        self.assertNotIn(raw_token, auth_raw)
        auth_data = json.loads(auth_raw)
        self.assertEqual(auth_data["schema_version"], 1)
        self.assertEqual(auth_data["session_epoch"], 1)
        self.assertGreaterEqual(len(bytes.fromhex(auth_data["signing_key"])), 32)
        self.assertNotIn(raw_token, repr(service))

    # 2. Correct owner-token verification
    async def test_correct_owner_token_verification(self):
        service = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        await service.initialize()
        raw_token = await service.read_owner_token_for_recovery()

        self.assertTrue(await service.verify_token(raw_token))
        await service.authenticate_token(raw_token)

    # 3. Rejection of invalid tokens
    async def test_invalid_tokens_rejected(self):
        service = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        await service.initialize()
        raw_token = await service.read_owner_token_for_recovery()

        flipped = ("A" if raw_token[0] != "A" else "B") + raw_token[1:]
        for bad in (
            "wrong-token",
            flipped,
            raw_token[:-1],
            raw_token + "x",
        ):
            self.assertFalse(await service.verify_token(bad))
            with self.assertRaises(InvalidCredentialsError):
                await service.authenticate_token(bad)

    # 4. Malformed credential handling
    async def test_malformed_credentials_rejected(self):
        service = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        await service.initialize()
        raw_token = await service.read_owner_token_for_recovery()

        malformed_inputs = [
            None,
            12345,
            "",
            "   ",
            f" {raw_token} ",
            f"{raw_token}\n",
            f"{raw_token}\x00",
            "t\u00e9st",
            "a" * 600,
        ]
        for bad in malformed_inputs:
            self.assertFalse(await service.verify_token(bad))
            with self.assertRaises(InvalidCredentialsError):
                await service.authenticate_token(bad)

    # 5. Constant-time comparison implementation
    async def test_uses_hmac_compare_digest_for_token_and_session(self):
        service = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        await service.initialize()
        raw_token = await service.read_owner_token_for_recovery()
        session_token, _ = await service.create_session(raw_token)

        import services.auth_service as auth_mod

        with patch.object(auth_mod.hmac, "compare_digest", wraps=auth_mod.hmac.compare_digest) as spy_cmp:
            self.assertTrue(await service.verify_token(raw_token))
            self.assertGreaterEqual(spy_cmp.call_count, 1)

            spy_cmp.reset_mock()
            await service.verify_session(session_token)
            self.assertGreaterEqual(spy_cmp.call_count, 1)

    # 6. Successful session creation & cookie security attributes
    async def test_successful_session_creation_and_cookie_attributes(self):
        service = AuthService(
            auth_path=self.auth_path,
            owner_token_path=self.token_path,
            session_ttl_seconds=3600,
            time_fn=self.clock,
        )
        await service.initialize()
        raw_token = await service.read_owner_token_for_recovery()

        session_token, ttl = await service.create_session(raw_token)
        self.assertEqual(ttl, 3600)

        claims = await service.verify_session(session_token)
        self.assertEqual(claims.version, 1)
        self.assertEqual(claims.session_epoch, 1)
        self.assertEqual(claims.issued_at, int(self.clock.now))
        self.assertEqual(claims.expires_at, int(self.clock.now) + 3600)

        cookie_http = service.build_session_cookie_attributes(is_https=False)
        self.assertEqual(cookie_http["key"], SESSION_COOKIE_NAME)
        self.assertTrue(cookie_http["httponly"])
        self.assertEqual(cookie_http["samesite"], "strict")
        self.assertEqual(cookie_http["path"], "/api")
        self.assertFalse(cookie_http["secure"])
        self.assertNotIn("domain", cookie_http)  # host-only cookie scope

        cookie_https = service.build_session_cookie_attributes(is_https=True)
        self.assertTrue(cookie_https["secure"])

        clear_attrs = service.build_clear_cookie_attributes(is_https=True)
        self.assertEqual(clear_attrs["max_age"], 0)
        self.assertEqual(clear_attrs["path"], "/api")
        self.assertTrue(clear_attrs["httponly"])
        self.assertEqual(clear_attrs["samesite"], "strict")

    # 7. Session tampering rejected
    async def test_session_tampering_rejected(self):
        service = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        await service.initialize()
        raw_token = await service.read_owner_token_for_recovery()
        session_token, _ = await service.create_session(raw_token)

        payload_b64, sig_b64 = session_token.split(".")
        bad_sig = ("A" if sig_b64[0] != "A" else "B") + sig_b64[1:]
        bad_payload = ("A" if payload_b64[0] != "A" else "B") + payload_b64[1:]

        for candidate in (
            "",
            None,
            123,
            "singlepart",
            "a.b.c",
            f"{bad_payload}.{sig_b64}",
            f"{payload_b64}.{bad_sig}",
            f"{payload_b64}.!!!",
            f" {session_token}",
        ):
            with self.assertRaises(InvalidSessionError):
                await service.verify_session(candidate)

    # 8. Expired sessions rejected deterministically
    async def test_expired_session_rejected(self):
        service = AuthService(
            auth_path=self.auth_path,
            owner_token_path=self.token_path,
            session_ttl_seconds=300,
            time_fn=self.clock,
        )
        await service.initialize()
        raw_token = await service.read_owner_token_for_recovery()
        session_token, _ = await service.create_session(raw_token)

        self.clock.advance(299)
        claims = await service.verify_session(session_token)
        self.assertEqual(claims.session_epoch, 1)

        self.clock.advance(1)
        with self.assertRaises(InvalidSessionError):
            await service.verify_session(session_token)

    # 9. Session revocation invalidates active sessions immediately
    async def test_session_revocation_invalidates_existing_sessions(self):
        service = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        await service.initialize()
        raw_token = await service.read_owner_token_for_recovery()
        s1, _ = await service.create_session(raw_token)

        new_epoch = await service.revoke_sessions()
        self.assertEqual(new_epoch, 2)

        with self.assertRaises(InvalidSessionError):
            await service.verify_session(s1)

        s2, _ = await service.create_session(raw_token)
        claims = await service.verify_session(s2)
        self.assertEqual(claims.session_epoch, 2)

    # 10. Credential rotation requires confirmation & invalidates old tokens and sessions
    async def test_credential_rotation_requires_confirmation_and_invalidates_old_credentials(self):
        service = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        await service.initialize()
        old_token = await service.read_owner_token_for_recovery()
        old_session, _ = await service.create_session(old_token)

        with self.assertRaises(InvalidCredentialsError):
            await service.rotate_token("wrong-current-token")

        # Old token & session remain valid after failed rotation confirmation
        self.assertTrue(await service.verify_token(old_token))
        await service.verify_session(old_session)

        new_token = await service.rotate_token(old_token)
        self.assertNotEqual(new_token, old_token)
        self.assertFalse(await service.verify_token(old_token))
        self.assertTrue(await service.verify_token(new_token))
        self.assertEqual(await service.read_owner_token_for_recovery(), new_token)

        with self.assertRaises(InvalidSessionError):
            await service.verify_session(old_session)

        new_session, _ = await service.create_session(new_token)
        claims = await service.verify_session(new_session)
        self.assertEqual(claims.session_epoch, 2)

    # 11. Restart persistence preserves valid credentials, rotated state, and revoked epochs
    async def test_restart_persistence_preserves_tokens_and_revocations(self):
        s1 = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        await s1.initialize()
        token1 = await s1.read_owner_token_for_recovery()
        sess1, _ = await s1.create_session(token1)
        await s1.revoke_sessions()
        sess2, _ = await s1.create_session(token1)

        # Simulate process restart with new AuthService instance
        s2 = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        await s2.initialize()

        self.assertTrue(await s2.verify_token(token1))
        with self.assertRaises(InvalidSessionError):
            await s2.verify_session(sess1)
        claims = await s2.verify_session(sess2)
        self.assertEqual(claims.session_epoch, 2)

        # User may delete .owner_token recovery file after setup; server still loads auth.json
        self.token_path.unlink()
        s3 = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        await s3.initialize()
        self.assertTrue(await s3.verify_token(token1))

    # 12. Corrupted or inconsistent authentication state fails closed and is never regenerated
    async def test_corrupted_or_inconsistent_auth_state_fails_closed(self):
        service = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        with self.assertRaises(AuthNotInitializedError):
            await service.verify_token("anything")

        corrupt_payloads = [
            "",
            "{truncated",
            json.dumps([]),
            json.dumps({"schema_version": 99}),
            json.dumps({
                "schema_version": 1,
                "token_salt": "00" * 16,
                "token_hash": "11" * 32,
                "signing_key": "short",
                "session_epoch": 1,
                "created_at": "2026-01-01T00:00:00Z",
            }),
            json.dumps({
                "schema_version": 1,
                "token_salt": "not-hex" * 6,
                "token_hash": "11" * 32,
                "signing_key": "22" * 32,
                "session_epoch": 1,
                "created_at": "2026-01-01T00:00:00Z",
            }),
            json.dumps({
                "schema_version": 1,
                "token_salt": "00" * 16,
                "token_hash": "11" * 32,
                "signing_key": "22" * 32,
                "session_epoch": 0,
                "created_at": "2026-01-01T00:00:00Z",
            }),
        ]
        for payload in corrupt_payloads:
            self.auth_path.write_text(payload, encoding="utf-8")
            broken = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
            with self.assertRaises(AuthStateError):
                await broken.initialize()
            self.assertFalse(broken.is_initialized)
            # Confirm corrupted file was never silently regenerated
            self.assertEqual(self.auth_path.read_text(encoding="utf-8"), payload)

        # Orphaned .owner_token without auth.json must also fail closed
        self.auth_path.unlink()
        self.token_path.write_text("orphaned-token\n", encoding="utf-8")
        orphan_service = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        with self.assertRaises(AuthStateError):
            await orphan_service.initialize()
        self.assertFalse(self.auth_path.exists())

    # 13. Failed atomic writes leave no partial bootstrap and preserve prior state on rotation
    async def test_failed_atomic_writes_preserve_consistency(self):
        # Case A: Fail during initial auth.json replace -> rolls back .owner_token
        service = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        original_replace = os.replace
        call_count = 0

        def fail_second_replace(src, dst):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise OSError("Simulated disk failure during auth.json replace")
            return original_replace(src, dst)

        with patch("services.auth_service.os.replace", side_effect=fail_second_replace):
            with self.assertRaises(AuthPersistenceError):
                await service.initialize()

        self.assertFalse(service.is_initialized)
        self.assertFalse(self.auth_path.exists())
        self.assertFalse(self.token_path.exists())
        self.assertEqual(list(self.root.glob("*.tmp.*")), [])

        # Case B: Initialize cleanly, then fail during rotation replace -> prior state preserved
        await service.initialize()
        initial_token = await service.read_owner_token_for_recovery()
        initial_auth_raw = self.auth_path.read_text(encoding="utf-8")

        with patch("services.auth_service.os.replace", side_effect=OSError("Simulated failure")):
            with self.assertRaises(AuthPersistenceError):
                await service.rotate_token(initial_token)

        self.assertTrue(await service.verify_token(initial_token))
        self.assertEqual(self.auth_path.read_text(encoding="utf-8"), initial_auth_raw)
        self.assertEqual(await service.read_owner_token_for_recovery(), initial_token)
        self.assertEqual(list(self.root.glob(".*tmp*")), [])

    # 14. Concurrent rotation and verification remain consistent
    async def test_concurrent_rotation_and_verification(self):
        service = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        await service.initialize()
        t0 = await service.read_owner_token_for_recovery()

        async def verifier_loop():
            for _ in range(10):
                res = await service.verify_token(t0)
                self.assertIsInstance(res, bool)
                await asyncio.sleep(0)

        rotate_task = asyncio.create_task(service.rotate_token(t0))
        results = await asyncio.gather(rotate_task, verifier_loop(), verifier_loop())
        t1 = results[0]

        self.assertFalse(await service.verify_token(t0))
        self.assertTrue(await service.verify_token(t1))

        # Sequential verify after lock guarantees restart sees t1 cleanly
        restarted = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        await restarted.initialize()
        self.assertTrue(await restarted.verify_token(t1))

    # 15. Concurrent session revocation remains serialized and deterministic
    async def test_concurrent_session_revocation(self):
        service = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        await service.initialize()
        token = await service.read_owner_token_for_recovery()
        s_initial, _ = await service.create_session(token)

        epochs = await asyncio.gather(
            service.revoke_sessions(),
            service.revoke_sessions(),
            service.revoke_sessions(),
        )
        self.assertEqual(sorted(epochs), [2, 3, 4])
        self.assertEqual(service.session_epoch, 4)

        with self.assertRaises(InvalidSessionError):
            await service.verify_session(s_initial)

    # 16. Credential confidentiality and symlink / reparse point protections
    async def test_credential_confidentiality_and_reparse_protections(self):
        service = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        await service.initialize()

        # Verify no broad principal exists on Windows ACLs or group/other bits on POSIX
        if os.name == "nt":
            import subprocess
            res = subprocess.run(["icacls", str(self.auth_path)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0)
            lower_acl = res.stdout.lower()
            self.assertNotIn("everyone", lower_acl)
            self.assertNotIn("builtin\\users", lower_acl)
            self.assertNotIn("authenticated users", lower_acl)
        else:
            mode = os.lstat(self.auth_path).st_mode
            self.assertEqual(mode & 0o077, 0)

        # Reparse-point / symlink detection on credential load fails closed
        fake_reparse = os.stat_result((
            stat.S_IFREG | 0o600,
            0,
            0,
            1,
            0,
            0,
            100,
            0,
            0,
            0,
        ))
        with (
            patch("services.auth_service.os.lstat", return_value=fake_reparse),
            patch("services.auth_service._is_reparse_point", return_value=True),
        ):
            reloaded = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
            with self.assertRaises(AuthPermissionError):
                await reloaded.initialize()

        # Broad Windows ACL output rejected fail-closed
        if os.name == "nt":
            fake_proc = unittest.mock.MagicMock(
                returncode=0,
                stdout=f"{self.auth_path} BUILTIN\\Users:(R)\n",
            )
            with patch("services.auth_service.subprocess.run", return_value=fake_proc):
                reloaded = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
                with self.assertRaises(AuthPermissionError):
                    await reloaded.initialize()

    # 17. Production data directory must not be modified by tests
    async def test_production_data_dir_has_no_test_auth_artifacts(self):
        service = AuthService(auth_path=self.auth_path, owner_token_path=self.token_path, time_fn=self.clock)
        await service.initialize()
        prod_data = Path(__file__).resolve().parents[1] / "data"
        # Ensure tests never target backend/data implicitly
        self.assertNotEqual(self.auth_path.parent.resolve(), prod_data.resolve())


class RequestIntegrityPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.policy = RequestIntegrityPolicy()

    # 18. Strict Host validation & X-Forwarded-Host non-trust
    def test_host_header_validation_and_forwarded_header_distrust(self):
        self.assertEqual(DEFAULT_ALLOWED_HOSTS, frozenset({"127.0.0.1", "localhost", "::1"}))

        for valid_host in (
            "127.0.0.1",
            "127.0.0.1:8000",
            "localhost",
            "LOCALHOST:5173",
            "[::1]",
            "[::1]:8000",
            "[0:0:0:0:0:0:0:1]:5173",
        ):
            auth = self.policy.validate_headers(method="GET", host_header=valid_host)
            self.assertIn(auth.host, DEFAULT_ALLOWED_HOSTS)

        for untrusted in (
            "evil.com",
            "evil.com:8000",
            "127.0.0.1.evil.com",
            "192.168.1.50:8000",
            "10.0.0.5:8000",
            "host.docker.internal:8000",
            "0.0.0.0:8000",
        ):
            with self.assertRaises(AccessPolicyError) as ctx:
                self.policy.validate_headers(method="GET", host_header=untrusted)
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertEqual(ctx.exception.error_code, "untrusted_host")

        # Duplicate Host headers rejected
        with self.assertRaises(AccessPolicyError):
            self.policy.validate_headers(
                method="GET",
                host_header="127.0.0.1:8000",
                host_header_count=2,
            )

        # Wildcards rejected in allowlist configuration
        with self.assertRaises(ValueError):
            RequestIntegrityPolicy(allowed_hosts={"*"})
        with self.assertRaises(ValueError):
            RequestIntegrityPolicy(allowed_origins={"http://*:5173"})

    # 19. IPv4/IPv6 & malformed authority parsing
    def test_ipv4_ipv6_and_malformed_authority_parsing(self):
        v6 = parse_host_header("[0:0:0:0:0:0:0:1]:8000")
        self.assertTrue(v6.is_ipv6)
        self.assertEqual(v6.host, "::1")
        self.assertEqual(v6.port, 8000)

        v4 = parse_host_header("127.0.0.1:65535")
        self.assertFalse(v4.is_ipv6)
        self.assertEqual(v4.host, "127.0.0.1")
        self.assertEqual(v4.port, 65535)

        malformed_hosts = [
            None,
            "",
            ":8000",
            "127.0.0.1:",
            "127.0.0.1:0",
            "127.0.0.1:65536",
            "127.0.0.1:abc",
            "user@127.0.0.1",
            "127.0.0.1/path",
            "127.0.0.1?q=1",
            "local host:8000",
            "localhost.",
            "[::1",
            "::1]",
            "::1:8000",
            "[::1]extra",
            "[::1]]:8000",
            "[not-ipv6]:8000",
        ]
        for bad in malformed_hosts:
            with self.assertRaises(AccessPolicyError):
                parse_host_header(bad)

    # 20. Origin validation & canonicalization
    def test_origin_validation(self):
        for origin in DEFAULT_ALLOWED_ORIGINS:
            self.policy.validate_headers(
                method="POST",
                host_header="127.0.0.1:8000",
                origin_header=origin,
                has_session_cookie=True,
            )

        self.assertEqual(canonicalize_origin("HTTP://LOCALHOST:5173"), "http://localhost:5173")
        self.assertEqual(canonicalize_origin("http://[0:0:0:0:0:0:0:1]:5173"), "http://[::1]:5173")

        disallowed_origins = [
            "null",
            "https://evil.com",
            "http://localhost:9999",
            "https://localhost:5173",
            "http://127.0.0.1:5173/extra-path",
            "http://user:pass@localhost:5173",
            "file://localhost",
            "ftp://localhost:5173",
        ]
        for bad_origin in disallowed_origins:
            with self.assertRaises(AccessPolicyError) as ctx:
                self.policy.validate_headers(
                    method="GET",
                    host_header="127.0.0.1:8000",
                    origin_header=bad_origin,
                )
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertEqual(ctx.exception.error_code, "disallowed_origin")

    # 21. Cross-site Fetch Metadata rejection
    def test_cross_site_fetch_metadata_rejected(self):
        with self.assertRaises(AccessPolicyError) as ctx:
            self.policy.validate_headers(
                method="POST",
                host_header="127.0.0.1:8000",
                origin_header="http://localhost:5173",
                sec_fetch_site="cross-site",
                has_session_cookie=True,
            )
        self.assertEqual(ctx.exception.error_code, "cross_site_request")

        # same-site without Origin must be rejected
        with self.assertRaises(AccessPolicyError):
            self.policy.validate_headers(
                method="POST",
                host_header="127.0.0.1:8000",
                origin_header=None,
                sec_fetch_site="same-site",
            )

        # unknown Sec-Fetch-Site must fail closed
        with self.assertRaises(AccessPolicyError):
            self.policy.validate_headers(
                method="GET",
                host_header="127.0.0.1:8000",
                sec_fetch_site="unexpected-value",
            )

    # 22. Missing Origin/Sec-Fetch-Site behavior for cookies vs bearer/non-browser calls
    def test_missing_origin_behavior(self):
        # Non-cookie API / CLI request missing Origin & Sec-Fetch-Site is permitted at policy layer
        self.policy.validate_headers(
            method="POST",
            host_header="127.0.0.1:8000",
            origin_header=None,
            sec_fetch_site=None,
            has_session_cookie=False,
        )

        # Safe GET with cookie and no Origin/Sec-Fetch-Site passes policy layer
        self.policy.validate_headers(
            method="GET",
            host_header="127.0.0.1:8000",
            origin_header=None,
            sec_fetch_site=None,
            has_session_cookie=True,
        )

        # Cookie-backed state-changing requests missing BOTH Origin and Sec-Fetch-Site must fail CSRF check
        for mutating_method in ("POST", "PUT", "PATCH", "DELETE"):
            with self.assertRaises(AccessPolicyError) as ctx:
                self.policy.validate_headers(
                    method=mutating_method,
                    host_header="127.0.0.1:8000",
                    origin_header=None,
                    sec_fetch_site=None,
                    has_session_cookie=True,
                )
            self.assertEqual(ctx.exception.error_code, "missing_csrf_origin")

    # 23. ASGI Middleware end-to-end verification on isolated app
    async def test_access_integrity_middleware_enforces_host_and_ignores_forwarded_headers(self):
        test_app = FastAPI()
        test_app.add_middleware(AccessIntegrityMiddleware, policy=self.policy)

        @test_app.post("/probe")
        async def probe():
            return {"ok": True}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app),
            base_url="http://127.0.0.1:8000",
        ) as client:
            ok_resp = await client.post(
                "/probe",
                headers={"Origin": "http://localhost:5173", "Sec-Fetch-Site": "same-site"},
            )
            self.assertEqual(ok_resp.status_code, 200)

            # Spoofed Host rejected even if X-Forwarded-Host claims localhost
            rebinding_resp = await client.post(
                "/probe",
                headers={
                    "Host": "attacker.example:8000",
                    "X-Forwarded-Host": "127.0.0.1:8000",
                    "Forwarded": "host=localhost",
                },
            )
            self.assertEqual(rebinding_resp.status_code, 403)
            self.assertEqual(rebinding_resp.json()["error_code"], "untrusted_host")

            # Cross-site browser request rejected
            csrf_resp = await client.post(
                "/probe",
                headers={
                    "Host": "127.0.0.1:8000",
                    "Origin": "https://evil.com",
                    "Sec-Fetch-Site": "cross-site",
                },
            )
            self.assertEqual(csrf_resp.status_code, 403)

    # 24. Git exclusion of credential artifacts
    def test_credential_files_excluded_by_gitignore(self):
        repo_root = Path(__file__).resolve().parents[2]
        gitignore_text = (repo_root / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("backend/data/auth.json", gitignore_text)
        self.assertIn("backend/data/.owner_token", gitignore_text)


class _SpyRuntime(RuntimeAdapter):
    def __init__(self) -> None:
        self.list_calls = 0
        self.chat_calls = 0
        self.stream_calls = 0
        self.pull_calls = 0
        self.delete_calls = 0

    @property
    def runtime_name(self) -> str:
        return "ollama"

    @property
    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(
            supports_chat=True,
            supports_chat_stream=True,
            can_list_models=True,
            can_pull_models=True,
            can_delete_models=True,
            has_byte_progress=True,
        )

    async def check_connection(self) -> bool:
        return True

    async def list_models(self) -> list[dict[str, object]]:
        self.list_calls += 1
        return [{"name": "llama3.2:3b", "model": "llama3.2:3b"}]

    async def chat(self, request: RuntimeChatRequest | dict[str, object]) -> RuntimeChatResult:
        self.chat_calls += 1
        return RuntimeChatResult(content="Authenticated reply", done=True)

    async def chat_stream(self, request: RuntimeChatRequest | dict[str, object]):
        self.stream_calls += 1
        yield RuntimeChatChunk(delta="Hello ", done=False)
        yield RuntimeChatChunk(delta="owner!", done=True)

    async def pull_model(self, model: str, on_progress=None) -> None:
        self.pull_calls += 1

    async def delete_model(self, model: str) -> None:
        self.delete_calls += 1


class EndToEndAccessEnforcementTests(unittest.IsolatedAsyncioTestCase):
    """
    End-to-end integration tests exercising the live FastAPI app, real
    AccessIntegrityMiddleware, and real require_auth enforcement without overrides.
    """

    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.auth_path = self.root / "auth.json"
        self.token_path = self.root / ".owner_token"
        self.config_path = self.root / "config.json"
        self.conv_db_path = self.root / "test_conversations.db"
        self.reg_db_path = self.root / "test_registry.db"
        self.clock = FakeClock()

        self.connections: list[sqlite3.Connection] = []

        def isolated_reg_conn(db_path=None):
            target = self.reg_db_path if db_path is None else db_path
            conn = sqlite3.connect(str(target))
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            self.connections.append(conn)
            return conn

        async def isolated_conv_dep():
            conn = storage.get_connection(self.conv_db_path)
            try:
                yield conn
            finally:
                conn.close()

        self.reg_patch1 = patch.object(model_registry, "get_connection", isolated_reg_conn)
        self.reg_patch2 = patch.object(main, "get_connection", isolated_reg_conn)
        self.reg_path_patch = patch.object(model_registry, "DATABASE_PATH", self.reg_db_path)
        self.conv_path_patch = patch.object(storage, "DATABASE_PATH", self.conv_db_path)
        self.conv_provider_patch = patch.object(
            dependencies, "get_conversations_db_provider", lambda: storage.get_connection(self.conv_db_path)
        )
        self.reg_patch1.start()
        self.reg_patch2.start()
        self.reg_path_patch.start()
        self.conv_path_patch.start()
        self.conv_provider_patch.start()

        main.app.dependency_overrides[dependencies.get_conversations_db_connection] = isolated_conv_dep

        model_registry.initialize_registry(self.reg_db_path)
        storage.initialize_database(self.conv_db_path)

        self.auth_service = AuthService(
            auth_path=self.auth_path,
            owner_token_path=self.token_path,
            session_ttl_seconds=600,
            time_fn=self.clock,
        )
        await self.auth_service.initialize()
        self.owner_token = await self.auth_service.read_owner_token_for_recovery()

        self.runtime_service = RuntimeService(config_path=self.config_path)
        await self.runtime_service.initialize()
        self.spy_runtime = _SpyRuntime()

        self.orig_auth = getattr(main.app.state, "auth_service", None)
        self.orig_runtime_svc = getattr(main.app.state, "runtime_service", None)
        self.orig_runtime = getattr(main.app.state, "runtime", None)
        self.orig_http = getattr(main.app.state, "http_client", None)

        main.app.state.auth_service = self.auth_service
        main.app.state.runtime_service = self.runtime_service
        main.app.state.runtime = self.spy_runtime
        main.app.state.http_client = self.runtime_service.get_http_client()

    async def asyncTearDown(self) -> None:
        await self.runtime_service.aclose()
        main.app.dependency_overrides.clear()
        main.app.state.auth_service = self.orig_auth
        main.app.state.runtime_service = self.orig_runtime_svc
        main.app.state.runtime = self.orig_runtime
        main.app.state.http_client = self.orig_http

        for conn in self.connections:
            try:
                conn.close()
            except Exception:
                pass

        self.reg_patch1.stop()
        self.reg_patch2.stop()
        self.reg_path_patch.stop()
        self.conv_path_patch.stop()
        self.conv_provider_patch.stop()
        self.temp_dir.cleanup()

    def _client(self, base_url: str = "http://127.0.0.1:8000", headers: dict[str, str] | None = None):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url=base_url,
            headers=headers or {},
        )

    # 25. Unauthorized business routes return 401 and docs are disabled by default
    async def test_all_business_endpoints_reject_unauthenticated_and_docs_disabled(self):
        # Seed a private conversation first directly in temp storage
        db = storage.get_connection(self.conv_db_path)
        try:
            with db:
                conv = storage.create_conversation(db, model="llama3.2:3b", title="Private Secret Chat")
        finally:
            db.close()

        async with self._client() as client:
            health_resp = await client.get("/health")
            self.assertEqual(health_resp.status_code, 200)

            for doc_path in ("/docs", "/redoc", "/openapi.json"):
                doc_resp = await client.get(doc_path)
                self.assertEqual(doc_resp.status_code, 404, f"Expected {doc_path} disabled by default")

            status_resp = await client.get("/api/auth/status")
            self.assertEqual(status_resp.status_code, 200)
            self.assertEqual(status_resp.json(), {"authenticated": False, "auth_method": None})
            self.assertIn("no-store", status_resp.headers.get("cache-control", ""))

            protected_calls = [
                ("GET", "/api/runtime/status", None),
                ("GET", "/api/settings/runtime", None),
                ("POST", "/api/settings/runtime/test", {"runtime_type": "ollama", "base_url": "http://127.0.0.1:11434"}),
                ("PUT", "/api/settings/runtime", {"runtime_type": "ollama", "base_url": "http://192.168.1.99:11434"}),
                ("GET", "/api/models", None),
                ("POST", "/api/models/pull", {"model": "new-model:1b"}),
                ("GET", "/api/models/pull/active", None),
                ("GET", "/api/models/pull/job-1", None),
                ("POST", "/api/models/delete", {"model": "llama3.2:3b"}),
                ("POST", "/api/registry/sync", None),
                ("POST", "/api/registry/sync/ollama", None),
                ("POST", "/api/registry/models", {"canonical_name": "evil:1b", "display_name": "Evil"}),
                ("GET", "/api/registry/models", None),
                ("POST", "/api/conversations", {"model": "llama3.2:3b", "title": "Unauthorized"}),
                ("GET", "/api/conversations", None),
                ("GET", f"/api/conversations/{conv['id']}", None),
                ("PATCH", f"/api/conversations/{conv['id']}", {"title": "Hijacked"}),
                ("DELETE", f"/api/conversations/{conv['id']}", None),
                ("POST", f"/api/conversations/{conv['id']}/operations/op1/cancel", None),
                ("POST", "/api/chat", {"model": "llama3.2:3b", "message": "hi"}),
                ("POST", "/api/chat/stream", {"model": "llama3.2:3b", "message": "hi"}),
                ("POST", "/api/auth/logout", None),
                ("POST", "/api/auth/rotate", {"current_token": self.owner_token}),
            ]

            with patch("services.runtime_service.test_runtime_connection", new_callable=AsyncMock) as mock_probe:
                for method, path, body in protected_calls:
                    resp = await client.request(method, path, json=body)
                    self.assertEqual(resp.status_code, 401, f"{method} {path} should return 401, got {resp.status_code}")
                    self.assertEqual(resp.headers.get("www-authenticate"), "Bearer")
                    self.assertNotIn("Private Secret Chat", resp.text)

                self.assertEqual(mock_probe.call_count, 0)

        # Verify zero prohibited side effects
        self.assertEqual(self.spy_runtime.list_calls, 0)
        self.assertEqual(self.spy_runtime.chat_calls, 0)
        self.assertEqual(self.spy_runtime.stream_calls, 0)
        self.assertEqual(self.spy_runtime.pull_calls, 0)
        self.assertEqual(self.spy_runtime.delete_calls, 0)
        self.assertFalse(self.config_path.exists())
        self.assertEqual(model_registry.list_active_pull_jobs(), [])
        db = storage.get_connection(self.conv_db_path)
        try:
            kept = storage.get_conversation(db, conv["id"])
            self.assertIsNotNone(kept)
            self.assertEqual(kept["title"], "Private Secret Chat")
        finally:
            db.close()

    # 26. Bearer authentication, session cookies, streaming auth, and credential redaction
    async def test_bearer_and_session_auth_and_streaming(self):
        # Malformed auth payload returns 422 without echoing credential
        async with self._client() as anon:
            bad_val = await anon.post("/api/auth/session", json={"token": ""})
            self.assertEqual(bad_val.status_code, 422)
            self.assertIn("no-store", bad_val.headers.get("cache-control", ""))

            bad_login = await anon.post(
                "/api/auth/session",
                json={"token": "wrong-secret-candidate"},
                headers={"Origin": "http://localhost:5173", "Sec-Fetch-Site": "same-site"},
            )
            self.assertEqual(bad_login.status_code, 401)
            self.assertNotIn("wrong-secret-candidate", bad_login.text)
            self.assertNotIn(SESSION_COOKIE_NAME, bad_login.cookies)

        # Valid bearer authentication works including SSE streaming
        async with self._client(headers={"Authorization": f"Bearer {self.owner_token}"}) as bearer_client:
            st = await bearer_client.get("/api/auth/status")
            self.assertEqual(st.status_code, 200)
            self.assertEqual(st.json(), {"authenticated": True, "auth_method": "bearer"})

            models_resp = await bearer_client.get("/api/models")
            self.assertEqual(models_resp.status_code, 200)

            stream_resp = await bearer_client.post(
                "/api/chat/stream",
                json={"model": "llama3.2:3b", "message": "hello"},
            )
            self.assertEqual(stream_resp.status_code, 200)
            self.assertIn("text/event-stream", stream_resp.headers["content-type"])
            self.assertIn("Hello ", stream_resp.text)
            self.assertIn("owner!", stream_resp.text)
            self.assertEqual(self.spy_runtime.stream_calls, 1)

        # Session cookie creation (with Vite proxy origin headers) & usage
        async with self._client(
            base_url="http://localhost:5173",
            headers={"Origin": "http://localhost:5173", "Sec-Fetch-Site": "same-origin"},
        ) as cookie_client:
            login_resp = await cookie_client.post(
                "/api/auth/session",
                json={"token": self.owner_token},
            )
            self.assertEqual(login_resp.status_code, 200)
            self.assertEqual(login_resp.json()["authenticated"], True)
            self.assertIn("no-store", login_resp.headers.get("cache-control", ""))
            self.assertNotIn(self.owner_token, login_resp.text)

            raw_set_cookie = login_resp.headers.get("set-cookie", "")
            self.assertIn("HttpOnly", raw_set_cookie)
            self.assertIn("SameSite=strict", raw_set_cookie)
            self.assertIn("Path=/api", raw_set_cookie)
            self.assertNotIn("Domain=", raw_set_cookie)

            # Subsequent cookie calls succeed transparently (including state changes with Same-Origin)
            conv_resp = await cookie_client.post(
                "/api/conversations",
                json={"model": "llama3.2:3b", "title": "Authenticated Session Chat"},
            )
            self.assertEqual(conv_resp.status_code, 201)

            stream_cookie_resp = await cookie_client.post(
                "/api/chat/stream",
                json={"model": "llama3.2:3b", "message": "cookie stream"},
            )
            self.assertEqual(stream_cookie_resp.status_code, 200)
            self.assertIn("owner!", stream_cookie_resp.text)

            # Session expires cleanly
            self.clock.advance(601)
            expired_resp = await cookie_client.get("/api/models")
            self.assertEqual(expired_resp.status_code, 401)

    # 27. Logout and token rotation invalidate prior sessions and bearer tokens immediately
    async def test_logout_and_rotation_invalidate_credentials_cleanly(self):
        async with self._client(
            headers={"Origin": "http://localhost:5173", "Sec-Fetch-Site": "same-site"}
        ) as client:
            login_resp = await client.post("/api/auth/session", json={"token": self.owner_token})
            self.assertEqual(login_resp.status_code, 200)
            captured_cookie = login_resp.cookies.get(SESSION_COOKIE_NAME)
            self.assertTrue(captured_cookie)

            logout_resp = await client.post("/api/auth/logout")
            self.assertEqual(logout_resp.status_code, 200)
            self.assertEqual(logout_resp.json()["scope"], "all_sessions")

            # Replaying old session cookie fails closed
            replay_resp = await client.get(
                "/api/models",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={captured_cookie}"},
            )
            self.assertEqual(replay_resp.status_code, 401)

        # Rotation requires fresh current_token confirmation
        async with self._client(
            headers={"Authorization": f"Bearer {self.owner_token}"}
        ) as rot_client:
            bad_rot = await rot_client.post("/api/auth/rotate", json={"current_token": "wrong"})
            self.assertEqual(bad_rot.status_code, 401)
            self.assertTrue(await self.auth_service.verify_token(self.owner_token))

            # Mint a fresh session before rotating to prove rotation revokes sessions too
            sess_val, _ = await self.auth_service.create_session(self.owner_token)

            good_rot = await rot_client.post(
                "/api/auth/rotate",
                json={"current_token": self.owner_token},
            )
            self.assertEqual(good_rot.status_code, 200)
            self.assertIn("no-store", good_rot.headers.get("cache-control", ""))
            new_token = good_rot.json()["new_token"]
            self.assertNotEqual(new_token, self.owner_token)

            # Old bearer token fails
            old_bearer_resp = await rot_client.get("/api/models")
            self.assertEqual(old_bearer_resp.status_code, 401)

        async with self._client() as check_client:
            # Pre-rotation session cookie fails
            old_sess_resp = await check_client.get(
                "/api/models",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={sess_val}"},
            )
            self.assertEqual(old_sess_resp.status_code, 401)

            # New bearer token succeeds
            new_bearer_resp = await check_client.get(
                "/api/models",
                headers={"Authorization": f"Bearer {new_token}"},
            )
            self.assertEqual(new_bearer_resp.status_code, 200)

    # 28. Explicit conflicting credentials policy & missing AuthService fail-closed
    async def test_conflicting_credentials_and_missing_auth_service_fail_closed(self):
        valid_session, _ = await self.auth_service.create_session(self.owner_token)

        async with self._client() as client:
            # Malformed/non-Bearer Authorization cannot fall back to a valid cookie
            resp1 = await client.get(
                "/api/models",
                headers={
                    "Authorization": "Basic dXNlcjpwYXNz",
                    "Cookie": f"{SESSION_COOKIE_NAME}={valid_session}",
                },
            )
            self.assertEqual(resp1.status_code, 401)

            # Invalid Bearer token cannot fall back to a valid cookie
            resp2 = await client.get(
                "/api/models",
                headers={
                    "Authorization": "Bearer wrong-token",
                    "Cookie": f"{SESSION_COOKIE_NAME}={valid_session}",
                },
            )
            self.assertEqual(resp2.status_code, 401)

            # Valid Bearer token with revoked/tampered cookie is rejected cleanly
            resp3 = await client.get(
                "/api/models",
                headers={
                    "Authorization": f"Bearer {self.owner_token}",
                    "Cookie": f"{SESSION_COOKIE_NAME}=tampered.cookie",
                },
            )
            self.assertEqual(resp3.status_code, 401)

        # Missing AuthService fails closed with 503
        main.app.state.auth_service = None
        async with self._client(headers={"Authorization": f"Bearer {self.owner_token}"}) as client:
            fail_closed = await client.get("/api/models")
            self.assertEqual(fail_closed.status_code, 503)

    # 29. Request integrity enforcement in live ASGI pipeline (Host, DNS rebinding, CSRF, IPv6)
    async def test_live_request_integrity_host_csrf_and_loopback_ipv6(self):
        valid_session, _ = await self.auth_service.create_session(self.owner_token)

        # Host mismatch / DNS rebinding rejected 403 even with valid Bearer token
        async with self._client(
            base_url="http://evil.com:8000",
            headers={
                "Authorization": f"Bearer {self.owner_token}",
                "X-Forwarded-Host": "127.0.0.1:8000",
            },
        ) as evil_host:
            r_host = await evil_host.get("/api/models")
            self.assertEqual(r_host.status_code, 403)

        # Cross-site Origin & Fetch Metadata rejected 403
        async with self._client(
            headers={
                "Authorization": f"Bearer {self.owner_token}",
                "Origin": "https://evil.com",
                "Sec-Fetch-Site": "cross-site",
            },
        ) as csrf_client:
            r_csrf = await csrf_client.post("/api/conversations", json={"model": "llama3.2:3b"})
            self.assertEqual(r_csrf.status_code, 403)

        # Cookie-authenticated state mutation missing BOTH Origin and Sec-Fetch-Site rejected 403
        async with self._client() as cookie_csrf:
            r_cookie_csrf = await cookie_csrf.post(
                "/api/models/delete",
                json={"model": "llama3.2:3b"},
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={valid_session}"},
            )
            self.assertEqual(r_cookie_csrf.status_code, 403)
            self.assertEqual(self.spy_runtime.delete_calls, 0)

        # IPv6 loopback host works cleanly
        async with self._client(
            base_url="http://[::1]:8000",
            headers={"Authorization": f"Bearer {self.owner_token}"},
        ) as v6_client:
            r_v6 = await v6_client.get("/api/models")
            self.assertEqual(r_v6.status_code, 200)

    # 30. Full lifespan restart persistence, corrupted startup fail-closed, and multi-worker guard
    async def test_lifespan_restart_persistence_corrupt_startup_and_multi_worker_guard(self):
        with patch.dict(
            os.environ,
            {
                "OPENMODELHUB_DATA_DIR": str(self.root),
                "OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR": "1",
            },
        ):
            # Clean startup #1 loads existing self.auth_path
            async with main.lifespan(main.app):
                async with self._client(
                    headers={"Authorization": f"Bearer {self.owner_token}"}
                ) as c1:
                    r_rot = await c1.post(
                        "/api/auth/rotate",
                        json={"current_token": self.owner_token},
                    )
                    self.assertEqual(r_rot.status_code, 200)
                    rotated_token = r_rot.json()["new_token"]

            # Restart #2: old token stays rejected, rotated token persists and works
            async with main.lifespan(main.app):
                main.app.state.runtime = self.spy_runtime
                async with self._client() as c2:
                    r_old = await c2.get(
                        "/api/models",
                        headers={"Authorization": f"Bearer {self.owner_token}"},
                    )
                    self.assertEqual(r_old.status_code, 401)
                    r_new = await c2.get(
                        "/api/models",
                        headers={"Authorization": f"Bearer {rotated_token}"},
                    )
                    self.assertEqual(r_new.status_code, 200)
                    st = await c2.get(
                        "/api/auth/status",
                        headers={"Authorization": f"Bearer {rotated_token}"},
                    )
                    self.assertEqual(st.status_code, 200)
                    self.assertEqual(st.json(), {"authenticated": True, "auth_method": "bearer"})

            # Corrupted auth.json must fail lifespan startup closed without regenerating
            corrupt_data = "{broken-json"
            self.auth_path.write_text(corrupt_data, encoding="utf-8")
            with self.assertRaises(AuthStateError):
                async with main.lifespan(main.app):
                    pass
            self.assertEqual(self.auth_path.read_text(encoding="utf-8"), corrupt_data)

            # Multi-worker startup must be explicitly rejected
            with patch.dict(os.environ, {"UVICORN_WORKERS": "4"}):
                with self.assertRaises(RuntimeError) as ctx:
                    async with main.lifespan(main.app):
                        pass
                self.assertIn("single-worker execution", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
