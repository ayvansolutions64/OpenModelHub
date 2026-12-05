"""
OpenModelHub - Owner Authentication & Session Service (Milestone 113 Phase 113B)

Provides local-first single-owner authentication primitives using only Python
standard libraries:
- High-entropy 256-bit owner access tokens verified in constant time.
- Salted HMAC-SHA256 verifier persisted atomically in auth.json.
- Restrictive file permissions and Windows ACL verification (fail-closed).
- Symlink / NTFS reparse-point rejection on credential and parent paths.
- HMAC-SHA256 signed session tokens with bounded lifetimes and epoch revocation.
- Atomic credential rotation and global session invalidation.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import time
import uuid

from config import get_auth_path, get_owner_token_path, validate_storage_path

AUTH_SCHEMA_VERSION = 1
SESSION_FORMAT_VERSION = 1
SESSION_COOKIE_NAME = "omh_session"
SESSION_COOKIE_PATH = "/api"
DEFAULT_SESSION_TTL_SECONDS = 43200  # 12 hours
MIN_SESSION_TTL_SECONDS = 60
MAX_SESSION_TTL_SECONDS = 604800  # 7 days
MAX_CLOCK_SKEW_SECONDS = 60
MIN_TOKEN_ENTROPY_BYTES = 32  # 256 bits
MAX_CREDENTIAL_INPUT_LENGTH = 512
MAX_SESSION_TOKEN_LENGTH = 2048

# Windows ACE principals that must never hold access on owner credential files
_FORBIDDEN_WINDOWS_PRINCIPALS = (
    "\\everyone:",
    "everyone:",
    "builtin\\users:",
    "\\users:",
    "nt authority\\authenticated users:",
    "authenticated users:",
    "nt authority\\interactive:",
    "builtin\\guests:",
    "anonymous logon:",
)


class AuthError(Exception):
    """Base exception for authentication and credential management failures."""


class AuthNotInitializedError(AuthError):
    """Raised when AuthService is accessed before successful initialization."""


class AuthStateError(AuthError):
    """Raised when persisted authentication state is missing, corrupt, or inconsistent."""


class AuthPermissionError(AuthStateError):
    """Raised when credential file confidentiality or link safety cannot be established."""


class AuthPersistenceError(AuthError):
    """Raised when atomic persistence of authentication state fails."""


class InvalidCredentialsError(AuthError):
    """Raised when a candidate owner token is empty, malformed, or invalid."""


class InvalidSessionError(AuthError):
    """Raised when a session token is malformed, tampered, expired, or revoked."""


@dataclass(frozen=True)
class AuthState:
    schema_version: int
    token_salt: str
    token_hash: str
    signing_key: str
    session_epoch: int
    created_at: str
    rotated_at: str | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "schema_version": self.schema_version,
            "token_salt": self.token_salt,
            "token_hash": self.token_hash,
            "signing_key": self.signing_key,
            "session_epoch": self.session_epoch,
            "created_at": self.created_at,
        }
        if self.rotated_at is not None:
            payload["rotated_at"] = self.rotated_at
        return payload


@dataclass(frozen=True)
class SessionClaims:
    session_id: str
    issued_at: int
    expires_at: int
    session_epoch: int
    version: int


def _utc_now_iso(now_ts: float | None = None) -> str:
    ts = now_ts if now_ts is not None else time.time()
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    if not text or not text.isascii():
        raise ValueError("Invalid base64url encoding.")
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _compute_token_verifier(raw_token: str, salt_hex: str) -> str:
    salt_bytes = bytes.fromhex(salt_hex)
    return hmac.new(salt_bytes, raw_token.encode("utf-8"), hashlib.sha256).hexdigest()


def _is_valid_token_format(token: object) -> bool:
    if not isinstance(token, str):
        return False
    if not token or len(token) > MAX_CREDENTIAL_INPUT_LENGTH:
        return False
    if token != token.strip():
        return False
    if not token.isascii():
        return False
    return not any(ord(ch) < 32 or ch.isspace() for ch in token)


def _path_exists_or_link(path: Path) -> bool:
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise AuthPermissionError(f"Cannot inspect credential path '{path.name}': {exc}") from exc


def _is_reparse_point(stat_result: os.stat_result) -> bool:
    attrs = getattr(stat_result, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attrs & reparse_flag)


def _assert_safe_credential_path(path: Path, *, allow_dir: bool = False) -> None:
    """Reject symlinks, NTFS reparse points, and unexpected file types."""
    if not _path_exists_or_link(path):
        return
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise AuthPermissionError(f"Unable to lstat '{path.name}': {exc}") from exc

    if stat.S_ISLNK(st.st_mode) or path.is_symlink() or _is_reparse_point(st):
        raise AuthPermissionError(
            f"Refusing to access symlink or reparse point at '{path.name}'."
        )
    if not allow_dir and stat.S_ISDIR(st.st_mode):
        raise AuthPermissionError(f"Expected regular file at '{path.name}', found directory.")
    if allow_dir and not stat.S_ISDIR(st.st_mode):
        raise AuthPermissionError(f"Expected directory at '{path.name}', found non-directory.")


def _get_windows_current_user_sid() -> str:
    proc = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise AuthPermissionError("Unable to determine current Windows user SID for ACL setup.")
    last_field = proc.stdout.strip().splitlines()[-1].split(",")[-1].strip().strip('"')
    if not last_field.startswith("S-1-"):
        raise AuthPermissionError("Unexpected Windows user SID format returned by OS.")
    return last_field


def _apply_restrictive_permissions(path: Path) -> None:
    """Enforce owner-only access on POSIX (0600) and Windows (explicit SID DACL)."""
    _assert_safe_credential_path(path, allow_dir=False)
    if os.name == "nt":
        sid = _get_windows_current_user_sid()
        proc = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(F)"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise AuthPermissionError(
                f"Failed to restrict Windows ACL permissions on '{path.name}'."
            )
    else:
        try:
            os.chmod(path, 0o600)
        except OSError as exc:
            raise AuthPermissionError(
                f"Failed to set 0600 permissions on '{path.name}': {exc}"
            ) from exc


def _verify_existing_permissions(path: Path) -> None:
    """Verify existing credential file link safety and confidentiality."""
    _assert_safe_credential_path(path.parent, allow_dir=True)
    _assert_safe_credential_path(path, allow_dir=False)

    if not _path_exists_or_link(path):
        raise AuthStateError(f"Missing required credential file '{path.name}'.")

    if os.name == "nt":
        proc = subprocess.run(
            ["icacls", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            raise AuthPermissionError(
                f"Cannot verify Windows ACL protections on '{path.name}'."
            )
        acl_lower = proc.stdout.lower()
        for forbidden in _FORBIDDEN_WINDOWS_PRINCIPALS:
            if forbidden in acl_lower:
                raise AuthPermissionError(
                    f"Credential file '{path.name}' exposes permissions to broad principal."
                )
    else:
        st = os.lstat(path)
        if (st.st_mode & 0o077) != 0:
            raise AuthPermissionError(
                f"Credential file '{path.name}' must not be accessible by group or others."
            )


def _atomic_write_restricted(target_path: Path, content: str) -> None:
    """
    Persist sensitive text atomically with restrictive permissions applied before
    secret material is written and re-verified after replacement.
    """
    parent = target_path.parent
    parent.mkdir(parents=True, exist_ok=True)
    _assert_safe_credential_path(parent, allow_dir=True)
    if _path_exists_or_link(target_path):
        _assert_safe_credential_path(target_path, allow_dir=False)

    temp_path = parent / f".{target_path.name}.tmp.{uuid.uuid4().hex}"
    fd: int | None = None
    try:
        fd = os.open(
            temp_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        os.close(fd)
        fd = None

        _apply_restrictive_permissions(temp_path)

        with open(temp_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())

        os.replace(temp_path, target_path)
        _verify_existing_permissions(target_path)
    except AuthPermissionError:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if _path_exists_or_link(temp_path):
            try:
                temp_path.unlink()
            except OSError:
                pass
        raise
    except Exception as exc:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if _path_exists_or_link(temp_path):
            try:
                temp_path.unlink()
            except OSError:
                pass
        raise AuthPersistenceError(
            f"Failed to persist credential file '{target_path.name}': {exc}"
        ) from exc


def _validate_auth_state_payload(raw_text: str) -> AuthState:
    if not raw_text or not raw_text.strip():
        raise AuthStateError("Authentication state file is empty or truncated.")
    try:
        data = json.loads(raw_text)
    except Exception as exc:
        raise AuthStateError(f"Authentication state file contains malformed JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise AuthStateError("Authentication state root must be a JSON object.")

    version = data.get("schema_version")
    if isinstance(version, bool) or version != AUTH_SCHEMA_VERSION:
        raise AuthStateError(f"Unsupported authentication state schema version: {version!r}.")

    token_salt = data.get("token_salt")
    token_hash = data.get("token_hash")
    signing_key = data.get("signing_key")
    session_epoch = data.get("session_epoch")
    created_at = data.get("created_at")
    rotated_at = data.get("rotated_at")

    for label, hex_val in (
        ("token_salt", token_salt),
        ("token_hash", token_hash),
        ("signing_key", signing_key),
    ):
        if not isinstance(hex_val, str) or len(hex_val) < 32:
            raise AuthStateError(f"Authentication state field '{label}' is invalid.")
        try:
            bytes.fromhex(hex_val)
        except ValueError as exc:
            raise AuthStateError(f"Authentication state field '{label}' is not valid hex.") from exc

    if len(signing_key) < 64:
        raise AuthStateError("Authentication signing key is shorter than minimum 256-bit requirement.")

    if isinstance(session_epoch, bool) or not isinstance(session_epoch, int) or session_epoch < 1:
        raise AuthStateError("Authentication state field 'session_epoch' must be a positive integer.")

    if not isinstance(created_at, str) or not created_at.strip():
        raise AuthStateError("Authentication state field 'created_at' is invalid.")

    if rotated_at is not None and (not isinstance(rotated_at, str) or not rotated_at.strip()):
        raise AuthStateError("Authentication state field 'rotated_at' is invalid.")

    return AuthState(
        schema_version=version,
        token_salt=token_salt,
        token_hash=token_hash,
        signing_key=signing_key,
        session_epoch=session_epoch,
        created_at=created_at,
        rotated_at=rotated_at,
    )


class AuthService:
    """
    Isolated per-instance owner credential and browser session manager.
    Holds zero module-global mutable authentication state.
    """

    def __init__(
        self,
        auth_path: Path | None = None,
        owner_token_path: Path | None = None,
        session_ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS,
        time_fn: Callable[[], float] | None = None,
    ) -> None:
        if (
            isinstance(session_ttl_seconds, bool)
            or not isinstance(session_ttl_seconds, int)
            or session_ttl_seconds < MIN_SESSION_TTL_SECONDS
            or session_ttl_seconds > MAX_SESSION_TTL_SECONDS
        ):
            raise ValueError(
                f"session_ttl_seconds must be between {MIN_SESSION_TTL_SECONDS} and {MAX_SESSION_TTL_SECONDS}."
            )

        if auth_path is not None:
            self._auth_path = validate_storage_path(auth_path)
            self._owner_token_path = (
                validate_storage_path(owner_token_path)
                if owner_token_path is not None
                else validate_storage_path(self._auth_path.parent / ".owner_token")
            )
        else:
            self._auth_path = get_auth_path()
            self._owner_token_path = (
                validate_storage_path(owner_token_path)
                if owner_token_path is not None
                else get_owner_token_path()
            )
        self._session_ttl_seconds = session_ttl_seconds
        self._time_fn = time_fn or time.time
        self._lock = asyncio.Lock()
        self._state: AuthState | None = None

    def __repr__(self) -> str:
        return (
            f"AuthService(auth_path={str(self._auth_path)!r}, "
            f"initialized={self._state is not None})"
        )

    @property
    def is_initialized(self) -> bool:
        return self._state is not None

    @property
    def session_epoch(self) -> int:
        if self._state is None:
            raise AuthNotInitializedError("AuthService has not been initialized.")
        return self._state.session_epoch

    def _require_state(self) -> AuthState:
        if self._state is None:
            raise AuthNotInitializedError(
                "Authentication service is not initialized or failed closed."
            )
        return self._state

    def _verify_token_against_state(self, state: AuthState, token: object) -> bool:
        if not _is_valid_token_format(token):
            return False
        assert isinstance(token, str)
        candidate_hash = _compute_token_verifier(token, state.token_salt)
        return hmac.compare_digest(candidate_hash, state.token_hash)

    def _build_new_token_pair(self) -> tuple[str, str, str]:
        raw_token = secrets.token_urlsafe(MIN_TOKEN_ENTROPY_BYTES)
        salt_hex = secrets.token_hex(16)
        verifier_hex = _compute_token_verifier(raw_token, salt_hex)
        return raw_token, salt_hex, verifier_hex

    async def initialize(self) -> None:
        """
        Load existing persisted authentication state or perform atomic first-time setup.
        Fails closed on corrupt, truncated, inconsistent, or insecurely permissioned files.
        """
        async with self._lock:
            self._state = None
            validate_storage_path(self._auth_path)
            validate_storage_path(self._owner_token_path)
            parent = self._auth_path.parent
            if _path_exists_or_link(parent):
                _assert_safe_credential_path(parent, allow_dir=True)

            auth_exists = _path_exists_or_link(self._auth_path)
            token_exists = _path_exists_or_link(self._owner_token_path)

            if auth_exists:
                _verify_existing_permissions(self._auth_path)
                if token_exists:
                    _verify_existing_permissions(self._owner_token_path)
                try:
                    raw_text = self._auth_path.read_text(encoding="utf-8")
                except OSError as exc:
                    raise AuthStateError(
                        f"Unable to read authentication state file: {exc}"
                    ) from exc
                self._state = _validate_auth_state_payload(raw_text)
                return

            if token_exists:
                # Never silently overwrite or trust an orphaned recovery file when auth.json is absent.
                _assert_safe_credential_path(self._owner_token_path, allow_dir=False)
                raise AuthStateError(
                    "Owner recovery token file exists without corresponding authentication state."
                )

            # First initialization: generate owner token and signing key, persist atomically.
            raw_token, salt_hex, verifier_hex = self._build_new_token_pair()
            initial_state = AuthState(
                schema_version=AUTH_SCHEMA_VERSION,
                token_salt=salt_hex,
                token_hash=verifier_hex,
                signing_key=secrets.token_hex(32),
                session_epoch=1,
                created_at=_utc_now_iso(self._time_fn()),
            )
            state_json = json.dumps(initial_state.to_dict(), indent=2)

            _atomic_write_restricted(self._owner_token_path, f"{raw_token}\n")
            try:
                _atomic_write_restricted(self._auth_path, state_json)
            except Exception:
                # Roll back newly created owner recovery file so no inconsistent partial bootstrap remains.
                if _path_exists_or_link(self._owner_token_path):
                    try:
                        self._owner_token_path.unlink()
                    except OSError:
                        pass
                raise

            self._state = initial_state

    async def verify_token(self, token: object) -> bool:
        """Verify candidate owner access token in constant time."""
        async with self._lock:
            validate_storage_path(self._auth_path)
            validate_storage_path(self._owner_token_path)
            state = self._require_state()
            return self._verify_token_against_state(state, token)

    async def authenticate_token(self, token: object) -> None:
        """Validate candidate owner token or raise InvalidCredentialsError."""
        async with self._lock:
            validate_storage_path(self._auth_path)
            validate_storage_path(self._owner_token_path)
            state = self._require_state()
            if not self._verify_token_against_state(state, token):
                raise InvalidCredentialsError("Invalid or missing owner access token.")

    async def create_session(
        self,
        token: object,
        ttl_seconds: int | None = None,
    ) -> tuple[str, int]:
        """
        Verify owner token and mint an HMAC-SHA256 signed session cookie value.

        Returns:
            tuple[str, int]: (signed_session_token, ttl_seconds)
        """
        effective_ttl = self._session_ttl_seconds if ttl_seconds is None else ttl_seconds
        if (
            isinstance(effective_ttl, bool)
            or not isinstance(effective_ttl, int)
            or effective_ttl < MIN_SESSION_TTL_SECONDS
            or effective_ttl > MAX_SESSION_TTL_SECONDS
        ):
            raise InvalidCredentialsError("Invalid session lifetime requested.")

        async with self._lock:
            validate_storage_path(self._auth_path)
            validate_storage_path(self._owner_token_path)
            state = self._require_state()
            if not self._verify_token_against_state(state, token):
                raise InvalidCredentialsError("Invalid or missing owner access token.")

            now_sec = int(self._time_fn())
            claims = {
                "ver": SESSION_FORMAT_VERSION,
                "sid": secrets.token_urlsafe(16),
                "iat": now_sec,
                "exp": now_sec + effective_ttl,
                "epoch": state.session_epoch,
            }
            payload_bytes = json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8")
            payload_b64 = _b64url_encode(payload_bytes)
            signing_bytes = bytes.fromhex(state.signing_key)
            sig = hmac.new(signing_bytes, payload_b64.encode("ascii"), hashlib.sha256).digest()
            sig_b64 = _b64url_encode(sig)
            return f"{payload_b64}.{sig_b64}", effective_ttl

    async def verify_session(self, session_token: object) -> SessionClaims:
        """
        Verify an HMAC-SHA256 signed session token against active signing key,
        expiration timestamp, and current revocation epoch.
        """
        if not isinstance(session_token, str) or not session_token or len(session_token) > MAX_SESSION_TOKEN_LENGTH:
            raise InvalidSessionError("Session token is missing or malformed.")
        if session_token != session_token.strip() or not session_token.isascii():
            raise InvalidSessionError("Session token contains invalid characters.")

        parts = session_token.split(".")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise InvalidSessionError("Session token structure is invalid.")
        payload_b64, sig_b64 = parts

        async with self._lock:
            validate_storage_path(self._auth_path)
            validate_storage_path(self._owner_token_path)
            state = self._require_state()
            signing_bytes = bytes.fromhex(state.signing_key)
            expected_sig = hmac.new(signing_bytes, payload_b64.encode("ascii"), hashlib.sha256).digest()
            try:
                provided_sig = _b64url_decode(sig_b64)
            except Exception as exc:
                raise InvalidSessionError("Session signature encoding is invalid.") from exc

            if not hmac.compare_digest(provided_sig, expected_sig):
                raise InvalidSessionError("Session signature verification failed.")

            try:
                payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
            except Exception as exc:
                raise InvalidSessionError("Session payload is malformed.") from exc

            if not isinstance(payload, dict):
                raise InvalidSessionError("Session payload must be an object.")

            ver = payload.get("ver")
            sid = payload.get("sid")
            iat = payload.get("iat")
            exp = payload.get("exp")
            epoch = payload.get("epoch")

            if isinstance(ver, bool) or ver != SESSION_FORMAT_VERSION:
                raise InvalidSessionError("Unsupported session version.")
            if not isinstance(sid, str) or not sid or len(sid) > 128:
                raise InvalidSessionError("Invalid session identifier.")
            for val in (iat, exp, epoch):
                if isinstance(val, bool) or not isinstance(val, int):
                    raise InvalidSessionError("Invalid numeric claim in session token.")

            if epoch != state.session_epoch:
                raise InvalidSessionError("Session has been revoked or superseded.")

            if exp <= iat or (exp - iat) > MAX_SESSION_TTL_SECONDS:
                raise InvalidSessionError("Session lifetime bounds are invalid.")

            now_sec = int(self._time_fn())
            if iat > now_sec + MAX_CLOCK_SKEW_SECONDS:
                raise InvalidSessionError("Session issued-at timestamp is in the future.")
            if now_sec >= exp:
                raise InvalidSessionError("Session has expired.")

            return SessionClaims(
                session_id=sid,
                issued_at=iat,
                expires_at=exp,
                session_epoch=epoch,
                version=ver,
            )

    async def revoke_sessions(self) -> int:
        """
        Globally invalidate all active sessions by incrementing session_epoch atomically.
        """
        async with self._lock:
            validate_storage_path(self._auth_path)
            validate_storage_path(self._owner_token_path)
            state = self._require_state()
            updated = AuthState(
                schema_version=state.schema_version,
                token_salt=state.token_salt,
                token_hash=state.token_hash,
                signing_key=state.signing_key,
                session_epoch=state.session_epoch + 1,
                created_at=state.created_at,
                rotated_at=state.rotated_at,
            )
            _atomic_write_restricted(self._auth_path, json.dumps(updated.to_dict(), indent=2))
            self._state = updated
            return updated.session_epoch

    async def rotate_token(self, current_token: object) -> str:
        """
        Rotate the owner access token after fresh current-token confirmation.
        Rotates verifier salt/hash, signing key, and increments session_epoch so
        all previously minted bearer tokens and session cookies become invalid.
        """
        async with self._lock:
            validate_storage_path(self._auth_path)
            validate_storage_path(self._owner_token_path)
            state = self._require_state()
            if not self._verify_token_against_state(state, current_token):
                raise InvalidCredentialsError("Current owner token confirmation failed.")

            new_token, new_salt, new_hash = self._build_new_token_pair()
            updated = AuthState(
                schema_version=state.schema_version,
                token_salt=new_salt,
                token_hash=new_hash,
                signing_key=secrets.token_hex(32),
                session_epoch=state.session_epoch + 1,
                created_at=state.created_at,
                rotated_at=_utc_now_iso(self._time_fn()),
            )
            old_json = json.dumps(state.to_dict(), indent=2)
            new_json = json.dumps(updated.to_dict(), indent=2)

            _atomic_write_restricted(self._auth_path, new_json)
            try:
                _atomic_write_restricted(self._owner_token_path, f"{new_token}\n")
            except Exception:
                # Attempt to roll back auth.json so auth state and recovery file do not diverge.
                try:
                    _atomic_write_restricted(self._auth_path, old_json)
                except Exception:
                    pass
                raise

            self._state = updated
            return new_token

    async def read_owner_token_for_recovery(self) -> str:
        """Read locally persisted recovery token after enforcing confidentiality checks."""
        async with self._lock:
            validate_storage_path(self._owner_token_path)
            self._require_state()
            _verify_existing_permissions(self._owner_token_path)
            raw = self._owner_token_path.read_text(encoding="utf-8").strip()
            if not _is_valid_token_format(raw):
                raise AuthStateError("Stored owner recovery token is malformed.")
            return raw

    def build_session_cookie_attributes(
        self,
        *,
        is_https: bool = False,
        max_age: int | None = None,
    ) -> dict[str, object]:
        """Build strict host-only cookie attributes ready for HTTP Set-Cookie."""
        return {
            "key": SESSION_COOKIE_NAME,
            "httponly": True,
            "samesite": "strict",
            "secure": bool(is_https),
            "path": SESSION_COOKIE_PATH,
            "max_age": max_age if max_age is not None else self._session_ttl_seconds,
        }

    def build_clear_cookie_attributes(self, *, is_https: bool = False) -> dict[str, object]:
        """Build cookie-clearing attributes matching the session cookie scope."""
        return {
            "key": SESSION_COOKIE_NAME,
            "httponly": True,
            "samesite": "strict",
            "secure": bool(is_https),
            "path": SESSION_COOKIE_PATH,
            "max_age": 0,
        }
