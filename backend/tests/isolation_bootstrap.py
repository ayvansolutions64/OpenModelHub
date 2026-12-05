"""
Pre-import fail-closed test isolation bootstrap for OpenModelHub backend tests.

Must execute before importing backend application or database modules so
OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR and OPENMODELHUB_DATA_DIR are enforced
from process startup. Zero application modules are imported here.
"""

from __future__ import annotations

import atexit
import hashlib
import os
from pathlib import Path
import stat
import sys
import tempfile

BACKEND_DIR = Path(__file__).resolve().parents[1]
PRODUCTION_DATA_DIR = BACKEND_DIR / "data"

_OWNED_TEMP_DIRS: list[tempfile.TemporaryDirectory[str]] = []


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(st.st_mode) or path.is_symlink() or bool(attrs & reparse_flag)


def _norm_path(path: Path) -> Path:
    return Path(os.path.normcase(os.path.abspath(str(path))))


def _real_norm_path(path: Path) -> Path:
    return Path(os.path.normcase(os.path.realpath(str(path))))


def _assert_not_production_dir(candidate: Path) -> None:
    if not str(candidate).strip() or "\x00" in str(candidate):
        raise RuntimeError("Isolated test data directory cannot be empty or invalid.")
    if _is_reparse_or_symlink(candidate):
        raise RuntimeError(f"Refusing symlink/reparse point for isolated data directory: {candidate}")
    for parent in Path(os.path.abspath(str(candidate))).parents:
        if parent == parent.parent:
            break
        if os.name != "nt" and parent in (Path("/var"), Path("/tmp")):
            continue
        if _is_reparse_or_symlink(parent):
            raise RuntimeError(f"Refusing symlink/reparse ancestor '{parent}' for '{candidate}'.")

    prod_abs = _norm_path(PRODUCTION_DATA_DIR)
    prod_real = _real_norm_path(PRODUCTION_DATA_DIR)
    cand_abs = _norm_path(candidate)
    cand_real = _real_norm_path(candidate)
    if (
        cand_abs == prod_abs
        or cand_abs.is_relative_to(prod_abs)
        or cand_real == prod_real
        or cand_real.is_relative_to(prod_real)
    ):
        raise RuntimeError(
            f"Test bootstrap rejected production data path: {candidate}"
        )


def cleanup_owned_temp_dirs() -> None:
    while _OWNED_TEMP_DIRS:
        tmp = _OWNED_TEMP_DIRS.pop()
        try:
            tmp.cleanup()
        except OSError:
            pass


atexit.register(cleanup_owned_temp_dirs)


def bootstrap_isolated_test_env() -> Path:
    """
    Ensure isolated backend test environment variables are validly configured before
    importing OpenModelHub application code. Fails closed on invalid or production paths.
    """
    backend_str = str(BACKEND_DIR)
    if backend_str not in sys.path:
        sys.path.insert(0, backend_str)

    raw_flag = os.environ.get("OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR")
    if raw_flag is not None:
        cleaned_flag = raw_flag.strip().lower()
        if cleaned_flag not in ("1", "true", "yes"):
            raise RuntimeError(
                f"Official tests require OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR='1', got {raw_flag!r}."
            )
    os.environ["OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR"] = "1"

    raw_dir = os.environ.get("OPENMODELHUB_DATA_DIR")
    if raw_dir is not None:
        if not raw_dir.strip():
            raise RuntimeError("OPENMODELHUB_DATA_DIR cannot be blank during tests.")
        candidate = Path(raw_dir.strip())
        _assert_not_production_dir(candidate)
        if candidate.exists() and not candidate.is_dir():
            raise RuntimeError(f"OPENMODELHUB_DATA_DIR must be a directory: {candidate}")
        return _norm_path(candidate)

    temp_dir = tempfile.TemporaryDirectory(prefix="omh_test_data_")
    _OWNED_TEMP_DIRS.append(temp_dir)
    isolated_path = Path(temp_dir.name)
    _assert_not_production_dir(isolated_path)
    os.environ["OPENMODELHUB_DATA_DIR"] = str(isolated_path)
    return _norm_path(isolated_path)


def isolated_subprocess_env(
    base_env: dict[str, str] | None = None,
    *,
    data_dir: Path | str | None = None,
    require_isolated: str = "1",
) -> dict[str, str]:
    """Build subprocess environment inheriting explicit isolation configuration."""
    env = dict(os.environ if base_env is None else base_env)
    effective_dir = str(data_dir) if data_dir is not None else str(bootstrap_isolated_test_env())
    env["OPENMODELHUB_DATA_DIR"] = effective_dir
    env["OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR"] = require_isolated
    existing_pp = env.get("PYTHONPATH", "")
    backend_str = str(BACKEND_DIR)
    if backend_str not in existing_pp.split(os.pathsep):
        env["PYTHONPATH"] = (
            f"{backend_str}{os.pathsep}{existing_pp}" if existing_pp else backend_str
        )
    return env


def capture_production_file_hashes() -> dict[str, tuple[int, str]]:
    """Read raw file sizes and SHA-256 hashes under backend/data without opening SQLite."""
    if not PRODUCTION_DATA_DIR.exists():
        return {}
    snapshot: dict[str, tuple[int, str]] = {}
    for entry in sorted(PRODUCTION_DATA_DIR.iterdir(), key=lambda p: p.name):
        if entry.is_file():
            digest = hashlib.sha256(entry.read_bytes()).hexdigest().upper()
            snapshot[entry.name] = (entry.stat().st_size, digest)
    return snapshot


def verify_production_files_unchanged(before: dict[str, tuple[int, str]]) -> None:
    """Assert production data directory files and SHA-256 digests did not change."""
    after = capture_production_file_hashes()
    if after != before:
        raise AssertionError(
            f"Production data directory changed during test run! Before={before!r}, After={after!r}"
        )
