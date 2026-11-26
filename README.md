# Bots Room — Design & Build Manager

An interactive isometric pixel-art control room and hierarchical multi-agent orchestrator for architectural, structural engineering (NSCP 2015 / ACI 318-19), and quantity surveying (BOQ) workflows.

## Architecture

- **`server.py`** — FastAPI backend serving the dashboard, REST endpoints (`/api/state`, `/api/run`, `/api/approve`, `/api/upload`, `/api/reset`), live WebSocket state broadcasts (`/ws`), and deterministic engineering/BOQ worker routines.
- **`index.html`** — Zero-dependency HTML5 Canvas (`480x330` logical pixel buffer) isometric pixel-art dashboard with live WebSocket sync, offline simulation fallback, drag-and-drop plan upload, clickable room prop drawers (Bookshelf, Arcade, Vending Machine), and Web Audio chiptune effects.
- **`state.json`** — Reference default JSON state bus schema.
- **`tests/test_e2e.py`** — End-to-end API, filesystem, WebSocket, and headless Chromium Playwright test suite.

### Workspace Folders

- `00_inbox/` — Incoming architectural floor plans (PDF/DXF/PNG).
- `01_design_studio/` — Generated `{project_id}_grids_and_openings.json` and `{project_id}_structural_schedule.json`.
- `02_build_line/` — Generated `{project_id}_BOQ_Audit.csv` audited by the QA Inspector.
- `03_ready_to_ship/` — Approved deliverables promoted after human sign-off.

## Setup & Local Run

1. Install Python dependencies and Playwright Chromium:

```bash
pip install -r requirements.txt
python -m playwright install chromium
```

2. Start the FastAPI server:

```bash
uvicorn server:app --host 127.0.0.1 --port 8000 --reload
```

3. Open [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser.

### Optional Environment Variables

- `BOTS_ROOM_DATA_DIR` — Overrides the directory where `00_inbox/`, `01_design_studio/`, `02_build_line/`, `03_ready_to_ship/`, and runtime `state.json` are stored (defaults to the directory containing `server.py`).
- `PIPELINE_STEP_DELAY` — Delay in seconds between agent handoff steps (default: `1.2`; set to `0.05` during automated tests).

## Running E2E Tests

```bash
pytest -v
```

## GitHub Deployment

```bash
git init
git add .
git commit -m "feat: complete Design & Build Manager dashboard, FastAPI orchestrator, and E2E tests"
git branch -M main
git remote add origin https://github.com/pjevesteps/bots-room.git
git push -u origin main
```
