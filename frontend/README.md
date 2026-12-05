# OpenModelHub Frontend

React + TypeScript + Vite web interface for OpenModelHub.

## Prerequisites

- **Node.js**: `^22.22.2 || ^24.15.0 || >=26.0.0` (required by `eslint` / `jsdom` / `vite` dependencies; verified with Node `v24.16.0` and npm `11.13.0`).
- **Backend API**: OpenModelHub FastAPI server running at `http://127.0.0.1:8000` (see the root [README](../README.md)).

## Setup & Commands

```powershell
cd frontend
npm ci
```

| Command | Purpose |
| :--- | :--- |
| `npm run dev` | Start the Vite dev server on `http://127.0.0.1:5173` (proxies `/api` to `http://127.0.0.1:8000`). |
| `npm test` | Run frontend unit and component tests using Node's test runner + `jsdom`. |
| `npm run lint` | Run ESLint across TypeScript/React source files. |
| `npm run build` | Type-check (`tsc -b`) and produce production assets in `frontend/dist/`. |
| `npm run preview` | Preview the built static assets locally (requires a reverse proxy if routing `/api` requests). |

## Privacy & Styling

External font CDNs have been removed; typography uses local system font stacks (`system-ui`, `-apple-system`, `'Segoe UI'`, `Roboto`, `'Helvetica Neue'`, `Arial`, `sans-serif`). No telemetry or external analytics scripts are loaded.
