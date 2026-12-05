# OpenModelHub

OpenModelHub is a **local-first AI workspace web application** built with a Python **FastAPI** backend, local **SQLite** persistence, and a **React + TypeScript + Vite** frontend. It provides owner-authenticated access to local and network inference runtimes (starting with Ollama and OpenAI-compatible servers), model inventory synchronization, streaming chat, conversation history, and fail-closed SQLite data safety controls.

> **Pre-Publication Status:** OpenModelHub has not yet been publicly published on GitHub. Copyright and Apache-2.0 attribution are finalized in [LICENSE](LICENSE) and [NOTICE](NOTICE); GitHub Private Vulnerability Reporting ([SECURITY.md](SECURITY.md)) awaits activation once the public repository is created.

---

## Current Implemented Features

- **Owner Authentication & Session Security**
  - Automatic first-run generation of a 256-bit owner access token (`secrets.token_urlsafe(32)`) persisted with a salted HMAC-SHA256 verifier in `auth.json` and a restricted `.owner_token` recovery file (`icacls` explicit user-SID DACL on Windows; `0o600` on POSIX).
  - Browser unlock screen using `POST /api/auth/session` to issue host-only, `HttpOnly`, `SameSite=Strict` signed session cookies (`omh_session`, `Path=/api`), plus Bearer token authentication for API clients.
  - Global epoch-based session revocation on logout (`POST /api/auth/logout`) and in-app/API owner token rotation (`POST /api/auth/rotate`).
- **Local-First Request & Endpoint Protections**
  - Loopback-only `Host`, `Origin`, and `Sec-Fetch-Site` CSRF validation middleware (`127.0.0.1`, `localhost`, `::1`).
  - SSRF egress protection (`backend/services/endpoint_security.py`) blocking cloud metadata targets (`169.254.169.254`, `fd00:ec2::254`), unspecified networks (`0.0.0.0/8`, `::`), link-local/multicast/broadcast addresses, embedded URL credentials, and HTTP redirects when configuring runtime endpoints.
  - OS-level single-instance data directory lock (`.openmodelhub.lock`) using Windows byte-range locks (`msvcrt.locking`) or POSIX advisory locks (`fcntl.flock`), plus fail-closed startup checks against incomplete maintenance state (`.maintenance_rollback.json`) and symlinks/NTFS reparse points.
- **Runtime Integration**
  - **Ollama** (`http://127.0.0.1:11434` default): live connection checks, model listing, synchronous and SSE streaming chat, durable model pulls with progress polling/streaming, and model deletion.
  - **OpenAI-compatible** (`http://127.0.0.1:1234` default for servers such as LM Studio, llama.cpp server, vLLM, or LocalAI): connection checks, model listing (`/v1/models`), and synchronous/streaming chat (`/v1/chat/completions`).
  - Live connection testing (`POST /api/settings/runtime/test`) and atomic runtime reconfiguration (`PUT /api/settings/runtime`) without restarting the backend.
- **Persistent Model Registry & Conversations**
  - WAL-mode SQLite databases (`model_registry.db` and `conversations.db`) storing synchronized model metadata, durable pull jobs, multi-turn chat sessions, messages, and generation cancellation state.
- **Local-First Privacy**
  - All external font CDN requests (previously Google Fonts) have been removed in favor of local system UI fonts; no telemetry or analytics scripts are included.

---

## System Requirements

- **Operating System**: Windows 10/11 (primary tested environment) or POSIX (Linux/macOS) on a **local filesystem** (`NTFS`, `ext4`, `xfs`, or `apfs`). Network filesystems (`NFS`, `SMB`) do not guarantee reliable `.openmodelhub.lock` semantics.
- **Python**: **3.14.3** (64-bit verified runtime for the pinned dependency set in `backend/requirements.txt`).
- **Node.js & npm**: Node.js **`^22.22.2 || ^24.15.0 || >=26.0.0`** (verified with **Node v24.16.0** and **npm 11.13.0**).
- **Inference Runtime**: [Ollama](https://ollama.com/) running locally (default `http://127.0.0.1:11434`) or an OpenAI-compatible local/LAN inference server.

---

## Installation

### 1. Windows Setup (PowerShell)

#### Backend (Python)

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

#### Frontend (Node.js)

```powershell
cd frontend
npm ci
```

### 2. Linux / macOS Setup (POSIX)

```bash
# Backend
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

# Frontend
cd ../frontend
npm ci
```

> **POSIX Permission Note:** OpenModelHub sets `0o600` on `auth.json` and `.owner_token` and rejects group/world permissions. When configuring a custom `OPENMODELHUB_DATA_DIR` on shared POSIX systems, restrict the directory itself with `chmod 700 /path/to/data-dir`.

---

## Configuration

OpenModelHub stores active runtime settings inside `<OPENMODELHUB_DATA_DIR>/config.json` (default: `backend/data/config.json`) when saved via **Settings → Runtime**.

- See [`config.example.json`](config.example.json) for the JSON schema (`schema_version`, `runtime_type`, `base_url`, `connect_timeout_seconds`, `request_timeout_seconds`).
- See [`.env.example`](.env.example) for supported environment variables (OpenModelHub reads these directly from your shell/process environment and does not auto-load `.env` files; export them in your shell or pass `--env-file` to Uvicorn):
  - `OPENMODELHUB_DATA_DIR`: Override the runtime storage directory (default `backend/data`). Must be a regular, non-symlink local directory.
  - `OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR`: Set to `1` to fail closed if storage resolves inside `backend/data` (automatically enforced by official backend test runners).
  - `OLLAMA_BASE_URL`: Initial base URL used when no `config.json` file exists yet (default `http://127.0.0.1:11434`).
  - `OPENMODELHUB_ENABLE_DOCS`: Set to `1` (`true`/`yes`) to enable FastAPI `/docs`, `/redoc`, and `/openapi.json` endpoints during local debugging (disabled by default).

---

## Ollama & OpenAI-Compatible Runtimes

### Ollama Integration

By default, OpenModelHub connects to `http://127.0.0.1:11434`. Ensure Ollama is running (`ollama serve`) or configure another host/port in **Settings → Runtime**. Supported operations include model discovery, pull jobs, model deletion, synchronous chat, and streaming chat.

### OpenAI-Compatible Runtime Support & Limitations

Select **`openai_compatible`** in **Settings → Runtime** (default `http://127.0.0.1:1234`) to connect to servers exposing `/v1/models` and `/v1/chat/completions`. Current adapter limitations:

- **No model pull or deletion**: `can_pull_models`, `can_delete_models`, and `has_byte_progress` are `False`; manage model downloads directly inside your OpenAI-compatible runtime.
- **No managed outbound API keys**: `RuntimeConfig` stores `base_url` without provider Bearer credentials, and `normalize_runtime_url()` explicitly rejects embedded user/password credentials in URLs.

---

## Startup, First-Run Authentication, and Shutdown

OpenModelHub runs as **two separate local processes** (the FastAPI backend does not serve static `frontend/dist` files; Vite proxies `/api` requests from `127.0.0.1:5173` to `127.0.0.1:8000`).

### 1. Start the Backend (Single-Worker Only)

```powershell
# Windows (PowerShell)
cd backend
.\.venv\Scripts\uvicorn.exe main:app --host 127.0.0.1 --port 8000
```

```bash
# POSIX (Linux / macOS)
cd backend
./.venv/bin/uvicorn main:app --host 127.0.0.1 --port 8000
```

> Do **not** pass `--workers > 1`. OpenModelHub enforces single-process execution because in-memory pull/generation state and `.openmodelhub.lock` are process-scoped.

### 2. Start the Frontend

In a second terminal:

```powershell
cd frontend
npm run dev
```

Open `http://127.0.0.1:5173` in your browser.

### 3. First-Run Owner Authentication & Safe Credential Handling

1. On first backend startup, OpenModelHub initializes `<OPENMODELHUB_DATA_DIR>\auth.json` and `<OPENMODELHUB_DATA_DIR>\.owner_token` with restrictive owner-only ACLs.
2. In a local terminal running as the **same OS user**, read the initial owner token:
   - PowerShell: `Get-Content backend\data\.owner_token`
   - POSIX: `cat backend/data/.owner_token`
3. Paste the token into the **Unlock OpenModelHub** screen (`POST /api/auth/session`). Never store the token in browser local storage, URLs, or Git.
4. Rotate the token anytime via **Settings → Backend Access**, and click **Log out** to invalidate active sessions (`session_epoch` increment).

### 4. Graceful Shutdown

Press **`Ctrl+C`** in the frontend Vite terminal first, then press **`Ctrl+C`** in the backend Uvicorn terminal. Stopping both processes cleanly allows FastAPI's lifespan shutdown to close active runtime clients, checkpoint/close SQLite connections, and release `.openmodelhub.lock`. Avoid force-killing Uvicorn while writes or pulls are active.

---

## Running Tests Safely

Backend tests enforce `OPENMODELHUB_REQUIRE_ISOLATED_DATA_DIR=1` and run against disposable temporary directories so `backend/data` is never accessed:

```powershell
.\backend\.venv\Scripts\python.exe backend\tests\run_tests.py
.\backend\.venv\Scripts\python.exe backend\tests\run_reversed_tests.py
```

```powershell
cd frontend
npm test
npm run lint
npm run build
```

---

## Troubleshooting

- **Backend refuses to start (`InstanceLockError` / lock conflict)**: Another OpenModelHub backend instance already holds `.openmodelhub.lock` in the target data directory, or the path is on a non-local share/symlink. Stop the other instance cleanly before retrying.
- **Backend refuses to start (`MaintenanceIncompleteError`)**: An interrupted maintenance workflow left `.maintenance_rollback.json` in the data directory. Follow audited recovery procedures rather than manually deleting SQLite WAL/SHM files.
- **Chat or model operations return HTTP `502`**: The configured Ollama or OpenAI-compatible runtime server is offline or unreachable at the configured `base_url`. Verify the runtime process is running and test connectivity under **Settings → Runtime**.
- **Blocked destination error on custom runtime URL**: Endpoint security rejects `0.0.0.0/8`, link-local/IMDS (`169.254.169.254`, `fd00:ec2::254`), multicast/broadcast IPs, embedded URL userinfo, or HTTP redirects.
- **Invalid host / origin `403` error**: Access the UI through loopback (`http://127.0.0.1:5173` or `http://localhost:5173`), matching the backend allowlist.

---

## Known Limitations

- **Workspaces view is a placeholder preview**: `Workspaces` currently displays only `"Personal workspace"`; project-scoped settings and per-workspace conversation separation are not implemented (`conversations.db` is global).
- **Dashboard AI sessions counter is static**: The Dashboard `"AI sessions"` card currently displays `"00"` and is not wired to live `conversations.db` counts.
- **Separate frontend and backend servers**: `backend/main.py` does not mount built `frontend/dist` static files; use Vite (`npm run dev`) or place an external reverse proxy in front of static assets and `/api`.
- **Loopback desktop scope**: Default `Host`/`Origin` enforcement permits loopback authorities (`127.0.0.1`, `localhost`, `::1` on ports `5173`, `5174`, `8000`) and assumes single-owner local workstation usage.
- **Operator recovery script**: `backend/scripts/registry_recovery.py` is an internal offline SQLite recovery utility requiring exact archive manifest/hash inputs and explicit maintenance opt-in flags.

---

## Security & Contributing

- See [SECURITY.md](SECURITY.md) for trust boundaries and vulnerability reporting instructions.
- See [CONTRIBUTING.md](CONTRIBUTING.md) for isolated test execution and pull request requirements.

## License

Licensed under the **Apache License, Version 2.0** (see [LICENSE](LICENSE) and [NOTICE](NOTICE)).

Copyright 2026 — Individual author publishing under the **AYVAN SOLUTIONS** brand.
