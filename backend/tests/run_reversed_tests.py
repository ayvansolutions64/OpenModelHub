"""
Official isolated reverse-order backend test runner for OpenModelHub.

Establishes OPENMODELHUB_DATA_DIR and OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR before
discovering or importing any application modules, executes discovered test cases in
reverse order, verifies production file hashes remain untouched, and cleans up.
"""

from __future__ import annotations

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


def collect_tests(suite: unittest.TestSuite) -> list[unittest.TestCase]:
    tests: list[unittest.TestCase] = []
    for item in suite:
        if isinstance(item, unittest.TestCase):
            tests.append(item)
        else:
            tests.extend(collect_tests(item))
    return tests


def main() -> int:
    prod_before = capture_production_file_hashes()
    bootstrap_isolated_test_env()

    try:
        loader = unittest.TestLoader()
        suite = loader.discover(str(TESTS_DIR), top_level_dir=str(TESTS_DIR))
        all_tests = collect_tests(suite)
        reversed_suite = unittest.TestSuite(reversed(all_tests))
        runner = unittest.TextTestRunner(verbosity=2)
        result = runner.run(reversed_suite)
        verify_production_files_unchanged(prod_before)
        return 0 if result.wasSuccessful() else 1
    finally:
        cleanup_owned_temp_dirs()


if __name__ == "__main__":
    raise SystemExit(main())
