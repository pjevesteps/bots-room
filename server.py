from __future__ import annotations

import asyncio
import csv
import json
import os
import re
import shutil
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, File, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("BOTS_ROOM_DATA_DIR", str(BASE_DIR))).resolve()
PIPELINE_STEP_DELAY = float(os.environ.get("PIPELINE_STEP_DELAY", "1.2"))

INBOX_DIR = DATA_DIR / "00_inbox"
DESIGN_DIR = DATA_DIR / "01_design_studio"
BUILD_DIR = DATA_DIR / "02_build_line"
SHIP_DIR = DATA_DIR / "03_ready_to_ship"
STATE_FILE = DATA_DIR / "state.json"

WORKSPACE_DIRS = (INBOX_DIR, DESIGN_DIR, BUILD_DIR, SHIP_DIR)

pipeline_lock = asyncio.Lock()
active_task: Optional[asyncio.Task[Any]] = None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_default_state() -> dict[str, Any]:
    return {
        "project_id": None,
        "stage": "idle",
        "manager_location": "lounge",
        "requires_human_approval": False,
        "active_deliverable": "None",
        "quota": {
            "model": "gemini-2.5-pro",
            "tokens_used": 0,
            "tokens_limit": 250000,
            "requests_used": 0,
            "requests_limit": 500,
        },
        "agents": {
            "plan_scanner": {
                "name": "Plan Scanner",
                "zone": "design_studio",
                "role": "Architectural CAD & Openings Extractor",
                "status": "idle",
                "task": "Standby for floor plans",
            },
            "structural_designer": {
                "name": "Structural Designer",
                "zone": "design_studio",
                "role": "NSCP 2015 / ACI 318-19 RC Engineer",
                "status": "idle",
                "task": "Standby for grid specifications",
            },
            "boq_estimator": {
                "name": "BOQ Estimator",
                "zone": "build_line",
                "role": "Quantity Surveyor & Cost Takeoff",
                "status": "idle",
                "task": "Standby for quantity takeoff",
            },
            "qa_inspector": {
                "name": "QA Inspector",
                "zone": "build_line",
                "role": "Automated BOQ & Deduction Auditor",
                "status": "idle",
                "task": "Standby for BOQ audit",
            },
            "manager": {
                "name": "Studio Manager",
                "zone": "lounge",
                "role": "Hierarchical Pipeline Supervisor",
                "status": "idle",
                "task": "Ready in lounge for next project",
            },
        },
        "logs": [],
        "updated_at": utc_now_iso(),
    }


def ensure_workspace() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for folder in WORKSPACE_DIRS:
        folder.mkdir(parents=True, exist_ok=True)
    if not STATE_FILE.exists():
        save_state_to_disk(build_default_state())


def load_state_from_disk() -> dict[str, Any]:
    ensure_workspace()
    try:
        with STATE_FILE.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        default_state = build_default_state()
        save_state_to_disk(default_state)
        return default_state


def save_state_to_disk(state: dict[str, Any]) -> None:
    state["updated_at"] = utc_now_iso()
    tmp_path = STATE_FILE.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    tmp_path.replace(STATE_FILE)


class ConnectionManager:
    def __init__(self) -> None:
        self.active_connections: set[WebSocket] = set()

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        self.active_connections.add(websocket)

    def disconnect(self, websocket: WebSocket) -> None:
        self.active_connections.discard(websocket)

    async def broadcast_state(self, state: dict[str, Any]) -> None:
        payload = {"type": "state_update", "state": state}
        stale: list[WebSocket] = []
        for ws in list(self.active_connections):
            try:
                await ws.send_json(payload)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.active_connections.discard(ws)


ws_manager = ConnectionManager()


def append_log(state: dict[str, Any], agent: str, message: str, level: str = "info") -> None:
    logs = state.setdefault("logs", [])
    logs.append(
        {
            "timestamp": utc_now_iso(),
            "agent": agent,
            "level": level,
            "message": message,
        }
    )
    if len(logs) > 60:
        del logs[:-60]


async def commit_and_broadcast(state: dict[str, Any]) -> None:
    save_state_to_disk(state)
    await ws_manager.broadcast_state(state)


def sanitize_project_id(raw: str) -> str:
    stem = Path(raw).stem
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-_").upper()
    if not cleaned:
        cleaned = "PRJ-UPLOAD"
    return cleaned[:48]


def _worker_plan_scanner(project_id: str) -> Path:
    inbox_files = sorted(
        p.name for p in INBOX_DIR.iterdir() if p.is_file() and p.name != ".gitkeep"
    )
    floor_height_m = 3.4
    walls = [
        {
            "wall_id": "W-NORTH",
            "category": "Exterior Wall",
            "length_m": 18.0,
            "height_m": floor_height_m,
            "gross_area_sqm": round(18.0 * floor_height_m, 2),
        },
        {
            "wall_id": "W-SOUTH",
            "category": "Exterior Wall",
            "length_m": 18.0,
            "height_m": floor_height_m,
            "gross_area_sqm": round(18.0 * floor_height_m, 2),
        },
        {
            "wall_id": "W-EAST",
            "category": "Exterior Wall",
            "length_m": 12.0,
            "height_m": floor_height_m,
            "gross_area_sqm": round(12.0 * floor_height_m, 2),
        },
        {
            "wall_id": "W-INT-01",
            "category": "Interior Partition",
            "length_m": 14.0,
            "height_m": floor_height_m,
            "gross_area_sqm": round(14.0 * floor_height_m, 2),
        },
    ]

    openings = [
        {
            "id": "D1",
            "type": "door",
            "wall_id": "W-NORTH",
            "width_m": 1.2,
            "height_m": 2.4,
            "qty": 2,
            "area_sqm": round(1.2 * 2.4 * 2, 2),
        },
        {
            "id": "W1",
            "type": "window",
            "wall_id": "W-NORTH",
            "width_m": 1.8,
            "height_m": 1.5,
            "qty": 3,
            "area_sqm": round(1.8 * 1.5 * 3, 2),
        },
        {
            "id": "W2",
            "type": "window",
            "wall_id": "W-SOUTH",
            "width_m": 2.0,
            "height_m": 1.5,
            "qty": 4,
            "area_sqm": round(2.0 * 1.5 * 4, 2),
        },
        {
            "id": "W3",
            "type": "window",
            "wall_id": "W-EAST",
            "width_m": 1.6,
            "height_m": 1.4,
            "qty": 2,
            "area_sqm": round(1.6 * 1.4 * 2, 2),
        },
        {
            "id": "D2",
            "type": "door",
            "wall_id": "W-INT-01",
            "width_m": 0.9,
            "height_m": 2.1,
            "qty": 3,
            "area_sqm": round(0.9 * 2.1 * 3, 2),
        },
    ]

    total_gross = round(sum(w["gross_area_sqm"] for w in walls), 2)
    total_deductions = round(sum(o["area_sqm"] for o in openings), 2)
    expected_net = round(total_gross - total_deductions, 2)

    payload = {
        "project_id": project_id,
        "generated_at": utc_now_iso(),
        "source_inbox_files": inbox_files,
        "grid_axes": {
            "x_axes": ["A", "B", "C", "D"],
            "y_axes": ["1", "2", "3"],
            "x_spacings_m": [6.0, 6.0, 6.0],
            "y_spacings_m": [6.0, 6.0],
        },
        "floor_to_floor_height_m": floor_height_m,
        "walls": walls,
        "openings": openings,
        "summary": {
            "total_gross_wall_area_sqm": total_gross,
            "total_opening_deduction_sqm": total_deductions,
            "expected_net_wall_area_sqm": expected_net,
        },
    }

    out_path = DESIGN_DIR / f"{project_id}_grids_and_openings.json"
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    return out_path


def _worker_structural_designer(project_id: str, grids_path: Path) -> Path:
    with grids_path.open("r", encoding="utf-8") as f:
        grids_data = json.load(f)

    x_axes = grids_data["grid_axes"]["x_axes"]
    y_axes = grids_data["grid_axes"]["y_axes"]
    max_span = max(
        grids_data["grid_axes"]["x_spacings_m"] + grids_data["grid_axes"]["y_spacings_m"]
    )
    story_height = grids_data["floor_to_floor_height_m"]

    payload = {
        "project_id": project_id,
        "generated_at": utc_now_iso(),
        "design_codes": ["NSCP 2015", "ACI 318-19"],
        "seismic_zone": "Zone 4 (Special Moment Resisting Frame)",
        "materials": {
            "fc_prime_mpa": 28.0,
            "fy_main_rebar_mpa": 415.0,
            "fy_ties_stirrups_mpa": 275.0,
            "concrete_cover_mm": {"columns": 40, "beams": 40, "footings": 75},
        },
        "grid_reference": {
            "x_axes": x_axes,
            "y_axes": y_axes,
            "governing_span_m": max_span,
            "floor_to_floor_height_m": story_height,
        },
        "member_schedule": {
            "columns": [
                {
                    "mark": "C1",
                    "locations": "Corner Grids (A1, A3, D1, D3)",
                    "width_mm": 400,
                    "depth_mm": 400,
                    "main_rebar": "8-20mm dia. Grade 60",
                    "ties": "10mm dia. @ 100mm O.C. (confined), 150mm O.C. (mid)",
                },
                {
                    "mark": "C2",
                    "locations": "Interior & Perimeter Grids",
                    "width_mm": 450,
                    "depth_mm": 450,
                    "main_rebar": "12-20mm dia. Grade 60",
                    "ties": "10mm dia. @ 100mm O.C. (confined), 150mm O.C. (mid)",
                },
            ],
            "beams": [
                {
                    "mark": "B1",
                    "span_m": max_span,
                    "width_mm": 300,
                    "depth_mm": 500,
                    "top_rebar": "4-20mm dia. continuous + 2-20mm dia. at supports",
                    "bottom_rebar": "3-20mm dia. continuous + 2-16mm dia. at midspan",
                    "stirrups": "10mm dia. @ 100mm (2h from face), 150mm midspan",
                },
                {
                    "mark": "TB1",
                    "span_m": max_span,
                    "width_mm": 250,
                    "depth_mm": 400,
                    "top_rebar": "3-16mm dia. continuous",
                    "bottom_rebar": "3-16mm dia. continuous",
                    "stirrups": "10mm dia. @ 125mm O.C.",
                },
            ],
            "footings": [
                {
                    "mark": "F1",
                    "column_mark": "C1",
                    "length_mm": 2000,
                    "width_mm": 2000,
                    "thickness_mm": 450,
                    "bottom_rebar_both_ways": "11-16mm dia. @ 175mm O.C. B.W.",
                },
                {
                    "mark": "F2",
                    "column_mark": "C2",
                    "length_mm": 2400,
                    "width_mm": 2400,
                    "thickness_mm": 500,
                    "bottom_rebar_both_ways": "13-16mm dia. @ 175mm O.C. B.W.",
                },
            ],
        },
    }

    out_path = DESIGN_DIR / f"{project_id}_structural_schedule.json"
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    return out_path


def _worker_boq_estimator(
    project_id: str, grids_path: Path, simulate_qa_error: bool
) -> Path:
    with grids_path.open("r", encoding="utf-8") as f:
        grids_data = json.load(f)

    deductions_by_wall: dict[str, float] = {}
    for opening in grids_data["openings"]:
        wid = opening["wall_id"]
        deductions_by_wall[wid] = round(
            deductions_by_wall.get(wid, 0.0) + float(opening["area_sqm"]), 2
        )

    out_path = BUILD_DIR / f"{project_id}_BOQ_Audit.csv"
    fieldnames = [
        "Item_Code",
        "Wall_ID",
        "Description",
        "Gross_Area_sqm",
        "Deductions_sqm",
        "Net_Area_sqm",
        "Unit_Rate_PHP",
        "Total_Cost_PHP",
    ]

    with out_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for idx, wall in enumerate(grids_data["walls"], start=1):
            gross = round(float(wall["gross_area_sqm"]), 2)
            deduction = (
                0.0
                if simulate_qa_error
                else round(float(deductions_by_wall.get(wall["wall_id"], 0.0)), 2)
            )
            net = round(gross - deduction, 2)
            unit_rate = 425.00 if wall["category"] == "Exterior Wall" else 360.00
            total_cost = round(net * unit_rate, 2)
            writer.writerow(
                {
                    "Item_Code": f"PNT-{idx:02d}",
                    "Wall_ID": wall["wall_id"],
                    "Description": f"{wall['category']} Architectural Paint Finish",
                    "Gross_Area_sqm": f"{gross:.2f}",
                    "Deductions_sqm": f"{deduction:.2f}",
                    "Net_Area_sqm": f"{net:.2f}",
                    "Unit_Rate_PHP": f"{unit_rate:.2f}",
                    "Total_Cost_PHP": f"{total_cost:.2f}",
                }
            )

    return out_path


def _worker_qa_inspector(boq_path: Path) -> tuple[bool, str]:
    if not boq_path.exists():
        return False, f"Missing BOQ audit file: {boq_path.name}"

    total_gross = 0.0
    total_deductions = 0.0
    total_net = 0.0
    row_count = 0

    with boq_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            row_count += 1
            gross = float(row["Gross_Area_sqm"])
            deductions = float(row["Deductions_sqm"])
            net = float(row["Net_Area_sqm"])
            total_gross += gross
            total_deductions += deductions
            total_net += net

            if deductions <= 0.0:
                return (
                    False,
                    f"QA FAIL on {row['Wall_ID']}: Deductions_sqm={deductions:.2f} (door/window openings omitted)",
                )
            if abs((gross - deductions) - net) > 0.01:
                return (
                    False,
                    f"QA FAIL on {row['Wall_ID']}: Gross ({gross:.2f}) - Deductions ({deductions:.2f}) != Net ({net:.2f})",
                )

    if row_count == 0:
        return False, "QA FAIL: BOQ CSV contains no line items"

    if total_deductions <= 0.0 or abs((total_gross - total_deductions) - total_net) > 0.02:
        return (
            False,
            f"QA FAIL: Aggregate math mismatch (Gross={total_gross:.2f}, Deductions={total_deductions:.2f}, Net={total_net:.2f})",
        )

    return (
        True,
        f"QA PASS: Verified {row_count} wall items (Gross={total_gross:.2f} sqm, Deductions={total_deductions:.2f} sqm, Net={total_net:.2f} sqm)",
    )


async def run_pipeline(project_id: str, simulate_qa_error: bool = False) -> None:
    try:
        state = load_state_from_disk()
        state["project_id"] = project_id
        state["stage"] = "design"
        state["manager_location"] = "design_studio"
        state["requires_human_approval"] = False
        state["active_deliverable"] = f"{project_id} — Dispatching to Design Studio"
        for key, agent in state["agents"].items():
            if key == "manager":
                agent["status"] = "working"
                agent["task"] = f"Dispatching {project_id} to Zone 1 (Design Studio)"
            else:
                agent["status"] = "idle"
                agent["task"] = "Queued for pipeline handoff"

        append_log(
            state,
            "manager",
            f"Started pipeline for {project_id} (simulate_qa_error={simulate_qa_error})",
            "info",
        )
        await commit_and_broadcast(state)
        await asyncio.sleep(PIPELINE_STEP_DELAY)

        # Zone 1A: Plan Scanner
        state["agents"]["plan_scanner"]["status"] = "working"
        state["agents"]["plan_scanner"]["task"] = f"Extracting grids & openings for {project_id}"
        state["active_deliverable"] = f"{project_id}_grids_and_openings.json (scanning...)"
        append_log(state, "plan_scanner", f"Reading 00_inbox/ for {project_id}", "info")
        await commit_and_broadcast(state)
        await asyncio.sleep(PIPELINE_STEP_DELAY)

        grids_path = _worker_plan_scanner(project_id)
        state["quota"]["tokens_used"] += 1850
        state["quota"]["requests_used"] += 1
        state["agents"]["plan_scanner"]["status"] = "done"
        state["agents"]["plan_scanner"]["task"] = f"Generated {grids_path.name}"
        state["active_deliverable"] = grids_path.name
        append_log(state, "plan_scanner", f"Wrote 01_design_studio/{grids_path.name}", "success")
        await commit_and_broadcast(state)
        await asyncio.sleep(PIPELINE_STEP_DELAY)

        # Zone 1B: Structural Designer
        state["agents"]["structural_designer"]["status"] = "working"
        state["agents"]["structural_designer"]["task"] = "Sizing RC columns, beams & footings (NSCP 2015)"
        state["active_deliverable"] = f"{project_id}_structural_schedule.json (sizing...)"
        append_log(
            state,
            "structural_designer",
            f"Running NSCP 2015 / ACI 318-19 member sizing from {grids_path.name}",
            "info",
        )
        await commit_and_broadcast(state)
        await asyncio.sleep(PIPELINE_STEP_DELAY)

        struct_path = _worker_structural_designer(project_id, grids_path)
        state["quota"]["tokens_used"] += 2420
        state["quota"]["requests_used"] += 1
        state["agents"]["structural_designer"]["status"] = "done"
        state["agents"]["structural_designer"]["task"] = f"Issued {struct_path.name}"
        state["active_deliverable"] = struct_path.name
        append_log(
            state,
            "structural_designer",
            f"Wrote 01_design_studio/{struct_path.name}",
            "success",
        )
        await commit_and_broadcast(state)
        await asyncio.sleep(PIPELINE_STEP_DELAY)

        # Handoff to Zone 2: Build & QA Line
        state["stage"] = "build"
        state["manager_location"] = "build_line"
        state["agents"]["manager"]["task"] = f"Supervising {project_id} on Build & QA Line"
        append_log(state, "manager", "Handed off design deliverables to Zone 2 (Build & QA Line)", "info")
        await commit_and_broadcast(state)
        await asyncio.sleep(PIPELINE_STEP_DELAY)

        # Zone 2A: BOQ Estimator
        state["agents"]["boq_estimator"]["status"] = "working"
        state["agents"]["boq_estimator"]["task"] = (
            "Computing BOQ takeoff (QA fault injected)"
            if simulate_qa_error
            else "Computing BOQ takeoff & opening deductions"
        )
        state["active_deliverable"] = f"{project_id}_BOQ_Audit.csv (estimating...)"
        append_log(state, "boq_estimator", f"Generating BOQ audit sheet for {project_id}", "info")
        await commit_and_broadcast(state)
        await asyncio.sleep(PIPELINE_STEP_DELAY)

        boq_path = _worker_boq_estimator(project_id, grids_path, simulate_qa_error)
        state["quota"]["tokens_used"] += 1960
        state["quota"]["requests_used"] += 1
        state["agents"]["boq_estimator"]["status"] = "done"
        state["agents"]["boq_estimator"]["task"] = f"Generated {boq_path.name}"
        state["active_deliverable"] = boq_path.name
        append_log(state, "boq_estimator", f"Wrote 02_build_line/{boq_path.name}", "success")
        await commit_and_broadcast(state)
        await asyncio.sleep(PIPELINE_STEP_DELAY)

        # Zone 2B: QA Inspector
        state["agents"]["qa_inspector"]["status"] = "working"
        state["agents"]["qa_inspector"]["task"] = f"Auditing {boq_path.name} math & deductions"
        append_log(state, "qa_inspector", f"Auditing 02_build_line/{boq_path.name}", "info")
        await commit_and_broadcast(state)
        await asyncio.sleep(PIPELINE_STEP_DELAY)

        passed, qa_message = _worker_qa_inspector(boq_path)
        state["quota"]["tokens_used"] += 1120
        state["quota"]["requests_used"] += 1

        if not passed:
            state["stage"] = "qa_blocked"
            state["requires_human_approval"] = False
            state["agents"]["qa_inspector"]["status"] = "alert"
            state["agents"]["qa_inspector"]["task"] = qa_message
            state["agents"]["manager"]["status"] = "alert"
            state["agents"]["manager"]["task"] = "Pipeline halted at QA gate"
            state["active_deliverable"] = f"{boq_path.name} (QA BLOCKED)"
            append_log(state, "qa_inspector", qa_message, "error")
            await commit_and_broadcast(state)
            return

        state["agents"]["qa_inspector"]["status"] = "done"
        state["agents"]["qa_inspector"]["task"] = qa_message
        append_log(state, "qa_inspector", qa_message, "success")
        await commit_and_broadcast(state)
        await asyncio.sleep(PIPELINE_STEP_DELAY)

        # Zone 3: Manager returns to Lounge for Human Approval
        state["stage"] = "awaiting_approval"
        state["manager_location"] = "lounge"
        state["requires_human_approval"] = True
        state["agents"]["manager"]["status"] = "waiting"
        state["agents"]["manager"]["task"] = f"Awaiting human approval to ship {project_id}"
        state["active_deliverable"] = f"{project_id} Deliverable Package (3 files ready)"
        append_log(
            state,
            "manager",
            f"All checks passed for {project_id}. Awaiting human sign-off in Lounge.",
            "warn",
        )
        await commit_and_broadcast(state)
    except Exception as exc:
        state = load_state_from_disk()
        state["stage"] = "qa_blocked"
        state["requires_human_approval"] = False
        state["agents"]["manager"]["status"] = "alert"
        state["agents"]["manager"]["task"] = f"Pipeline error: {exc}"
        append_log(state, "manager", f"Unhandled pipeline error: {exc}", "error")
        await commit_and_broadcast(state)
    finally:
        if pipeline_lock.locked():
            pipeline_lock.release()


class RunRequest(BaseModel):
    project_id: str = Field(..., min_length=1, max_length=64)
    simulate_qa_error: bool = False


class ResetRequest(BaseModel):
    clear_files: bool = False


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_workspace()
    yield


app = FastAPI(title="Bots Room — Design & Build Manager", lifespan=lifespan)
ensure_workspace()


@app.get("/")
async def serve_dashboard() -> FileResponse:
    index_path = BASE_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="index.html not found")
    return FileResponse(index_path, media_type="text/html")


@app.get("/api/state")
async def get_state() -> dict[str, Any]:
    return load_state_from_disk()


@app.post("/api/run")
async def trigger_run(req: RunRequest) -> dict[str, Any]:
    global active_task
    if pipeline_lock.locked():
        raise HTTPException(status_code=409, detail="Pipeline is already running")

    await pipeline_lock.acquire()
    try:
        active_task = asyncio.create_task(
            run_pipeline(req.project_id, req.simulate_qa_error)
        )
    except Exception:
        pipeline_lock.release()
        raise

    return {"status": "started", "project_id": req.project_id}


@app.post("/api/approve")
async def approve_deliverable():
    state = load_state_from_disk()
    if not state.get("requires_human_approval"):
        return JSONResponse(
            status_code=400,
            content={"status": "rejected", "reason": "No deliverable awaiting approval"},
        )

    project_id = state.get("project_id")
    if not project_id:
        return JSONResponse(
            status_code=400,
            content={"status": "rejected", "reason": "No deliverable awaiting approval"},
        )

    shipped_files: list[str] = []
    for source_dir in (DESIGN_DIR, BUILD_DIR):
        for artifact in sorted(source_dir.glob(f"{project_id}*")):
            if artifact.is_file():
                dest = SHIP_DIR / artifact.name
                shutil.copy2(artifact, dest)
                shipped_files.append(artifact.name)

    state["stage"] = "shipped"
    state["manager_location"] = "lounge"
    state["requires_human_approval"] = False
    state["active_deliverable"] = f"{project_id} Shipped ({len(shipped_files)} files)"
    state["agents"]["manager"]["status"] = "done"
    state["agents"]["manager"]["task"] = f"Shipped {project_id} to 03_ready_to_ship/"
    append_log(
        state,
        "manager",
        f"Approved and shipped {len(shipped_files)} files to 03_ready_to_ship/: {', '.join(shipped_files)}",
        "success",
    )
    await commit_and_broadcast(state)
    return {
        "status": "approved",
        "project_id": project_id,
        "shipped_files": shipped_files,
    }


@app.post("/api/upload")
async def upload_plan(file: UploadFile = File(...)) -> dict[str, Any]:
    global active_task
    if pipeline_lock.locked():
        raise HTTPException(status_code=409, detail="Pipeline is already running")

    original_name = Path(file.filename or "uploaded_plan.pdf").name
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", original_name)
    if not safe_name or safe_name == ".gitkeep":
        safe_name = "uploaded_plan.pdf"

    dest_path = INBOX_DIR / safe_name
    content = await file.read()
    with dest_path.open("wb") as f:
        f.write(content)

    project_id = sanitize_project_id(safe_name)

    await pipeline_lock.acquire()
    try:
        active_task = asyncio.create_task(run_pipeline(project_id, False))
    except Exception:
        pipeline_lock.release()
        raise

    return {
        "status": "started",
        "project_id": project_id,
        "filename": safe_name,
    }


@app.post("/api/reset")
async def reset_workspace(req: Optional[ResetRequest] = None) -> dict[str, Any]:
    clear_files = req.clear_files if req is not None else False
    async with pipeline_lock:
        if clear_files:
            for folder in WORKSPACE_DIRS:
                if folder.exists():
                    for item in folder.iterdir():
                        if item.name == ".gitkeep":
                            continue
                        if item.is_file() or item.is_symlink():
                            item.unlink()
                        elif item.is_dir():
                            shutil.rmtree(item)
        fresh_state = build_default_state()
        append_log(fresh_state, "manager", "Workspace reset to idle standby", "info")
        await commit_and_broadcast(fresh_state)
    return {"status": "reset", "cleared_files": clear_files}


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    await ws_manager.connect(websocket)
    try:
        await websocket.send_json(
            {"type": "state_update", "state": load_state_from_disk()}
        )
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket)
    except Exception:
        ws_manager.disconnect(websocket)
