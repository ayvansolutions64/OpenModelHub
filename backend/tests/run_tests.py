"""
Official isolated forward-order backend test runner for OpenModelHub.

Establishes OPENMODELHUB_DATA_DIR and OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR before
discovering or importing any application or test modules, verifies production
backend/data hashes remain unchanged, and cleans up temporary test storage.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import unittest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from isolation_bootstrap import (  # noqa: E402
    bootstrap_isolated_test_env,
    capture_production_file_hashes,
    cleanup_owned_temp_dirs,
    verify_production_files_unchanged,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run OpenModelHub backend tests in isolated storage.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose test output.")
    parser.add_argument("-p", "--pattern", default="test*.py", help="Test filename pattern.")
    parser.add_argument("targets", nargs="*", help="Optional test file names or dotted module specs.")
    args = parser.parse_args(argv)

    prod_before = capture_production_file_hashes()
    bootstrap_isolated_test_env()

    try:
        loader = unittest.TestLoader()
        if args.targets:
            suite = unittest.TestSuite()
            for target in args.targets:
                name = target
                if name.endswith(".py"):
                    name = Path(name).stem
                suite.addTests(loader.loadTestsFromName(name))
        else:
            suite = loader.discover(str(TESTS_DIR), pattern=args.pattern, top_level_dir=str(TESTS_DIR))

        verbosity = 2 if args.verbose else 1
        runner = unittest.TextTestRunner(verbosity=verbosity)
        result = runner.run(suite)
        verify_production_files_unchanged(prod_before)
        return 0 if result.wasSuccessful() else 1
    finally:
        cleanup_owned_temp_dirs()


if __name__ == "__main__":
    raise SystemExit(main())
