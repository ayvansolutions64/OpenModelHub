# Contributing to OpenModelHub

Thank you for contributing to OpenModelHub! Please follow these guidelines to preserve runtime isolation, security boundaries, and clean repository hygiene.

## Development Environment

- **Backend**: Python (`3.14` verified baseline) in a dedicated virtual environment with dependencies installed from `backend/requirements.txt`.
- **Frontend**: Node.js (`^22.22.2 || ^24.15.0 || >=26.0.0` required by tooling; `v24.16.0` verified) with packages installed via `npm ci` inside `frontend/`.

## Mandatory Test & Verification Checks

Run all checks locally before opening a pull request:

### Backend (Isolated Data Directory Enforced)

The official test runners configure `OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR=1` and create isolated temporary directories before importing application modules, verifying that `backend/data` is never touched:

```powershell
# From repository root (PowerShell)
.\backend\.venv\Scripts\python.exe backend\tests\run_tests.py
.\backend\.venv\Scripts\python.exe backend\tests\run_reversed_tests.py
```

```bash
# POSIX (bash/zsh)
./backend/.venv/bin/python backend/tests/run_tests.py
./backend/.venv/bin/python backend/tests/run_reversed_tests.py
```

### Frontend

```powershell
cd frontend
npm test
npm run lint
npm run build
```

## Security & Privacy Rules for Pull Requests

- **Never commit** `.db`, `.db-wal`, `.db-shm`, `auth.json`, `.owner_token`, `.openmodelhub.lock`, `.maintenance_rollback.json`, `config.json`, `.env`, logs, `.venv/`, `node_modules/`, or `dist/`.
- **Never commit** `*.backup` or pre-edit snapshot files.
- **No external CDN fonts, telemetry, or analytics scripts** may be added to the frontend bundle.
- **Do not hardcode** personal filesystem paths (such as user home directories), tokens, or private URLs in source files, tests, or documentation examples.
- **Preserve runtime isolation checks** (`backend/tests/isolation_bootstrap.py` and `backend/config.py`): tests must fail closed if pointed at `backend/data`.

## Licensing and Contributions

OpenModelHub is distributed under the **Apache License, Version 2.0** (see [LICENSE](LICENSE) and [NOTICE](NOTICE)). Copyright attribution is held by the individual author publishing under the **AYVAN SOLUTIONS** brand (see [NOTICE](NOTICE)).

Intentional submissions are accepted under standard **Apache-2.0 Section 5** ("Submission of Contributions") terms — meaning contributions are licensed under Apache-2.0 with no separate Contributor License Agreement (CLA) required.
