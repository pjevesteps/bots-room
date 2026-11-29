# Bots Room — Design & Build Manager

An interactive isometric pixel-art control room and hierarchical multi-agent orchestrator for architectural, structural engineering (NSCP 2015 / ACI 318-19), and quantity surveying (BOQ / PNS 49 BOM) workflows.

## Architecture

- **`server.py`** — FastAPI orchestrator (default port **`8010`**) serving the dashboard, REST endpoints (`/api/state`, `/api/run`, `/api/approve`, `/api/upload`, `/api/reset`, `/api/deliverables/{project_id}`, `/api/files/{zone}/{filename}`), and live WebSocket state broadcasts (`/ws`).
- **`workers/structural_bridge.py`** — Async `httpx` bridge connecting to the `structural_ai_office_starter` FastAPI backend (`STRUCTURAL_BACKEND_URL`, default `http://127.0.0.1:8000`) for Modules 02, 06, 07, and 08, with automatic deterministic offline fallback when the structural backend is unreachable.
- **`index.html`** — Zero-dependency HTML5 Canvas (`480x330` logical pixel buffer) isometric pixel-art dashboard with live WebSocket sync, `#bridge-status` badge (`BRIDGE: LIVE` / `BRIDGE: FALLBACK`), drag-and-drop plan upload, clickable room props, and an **Executive Package Review Modal** (`#review-modal`) with BOM summary, QA badge, artifact downloads, and one-click approval.
- **`state.json`** — Reference default JSON state bus schema.
- **`tests/test_e2e.py`** — End-to-end API, filesystem, WebSocket, live structural bridge mock, and headless Chromium Playwright test suite.

### Workspace Folders

- `00_inbox/` — Incoming architectural floor plans (PDF/DXF/PNG).
- `01_design_studio/` — Generated `{project_id}_grids_and_openings.json`, `{project_id}_structural_schedule.json`, and (in bridge mode) `{project_id}_ProjectState.json` + `{project_id}_AnalysisDesignState.json`.
- `02_build_line/` — Generated `{project_id}_BOQ_Audit.csv` (fallback) or `{project_id}_PNS49_BOM.csv` plus CAD `.dxf`/`.pdf` and NBCP `.pdf`/`.docx` deliverables (bridge mode).
- `03_ready_to_ship/` — Approved deliverables promoted after human sign-off.

## Setup & Local Run

### One-Click Studio Launcher (Windows)

Double-click **`start_studio.bat`** (or run `.\start_studio.ps1` in PowerShell) to launch both `structural_ai_office_starter` (`:8000`) and `my-bots-room` (`:8010`), wait for both health checks, and open `http://127.0.0.1:8010` automatically. Press `Ctrl+C` or close the launcher window to stop both servers cleanly.

### Manual Run

1. Install Python dependencies and Playwright Chromium:

```bash
pip install -r requirements.txt
python -m playwright install chromium
```

2. Start `my-bots-room` on port **`8010`** (avoiding port `8000` used by `structural_ai_office_starter`):

```bash
python server.py
# or:
python -m uvicorn server:app --host 127.0.0.1 --port 8010 --reload
```

3. Open [http://127.0.0.1:8010](http://127.0.0.1:8010) in your browser.

### Optional Environment Variables

- `STRUCTURAL_BACKEND_URL` — URL of the `structural_ai_office_starter` FastAPI backend (default: `http://127.0.0.1:8000`). If unreachable, Bots Room automatically falls back to standalone mode (`BRIDGE: FALLBACK`).
- `BOTS_ROOM_DATA_DIR` — Overrides the directory where `00_inbox/`, `01_design_studio/`, `02_build_line/`, `03_ready_to_ship/`, and runtime `state.json` are stored (defaults to the directory containing `server.py`).
- `PIPELINE_STEP_DELAY` — Delay in seconds between agent handoff steps (default: `1.2`; set to `0.05` during automated tests).

## Running E2E Tests

```bash
python -m pytest -v
```
