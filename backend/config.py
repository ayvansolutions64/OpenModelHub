"""
OpenModelHub - Runtime Configuration Management (Milestone 107 Phase 107A)

Provides persistent, validated runtime configuration storage for local and remote
AI runtime providers with atomic writes, schema versioning, and degraded error recovery.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
from typing import Any
import urllib.parse
import uuid

from runtimes.registry import (
    get_supported_runtime_types,
    is_supported_runtime,
)


SCHEMA_VERSION = 1
DEFAULT_RUNTIME_TYPE = "ollama"
DEFAULT_BASE_URL = "http://127.0.0.1:11434"
DEFAULT_CONNECT_TIMEOUT = 5.0
DEFAULT_REQUEST_TIMEOUT = 180.0

ENV_DATA_DIR = "OPENMODELHUB_DATA_DIR"
ENV_REQUIRE_ISOLATED_DATA_DIR = "OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR"
MAINTENANCE_MARKER_FILENAME = ".maintenance_rollback.json"

BACKEND_DIR = Path(__file__).resolve().parent
PRODUCTION_DATA_DIR = BACKEND_DIR / "data"


class ConfigValidationError(ValueError):
    """Raised when runtime configuration fails syntax, schema, or value validation."""


class DataDirConfigError(ValueError):
    """Raised when OPENMODELHUB_DATA_DIR is malformed, unsafe, or invalid."""


class IsolationViolationError(RuntimeError):
    """Raised when storage configuration or access violates isolated test policy."""


@dataclass(frozen=True)
class StoragePaths:
    """Resolved, validated filesystem paths for one OpenModelHub application instance."""

    data_dir: Path
    config_path: Path
    conversations_db_path: Path
    model_registry_db_path: Path
    auth_path: Path
    owner_token_path: Path
    instance_lock_path: Path
    maintenance_marker_path: Path


_active_storage_paths: StoragePaths | None = None


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise DataDirConfigError(f"Unable to inspect path '{path}': {exc}") from exc

    attrs = getattr(st, "st_file_attributes", 0) or 0
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(st.st_mode) or path.is_symlink() or bool(attrs & reparse_flag)


def _norm_path(path: Path) -> Path:
    return Path(os.path.normcase(os.path.abspath(str(path))))


def _real_norm_path(path: Path) -> Path:
    return Path(os.path.normcase(os.path.realpath(str(path))))


def is_path_in_production_data(path: Path | str) -> bool:
    """Return True if path (or its canonical real target) equals or resides inside backend/data."""
    raw = str(path)
    if raw.strip() == ":memory:":
        return False
    prod_abs = _norm_path(PRODUCTION_DATA_DIR)
    prod_real = _real_norm_path(PRODUCTION_DATA_DIR)
    cand_abs = _norm_path(Path(raw))
    cand_real = _real_norm_path(Path(raw))
    return (
        cand_abs == prod_abs
        or cand_abs.is_relative_to(prod_abs)
        or cand_real == prod_real
        or cand_real.is_relative_to(prod_real)
    )


def _assert_safe_link_chain(path: Path, *, check_all_ancestors: bool = True) -> None:
    """
    Reject symlinks and NTFS reparse points at the path and its existing ancestors.

    Note: pre-open filesystem link checks mitigate accidental/misconfigured redirections
    but cannot eliminate kernel TOCTOU races if an untrusted process with write access
    modifies paths between validation and open().
    """
    abs_path = Path(os.path.abspath(str(path)))
    if _is_reparse_or_symlink(abs_path):
        raise DataDirConfigError(f"Refusing symlink or reparse point at '{abs_path}'.")

    if check_all_ancestors:
        for parent in abs_path.parents:
            # Stop at drive/filesystem root
            if parent == parent.parent:
                break
            if os.name != "nt" and parent in (Path("/var"), Path("/tmp")):
                continue
            if _is_reparse_or_symlink(parent):
                raise DataDirConfigError(
                    f"Refusing symlink or reparse point ancestor '{parent}' for '{abs_path}'."
                )


def is_isolation_required() -> bool:
    """Parse OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR strictly (fail-closed on invalid values)."""
    raw = os.environ.get(ENV_REQUIRE_ISOLATED_DATA_DIR)
    if raw is None:
        return False
    cleaned = raw.strip().lower()
    if cleaned in ("1", "true", "yes"):
        return True
    if cleaned in ("0", "false", "no"):
        return False
    raise IsolationViolationError(
        f"Invalid {ENV_REQUIRE_ISOLATED_DATA_DIR} value {raw!r}. Expected '1'/'true'/'yes' or '0'/'false'/'no'."
    )


def validate_storage_path(
    raw_path: Path | str,
    *,
    allow_memory: bool = False,
    expect_dir: bool = False,
) -> Path:
    """
    Canonicalize and validate a storage file or directory path, enforcing symlink safety
    and production-data isolation when OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR is enabled.
    """
    if isinstance(raw_path, Path):
        text = str(raw_path)
    elif isinstance(raw_path, str):
        text = raw_path
    else:
        raise DataDirConfigError(f"Invalid storage path type: {type(raw_path).__name__}.")

    if not text.strip() or "\x00" in text:
        raise DataDirConfigError("Storage path cannot be empty or contain null bytes.")

    stripped = text.strip()
    if allow_memory and stripped == ":memory:":
        return Path(":memory:")

    isolation_required = is_isolation_required()
    candidate = Path(os.path.abspath(stripped))

    try:
        _assert_safe_link_chain(candidate)
    except DataDirConfigError as exc:
        if isolation_required and is_path_in_production_data(candidate):
            raise IsolationViolationError(str(exc)) from exc
        raise

    if expect_dir and candidate.exists() and not candidate.is_dir():
        raise DataDirConfigError(f"Configured data directory '{candidate}' is not a directory.")

    if not expect_dir and candidate.exists() and candidate.is_dir():
        raise DataDirConfigError(f"Expected file path, found directory at '{candidate}'.")

    if isolation_required and is_path_in_production_data(candidate):
        raise IsolationViolationError(
            f"Access to production data path '{candidate}' is forbidden while "
            f"{ENV_REQUIRE_ISOLATED_DATA_DIR} is enabled."
        )

    return candidate


def resolve_data_dir() -> Path:
    """
    Resolve and validate the effective OpenModelHub data directory from OPENMODELHUB_DATA_DIR
    or default production location (forbidden when isolation mode is enabled).
    """
    isolation_required = is_isolation_required()
    raw_override = os.environ.get(ENV_DATA_DIR)

    if raw_override is not None:
        if not raw_override.strip() or "\x00" in raw_override:
            raise DataDirConfigError(
                f"{ENV_DATA_DIR} is set but empty or contains invalid characters."
            )
        return validate_storage_path(raw_override.strip(), expect_dir=True)

    if isolation_required:
        raise IsolationViolationError(
            f"{ENV_REQUIRE_ISOLATED_DATA_DIR} is enabled, so {ENV_DATA_DIR} must be set to an isolated temporary directory."
        )

    return validate_storage_path(PRODUCTION_DATA_DIR, expect_dir=True)


def build_storage_paths(data_dir: Path | str) -> StoragePaths:
    """Construct validated StoragePaths anchored inside a validated data directory."""
    clean_dir = validate_storage_path(data_dir, expect_dir=True)
    return StoragePaths(
        data_dir=clean_dir,
        config_path=validate_storage_path(clean_dir / "config.json"),
        conversations_db_path=validate_storage_path(clean_dir / "conversations.db"),
        model_registry_db_path=validate_storage_path(clean_dir / "model_registry.db"),
        auth_path=validate_storage_path(clean_dir / "auth.json"),
        owner_token_path=validate_storage_path(clean_dir / ".owner_token"),
        instance_lock_path=validate_storage_path(clean_dir / ".openmodelhub.lock"),
        maintenance_marker_path=validate_storage_path(clean_dir / MAINTENANCE_MARKER_FILENAME),
    )


def resolve_storage_paths() -> StoragePaths:
    """Resolve and validate the full set of OpenModelHub storage paths."""
    return build_storage_paths(resolve_data_dir())


def activate_storage_paths(paths: StoragePaths) -> StoragePaths | None:
    """Bind a validated StoragePaths snapshot for the active application lifecycle."""
    global _active_storage_paths
    previous = _active_storage_paths
    _active_storage_paths = paths
    return previous


def deactivate_storage_paths(previous: StoragePaths | None = None) -> None:
    """Restore prior active StoragePaths snapshot upon application lifecycle shutdown."""
    global _active_storage_paths
    _active_storage_paths = previous


def get_active_storage_paths() -> StoragePaths | None:
    """Return the StoragePaths bound to the current running lifecycle, if any."""
    return _active_storage_paths


def _effective_storage_paths() -> StoragePaths:
    if _active_storage_paths is not None:
        return _active_storage_paths
    return resolve_storage_paths()


def get_data_dir() -> Path:
    return _effective_storage_paths().data_dir


def get_config_path() -> Path:
    return _effective_storage_paths().config_path


def get_conversations_db_path() -> Path:
    return _effective_storage_paths().conversations_db_path


def get_model_registry_db_path() -> Path:
    return _effective_storage_paths().model_registry_db_path


def get_auth_path() -> Path:
    return _effective_storage_paths().auth_path


def get_owner_token_path() -> Path:
    return _effective_storage_paths().owner_token_path


def get_instance_lock_path() -> Path:
    return _effective_storage_paths().instance_lock_path


def get_maintenance_marker_path() -> Path:
    return _effective_storage_paths().maintenance_marker_path


@dataclass(frozen=True)
class RuntimeConfig:
    runtime_type: str = DEFAULT_RUNTIME_TYPE
    base_url: str = DEFAULT_BASE_URL
    connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT
    request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "runtime_type": self.runtime_type,
            "base_url": self.base_url,
            "connect_timeout_seconds": self.connect_timeout_seconds,
            "request_timeout_seconds": self.request_timeout_seconds,
            "schema_version": self.schema_version,
        }


def get_default_config() -> RuntimeConfig:
    """Return default configuration, respecting OLLAMA_BASE_URL environment variable if set."""
    env_base = os.environ.get("OLLAMA_BASE_URL")
    base_url = normalize_runtime_url(env_base) if env_base else DEFAULT_BASE_URL
    return RuntimeConfig(
        runtime_type=DEFAULT_RUNTIME_TYPE,
        base_url=base_url,
        connect_timeout_seconds=DEFAULT_CONNECT_TIMEOUT,
        request_timeout_seconds=DEFAULT_REQUEST_TIMEOUT,
        schema_version=SCHEMA_VERSION,
    )


def normalize_runtime_url(url: str) -> str:
    """
    Validate and normalize a runtime base URL.

    - Requires http or https scheme.
    - Requires non-empty host/netloc.
    - Rejects whitespace in host.
    - Rejects out-of-range or malformed ports (valid: 1-65535).
    - Rejects embedded userinfo/credentials.
    - Removes trailing slashes.
    """
    if not isinstance(url, str) or not url.strip():
        raise ConfigValidationError("Runtime base URL cannot be blank.")

    cleaned = url.strip()
    try:
        parsed = urllib.parse.urlparse(cleaned)
    except ValueError as exc:
        raise ConfigValidationError(f"Invalid runtime base URL: {exc}") from exc

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ConfigValidationError(
            f"Invalid URL scheme '{parsed.scheme}'. Only 'http' and 'https' are allowed for local/network runtimes."
        )

    if not parsed.netloc:
        raise ConfigValidationError("Runtime base URL must include a valid host or IP address.")

    if parsed.username or parsed.password:
        raise ConfigValidationError("Credentials are not permitted in runtime base URLs.")

    try:
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ConfigValidationError(f"Invalid authority in runtime base URL: {exc}") from exc

    if not hostname or not hostname.strip():
        raise ConfigValidationError("Runtime base URL must include a valid host or IP address.")

    if any(c.isspace() for c in hostname):
        raise ConfigValidationError("Hostname cannot contain whitespace.")

    if port is not None and (port < 1 or port > 65535):
        raise ConfigValidationError(f"Port {port} is out of valid range (1-65535).")

    # Strip trailing slash from path
    path = parsed.path.rstrip("/")
    normalized = f"{scheme}://{parsed.netloc}{path}"
    return normalized


def validate_runtime_config(data: dict[str, Any]) -> RuntimeConfig:
    """
    Validate a raw dictionary against the RuntimeConfig schema.
    """
    if not isinstance(data, dict):
        raise ConfigValidationError("Configuration entity must be a JSON object.")

    version = data.get("schema_version", SCHEMA_VERSION)
    if not isinstance(version, int) or version > SCHEMA_VERSION:
        raise ConfigValidationError(
            f"Unsupported configuration schema version {version}. Highest supported is {SCHEMA_VERSION}."
        )

    runtime_type = data.get("runtime_type", DEFAULT_RUNTIME_TYPE)
    if not isinstance(runtime_type, str) or not is_supported_runtime(runtime_type):
        supported = ", ".join(sorted(f"'{r}'" for r in get_supported_runtime_types()))
        raise ConfigValidationError(
            f"Unsupported runtime type '{runtime_type}'. Supported runtime types are: {supported}."
        )
    runtime_type = runtime_type.strip().lower()

    raw_base_url = data.get("base_url")
    if raw_base_url is None:
        raise ConfigValidationError("Missing required configuration field 'base_url'.")
    base_url = normalize_runtime_url(str(raw_base_url))

    connect_timeout = data.get("connect_timeout_seconds", DEFAULT_CONNECT_TIMEOUT)
    try:
        connect_timeout = float(connect_timeout)
    except (ValueError, TypeError):
        raise ConfigValidationError("Field 'connect_timeout_seconds' must be a numeric value.")
    if connect_timeout < 0.1 or connect_timeout > 60.0:
        raise ConfigValidationError(
            f"Connect timeout ({connect_timeout}s) must be between 0.1 and 60.0 seconds."
        )

    request_timeout = data.get("request_timeout_seconds", DEFAULT_REQUEST_TIMEOUT)
    try:
        request_timeout = float(request_timeout)
    except (ValueError, TypeError):
        raise ConfigValidationError("Field 'request_timeout_seconds' must be a numeric value.")
    if request_timeout < 1.0 or request_timeout > 600.0:
        raise ConfigValidationError(
            f"Request timeout ({request_timeout}s) must be between 1.0 and 600.0 seconds."
        )

    return RuntimeConfig(
        runtime_type=runtime_type,
        base_url=base_url,
        connect_timeout_seconds=connect_timeout,
        request_timeout_seconds=request_timeout,
        schema_version=version,
    )


def load_runtime_config(
    config_path: Path | None = None,
) -> tuple[RuntimeConfig, str, str | None]:
    """
    Load configuration from disk.

    Returns:
        tuple[RuntimeConfig, str, str | None]:
            - config: Active RuntimeConfig (defaults if file missing or errored).
            - source: One of 'default', 'saved', or 'error'.
            - error_message: Descriptive diagnostic error if source == 'error', else None.
    """
    path = validate_storage_path(config_path) if config_path is not None else get_config_path()
    default_config = get_default_config()

    if not path.exists():
        return default_config, "default", None

    try:
        with open(path, "r", encoding="utf-8") as f:
            raw_text = f.read()

        data = json.loads(raw_text)
        config = validate_runtime_config(data)
        return config, "saved", None
    except Exception as exc:
        # Invalid JSON or schema mismatch: do not crash, do not overwrite file.
        # Report error state so user is informed in degraded mode.
        return default_config, "error", f"Malformed configuration file: {exc}"


def save_runtime_config(
    config: RuntimeConfig,
    config_path: Path | None = None,
) -> None:
    """
    Atomically persist RuntimeConfig to disk using write-to-temp + replace.
    """
    path = validate_storage_path(config_path) if config_path is not None else get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    # Validate before persisting
    validated = validate_runtime_config(config.to_dict())
    payload = validated.to_dict()

    temp_path = path.parent / f"{path.name}.tmp.{uuid.uuid4().hex}"
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
    except Exception:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass
        raise
