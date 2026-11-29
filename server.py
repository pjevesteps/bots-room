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
from typing import Any, Literal, Optional

from fastapi import FastAPI, File, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from workers.struct_ai_worker import DEFAULT_BEAM_PROMPT, execute_struct_ai_beam_workflow
from workers.structural_office_worker import (
    DEFAULT_BUILDING_PROMPT,
    execute_structural_office_workflow,
)
from workers.structural_bridge import (
    execute_hybrid_redesign_workflow,
    get_backend_url,
    probe_backend,
    run_boq_estimator,
    run_plan_scanner,
    run_qa_inspector,
    run_structural_designer,
)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("BOTS_ROOM_DATA_DIR", str(BASE_DIR))).resolve()
PIPELINE_STEP_DELAY = float(os.environ.get("PIPELINE_STEP_DELAY", "1.2"))

INBOX_DIR = DATA_DIR / "00_inbox"
DESIGN_DIR = DATA_DIR / "01_design_studio"
BUILD_DIR = DATA_DIR / "02_build_line"
SHIP_DIR = DATA_DIR / "03_ready_to_ship"
STATE_FILE = DATA_DIR / "state.json"

WORKSPACE_DIRS = (INBOX_DIR, DESIGN_DIR, BUILD_DIR, SHIP_DIR)
ZONE_MAP: dict[str, Path] = {
    "inbox": INBOX_DIR,
    "design_studio": DESIGN_DIR,
    "build_line": BUILD_DIR,
    "ready_to_ship": SHIP_DIR,
}

pipeline_lock = asyncio.Lock()
active_task: Optional[asyncio.Task[Any]] = None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


DEFAULT_ENGINEERING_STANDARDS: dict[str, Any] = {
    "fc_mpa": 28.0,
    "fy_mpa": 415.0,
    "seismic_zone": 4,
    "ext_paint_rate": 425.0,
    "int_paint_rate": 360.0,
}


def build_default_state(
    bridge_connected: bool = False,
    engineering_standards: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    standards = dict(DEFAULT_ENGINEERING_STANDARDS)
    if isinstance(engineering_standards, dict):
        standards.update(engineering_standards)
    return {
        "project_id": None,
        "stage": "idle",
        "manager_location": "lounge",
        "requires_human_approval": False,
        "active_deliverable": "None",
        "bridge_connected": bridge_connected,
        "structural_backend_url": get_backend_url(),
        "qa_summary": {
            "passed": False,
            "code_standard": "NSCP 2015 / ACI 318-19",
            "notes": "No audit executed yet",
        },
        "engineering_standards": standards,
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
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        data = build_default_state()
        save_state_to_disk(data)
        return data

    # Ensure newly added bridge keys are always present
    data.setdefault("bridge_connected", False)
    data["structural_backend_url"] = get_backend_url()
    data.setdefault(
        "qa_summary",
        {
            "passed": False,
            "code_standard": "NSCP 2015 / ACI 318-19",
            "notes": "No audit executed yet",
        },
    )
    existing_std = data.get("engineering_standards")
    merged_std = dict(DEFAULT_ENGINEERING_STANDARDS)
    if isinstance(existing_std, dict):
        merged_std.update(existing_std)
    data["engineering_standards"] = merged_std
    return data


def save_state_to_disk(state: dict[str, Any]) -> None:
    state["updated_at"] = utc_now_iso()
    state["structural_backend_url"] = get_backend_url()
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


def _parse_float(value: Any, default: float = 0.0) -> float:
    try:
        cleaned = str(value).replace(",", "").strip()
        return round(float(cleaned), 2)
    except (TypeError, ValueError):
        return default


def _extract_bom_rows(project_id: str) -> list[dict[str, Any]]:
    candidates = [
        BUILD_DIR / f"{project_id}_PNS49_BOM.csv",
        BUILD_DIR / f"{project_id}_BOQ_Audit.csv",
        SHIP_DIR / f"{project_id}_PNS49_BOM.csv",
        SHIP_DIR / f"{project_id}_BOQ_Audit.csv",
    ]
    csv_path = next((p for p in candidates if p.exists() and p.is_file()), None)
    if csv_path is None:
        return []

    rows: list[dict[str, Any]] = []
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for idx, row in enumerate(reader, start=1):
            if "Gross_Area_sqm" in row and "Net_Area_sqm" in row:
                rows.append(
                    {
                        "item": row.get("Item_Code") or f"ITEM-{idx:02d}",
                        "description": f"{row.get('Wall_ID', '')} — {row.get('Description', '')}".strip(" —"),
                        "qty": _parse_float(row.get("Net_Area_sqm")),
                        "unit": "sqm",
                        "total": _parse_float(row.get("Total_Cost_PHP")),
                    }
                )
            else:
                # Handle PNS 49 / structural_ai_office_starter BOM CSV headers flexibly
                lower_map = {str(k).strip().lower(): v for k, v in row.items() if k is not None}
                item = (
                    lower_map.get("item_no")
                    or lower_map.get("item")
                    or lower_map.get("item_code")
                    or f"BOM-{idx:02d}"
                )
                desc = (
                    lower_map.get("description")
                    or lower_map.get("element_group")
                    or lower_map.get("material")
                    or "Structural Line Item"
                )
                qty = _parse_float(
                    lower_map.get("quantity")
                    or lower_map.get("qty")
                    or lower_map.get("total_weight_kg")
                    or lower_map.get("gross_volume_m3")
                    or 0.0
                )
                unit = lower_map.get("unit") or "lot"
                total = _parse_float(
                    lower_map.get("total_cost_php")
                    or lower_map.get("total")
                    or lower_map.get("amount_php")
                    or 0.0
                )
                if str(item).strip() or str(desc).strip():
                    rows.append(
                        {
                            "item": str(item).strip(),
                            "description": str(desc).strip(),
                            "qty": qty,
                            "unit": str(unit).strip(),
                            "total": total,
                        }
                    )
    return rows


async def run_pipeline(
    project_id: str,
    simulate_qa_error: bool = False,
    mode: str = "office_bridge",
    prompt: str = "",
    simulate_failing_beam: bool = True,
) -> None:
    try:
        # Yield once so POST /api/run flushes its HTTP 200 response immediately
        await asyncio.sleep(0)
        if mode == "hybrid_redesign":
            state = load_state_from_disk()
            state["project_id"] = project_id
            state["stage"] = "design"
            state["manager_location"] = "design_studio"
            state["requires_human_approval"] = False
            state["active_deliverable"] = f"{project_id} — Full Building + struct-AI Hybrid Redesign"
            for key, agent in state["agents"].items():
                if key == "manager":
                    agent["status"] = "working"
                    agent["task"] = f"Coordinating Hybrid Redesign for {project_id}"
                else:
                    agent["status"] = "idle"
                    agent["task"] = "Queued for hybrid redesign handoff"
            append_log(
                state,
                "manager",
                f"Started hybrid_redesign workflow for {project_id}",
                "info",
            )
            await commit_and_broadcast(state)

            async def _on_hybrid_progress(event: dict[str, Any]) -> None:
                if "stage" in event:
                    state["stage"] = event["stage"]
                if "manager_location" in event:
                    state["manager_location"] = event["manager_location"]
                if "deliverable" in event:
                    state["active_deliverable"] = event["deliverable"]
                agent_key = event.get("agent")
                if agent_key and agent_key in state["agents"]:
                    if "status" in event:
                        state["agents"][agent_key]["status"] = event["status"]
                    if "task" in event:
                        state["agents"][agent_key]["task"] = event["task"]
                    if event.get("status") == "done":
                        state["quota"]["tokens_used"] += 1550
                        state["quota"]["requests_used"] += 1
                    append_log(
                        state,
                        agent_key,
                        event.get("task", "Updated status"),
                        "success" if event.get("status") == "done" else "info",
                    )
                await commit_and_broadcast(state)

            hybrid_res = await execute_hybrid_redesign_workflow(
                project_id=project_id,
                inbox_dir=INBOX_DIR,
                design_dir=DESIGN_DIR,
                build_dir=BUILD_DIR,
                on_progress=_on_hybrid_progress,
                simulate_qa_error=simulate_qa_error,
                simulate_failing_beam=simulate_failing_beam,
                step_delay=PIPELINE_STEP_DELAY,
                standards=state.get("engineering_standards"),
            )
            state["bridge_connected"] = hybrid_res.get("bridge_connected", state["bridge_connected"])
            state["qa_summary"] = hybrid_res["qa_summary"]
            if not hybrid_res["passed"]:
                state["stage"] = "qa_blocked"
                state["requires_human_approval"] = False
                state["agents"]["qa_inspector"]["status"] = "alert"
                state["agents"]["qa_inspector"]["task"] = hybrid_res["qa_summary"]["notes"]
                state["agents"]["manager"]["status"] = "alert"
                state["agents"]["manager"]["task"] = "Hybrid redesign halted at QA gate"
                state["active_deliverable"] = f"{project_id} Hybrid Package (QA BLOCKED)"
                append_log(state, "qa_inspector", hybrid_res["qa_summary"]["notes"], "error")
                await commit_and_broadcast(state)
                return

            state["agents"]["qa_inspector"]["status"] = "done"
            state["agents"]["qa_inspector"]["task"] = hybrid_res["qa_summary"]["notes"]
            state["stage"] = "awaiting_approval"
            state["manager_location"] = "lounge"
            state["requires_human_approval"] = True
            state["agents"]["manager"]["status"] = "waiting"
            state["agents"]["manager"]["task"] = f"Awaiting human approval to ship {project_id}"
            state["active_deliverable"] = (
                f"{project_id} Hybrid Redesign Package ({len(hybrid_res['artifacts'])} files ready)"
            )
            append_log(
                state,
                "manager",
                f"Hybrid Redesign passed QA ({len(hybrid_res['redesign_summary'])} beam(s) resized). Awaiting sign-off in Lounge.",
                "warn",
            )
            await commit_and_broadcast(state)
            return

        if mode == "struct_ai_beam":
            state = load_state_from_disk()
            state["project_id"] = project_id
            state["stage"] = "design"
            state["manager_location"] = "design_studio"
            state["requires_human_approval"] = False
            state["active_deliverable"] = f"{project_id} — struct-AI RC Beam Design"
            for key, agent in state["agents"].items():
                if key == "manager":
                    agent["status"] = "working"
                    agent["task"] = f"Dispatching {project_id} to struct-AI FastMCP"
                else:
                    agent["status"] = "idle"
                    agent["task"] = "Standby for struct-AI MCP tool call"
            append_log(
                state,
                "manager",
                f"Started struct_ai_beam workflow for {project_id}",
                "info",
            )
            await commit_and_broadcast(state)

            async def _on_struct_ai_progress(event: dict[str, Any]) -> None:
                if "stage" in event:
                    state["stage"] = event["stage"]
                if "manager_location" in event:
                    state["manager_location"] = event["manager_location"]
                if "deliverable" in event:
                    state["active_deliverable"] = event["deliverable"]
                agent_key = event.get("agent")
                if agent_key and agent_key in state["agents"]:
                    if "status" in event:
                        state["agents"][agent_key]["status"] = event["status"]
                    if "task" in event:
                        state["agents"][agent_key]["task"] = event["task"]
                    if event.get("status") == "done":
                        state["quota"]["tokens_used"] += 1250
                        state["quota"]["requests_used"] += 1
                    append_log(
                        state,
                        agent_key,
                        event.get("task", "Updated status"),
                        "success" if event.get("status") == "done" else "info",
                    )
                await commit_and_broadcast(state)

            tokens_before = int(state["quota"].get("tokens_used", 0))
            requests_before = int(state["quota"].get("requests_used", 0))

            beam_res = await execute_struct_ai_beam_workflow(
                job_id=project_id,
                prompt=prompt or DEFAULT_BEAM_PROMPT,
                design_dir=DESIGN_DIR,
                build_dir=BUILD_DIR,
                on_progress=_on_struct_ai_progress,
                simulate_qa_error=simulate_qa_error,
                step_delay=PIPELINE_STEP_DELAY,
                standards=state.get("engineering_standards"),
            )
            token_usage = beam_res.get("token_usage") or {}
            real_tokens = int(token_usage.get("total_tokens", 0) or 0)
            real_requests = int(token_usage.get("requests", 0) or 0)
            if real_tokens > 0:
                state["quota"]["tokens_used"] = tokens_before + real_tokens
                state["quota"]["requests_used"] = requests_before + max(1, real_requests)
            state["qa_summary"] = beam_res["qa_summary"]
            if not beam_res["passed"]:
                state["stage"] = "qa_blocked"
                state["requires_human_approval"] = False
                state["agents"]["qa_inspector"]["status"] = "alert"
                state["agents"]["qa_inspector"]["task"] = beam_res["qa_summary"]["notes"]
                state["agents"]["manager"]["status"] = "alert"
                state["agents"]["manager"]["task"] = "RC beam pipeline halted at QA gate"
                state["active_deliverable"] = f"{project_id} RC Beam (QA BLOCKED)"
                append_log(state, "qa_inspector", beam_res["qa_summary"]["notes"], "error")
                await commit_and_broadcast(state)
                return

            state["agents"]["qa_inspector"]["status"] = "done"
            state["agents"]["qa_inspector"]["task"] = beam_res["qa_summary"]["notes"]
            state["stage"] = "awaiting_approval"
            state["manager_location"] = "lounge"
            state["requires_human_approval"] = True
            state["agents"]["manager"]["status"] = "waiting"
            state["agents"]["manager"]["task"] = f"Awaiting human approval to ship {project_id}"
            state["active_deliverable"] = (
                f"{project_id} RC Beam Package ({len(beam_res['artifacts'])} files ready)"
            )
            append_log(
                state,
                "manager",
                f"struct-AI RC beam design passed QA for {project_id}. Awaiting sign-off in Lounge.",
                "warn",
            )
            await commit_and_broadcast(state)
            return

        if mode == "structural_office":
            state = load_state_from_disk()
            state["project_id"] = project_id
            state["stage"] = "design"
            state["manager_location"] = "design_studio"
            state["requires_human_approval"] = False
            state["active_deliverable"] = f"{project_id} — Building AI Agent (Structural AI Office)"
            for key, agent in state["agents"].items():
                if key == "manager":
                    agent["status"] = "working"
                    agent["task"] = f"Dispatching {project_id} to Building AI Agent (FastMCP)"
                else:
                    agent["status"] = "idle"
                    agent["task"] = "Standby for Structural AI Office MCP call"
            append_log(
                state,
                "manager",
                f"Started structural_office Building AI workflow for {project_id}",
                "info",
            )
            await commit_and_broadcast(state)

            async def _on_office_progress(event: dict[str, Any]) -> None:
                if "stage" in event:
                    state["stage"] = event["stage"]
                if "manager_location" in event:
                    state["manager_location"] = event["manager_location"]
                if "deliverable" in event:
                    state["active_deliverable"] = event["deliverable"]
                agent_key = event.get("agent")
                if agent_key and agent_key in state["agents"]:
                    if "status" in event:
                        state["agents"][agent_key]["status"] = event["status"]
                    if "task" in event:
                        state["agents"][agent_key]["task"] = event["task"]
                    if event.get("status") == "done":
                        state["quota"]["tokens_used"] += 1450
                        state["quota"]["requests_used"] += 1
                    append_log(
                        state,
                        agent_key,
                        event.get("task", "Updated status"),
                        "success" if event.get("status") == "done" else "info",
                    )
                await commit_and_broadcast(state)

            office_res = await execute_structural_office_workflow(
                project_id=project_id,
                job_id=project_id,
                prompt=prompt or DEFAULT_BUILDING_PROMPT,
                design_dir=DESIGN_DIR,
                build_dir=BUILD_DIR,
                on_progress=_on_office_progress,
                simulate_qa_error=simulate_qa_error,
                step_delay=PIPELINE_STEP_DELAY,
            )
            state["qa_summary"] = office_res["qa_summary"]
            if not office_res["passed"]:
                state["stage"] = "qa_blocked"
                state["requires_human_approval"] = False
                state["agents"]["qa_inspector"]["status"] = "alert"
                state["agents"]["qa_inspector"]["task"] = office_res["qa_summary"]["notes"]
                state["agents"]["manager"]["status"] = "alert"
                state["agents"]["manager"]["task"] = "Building AI pipeline halted at QA gate"
                state["active_deliverable"] = f"{project_id} Building Package (QA BLOCKED)"
                append_log(state, "qa_inspector", office_res["qa_summary"]["notes"], "error")
                await commit_and_broadcast(state)
                return

            state["agents"]["qa_inspector"]["status"] = "done"
            state["agents"]["qa_inspector"]["task"] = office_res["qa_summary"]["notes"]
            state["stage"] = "awaiting_approval"
            state["manager_location"] = "lounge"
            state["requires_human_approval"] = True
            state["agents"]["manager"]["status"] = "waiting"
            state["agents"]["manager"]["task"] = f"Awaiting human approval to ship {project_id}"
            state["active_deliverable"] = (
                f"{project_id} Building OBO Package ({len(office_res['artifacts'])} files ready)"
            )
            append_log(
                state,
                "manager",
                f"Building AI passed QA — {office_res['qa_summary']['notes']}. Awaiting sign-off in Lounge.",
                "warn",
            )
            await commit_and_broadcast(state)
            return

        bridge_connected = await probe_backend()
        state = load_state_from_disk()
        state["bridge_connected"] = bridge_connected
        state["structural_backend_url"] = get_backend_url()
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

        mode_label = "LIVE BRIDGE" if bridge_connected else "OFFLINE FALLBACK"
        append_log(
            state,
            "manager",
            f"Started pipeline for {project_id} ({mode_label}, simulate_qa_error={simulate_qa_error})",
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

        active_standards = state.get("engineering_standards")
        scan_res = await run_plan_scanner(
            project_id, INBOX_DIR, DESIGN_DIR, bridge_connected, standards=active_standards
        )
        grids_path: Path = scan_res["grids_path"]
        state["quota"]["tokens_used"] += 1850
        state["quota"]["requests_used"] += 1
        state["agents"]["plan_scanner"]["status"] = "done"
        state["agents"]["plan_scanner"]["task"] = f"Generated {', '.join(scan_res['artifacts'])}"
        state["active_deliverable"] = scan_res["artifacts"][-1]
        append_log(state, "plan_scanner", scan_res["note"], "success")
        await commit_and_broadcast(state)
        await asyncio.sleep(PIPELINE_STEP_DELAY)

        # Zone 1B: Structural Designer
        state["agents"]["structural_designer"]["status"] = "working"
        state["agents"]["structural_designer"]["task"] = "Sizing RC columns, beams & footings (NSCP 2015)"
        state["active_deliverable"] = f"{project_id}_structural_schedule.json (sizing...)"
        append_log(
            state,
            "structural_designer",
            f"Running NSCP 2015 / ACI 318-19 design from {grids_path.name}",
            "info",
        )
        await commit_and_broadcast(state)
        await asyncio.sleep(PIPELINE_STEP_DELAY)

        design_res = await run_structural_designer(
            project_id, DESIGN_DIR, grids_path, bridge_connected, standards=active_standards
        )
        state["quota"]["tokens_used"] += 2420
        state["quota"]["requests_used"] += 1
        state["agents"]["structural_designer"]["status"] = "done"
        state["agents"]["structural_designer"]["task"] = f"Issued {', '.join(design_res['artifacts'])}"
        state["active_deliverable"] = design_res["artifacts"][-1]
        append_log(state, "structural_designer", design_res["note"], "success")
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
            else "Computing PNS 49 BOM / BOQ & CAD deliverables"
        )
        state["active_deliverable"] = (
            f"{project_id}_PNS49_BOM.csv (estimating...)"
            if bridge_connected
            else f"{project_id}_BOQ_Audit.csv (estimating...)"
        )
        append_log(state, "boq_estimator", f"Generating BOM/BOQ deliverables for {project_id}", "info")
        await commit_and_broadcast(state)
        await asyncio.sleep(PIPELINE_STEP_DELAY)

        boq_res = await run_boq_estimator(
            project_id,
            DESIGN_DIR,
            BUILD_DIR,
            grids_path,
            simulate_qa_error,
            bridge_connected,
            standards=active_standards,
        )
        boq_path: Path = boq_res["boq_path"]
        state["quota"]["tokens_used"] += 1960
        state["quota"]["requests_used"] += 1
        state["agents"]["boq_estimator"]["status"] = "done"
        state["agents"]["boq_estimator"]["task"] = f"Generated {', '.join(boq_res['artifacts'])}"
        state["active_deliverable"] = boq_path.name
        append_log(state, "boq_estimator", boq_res["note"], "success")
        await commit_and_broadcast(state)
        await asyncio.sleep(PIPELINE_STEP_DELAY)

        # Zone 2B: QA Inspector
        state["agents"]["qa_inspector"]["status"] = "working"
        state["agents"]["qa_inspector"]["task"] = f"Auditing {boq_path.name} & NSCP 2015 checks"
        append_log(state, "qa_inspector", f"Auditing 02_build_line/{boq_path.name}", "info")
        await commit_and_broadcast(state)
        await asyncio.sleep(PIPELINE_STEP_DELAY)

        passed, qa_message, qa_summary = await run_qa_inspector(
            project_id,
            DESIGN_DIR,
            BUILD_DIR,
            boq_path,
            simulate_qa_error,
            bridge_connected,
        )
        state["quota"]["tokens_used"] += 1120
        state["quota"]["requests_used"] += 1
        state["qa_summary"] = qa_summary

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
        total_files = len(list(DESIGN_DIR.glob(f"{project_id}*"))) + len(
            list(BUILD_DIR.glob(f"{project_id}*"))
        )
        state["stage"] = "awaiting_approval"
        state["manager_location"] = "lounge"
        state["requires_human_approval"] = True
        state["agents"]["manager"]["status"] = "waiting"
        state["agents"]["manager"]["task"] = f"Awaiting human approval to ship {project_id}"
        state["active_deliverable"] = f"{project_id} Deliverable Package ({total_files} files ready)"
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
    project_id: str = Field(default="DEMO-001", min_length=1, max_length=64)
    simulate_qa_error: bool = False
    mode: Literal[
        "office_bridge",
        "struct_ai_beam",
        "structural_office",
        "hybrid_redesign",
    ] = "office_bridge"
    prompt: str = ""
    simulate_failing_beam: bool = True


class ResetRequest(BaseModel):
    clear_files: bool = False
    reset_standards: bool = False


class StandardsUpdateRequest(BaseModel):
    fc_mpa: Optional[float] = Field(default=None, ge=17.0, le=80.0)
    fy_mpa: Optional[float] = Field(default=None, ge=230.0, le=550.0)
    seismic_zone: Optional[int] = Field(default=None, ge=1, le=4)
    ext_paint_rate: Optional[float] = Field(default=None, gt=0.0, le=100000.0)
    int_paint_rate: Optional[float] = Field(default=None, gt=0.0, le=100000.0)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_workspace()
    connected = await probe_backend()
    state = load_state_from_disk()
    state["bridge_connected"] = connected
    state["structural_backend_url"] = get_backend_url()
    save_state_to_disk(state)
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


@app.post("/api/settings/standards")
async def update_engineering_standards(req: StandardsUpdateRequest) -> dict[str, Any]:
    state = load_state_from_disk()
    standards = dict(DEFAULT_ENGINEERING_STANDARDS)
    if isinstance(state.get("engineering_standards"), dict):
        standards.update(state["engineering_standards"])

    updates = req.model_dump(exclude_none=True)
    for k, v in updates.items():
        standards[k] = round(float(v), 2) if isinstance(v, float) else int(v)

    state["engineering_standards"] = standards
    append_log(
        state,
        "manager",
        (
            f"Updated engineering standards: f'c={standards['fc_mpa']} MPa, "
            f"fy={standards['fy_mpa']} MPa, Zone {standards['seismic_zone']}, "
            f"Paint PHP {standards['ext_paint_rate']}/{standards['int_paint_rate']}"
        ),
        "info",
    )
    await commit_and_broadcast(state)
    return {
        "status": "updated",
        "engineering_standards": standards,
    }


@app.get("/api/deliverables/{project_id}")
async def get_deliverables(project_id: str) -> dict[str, Any]:
    if Path(project_id).name != project_id or ".." in project_id:
        raise HTTPException(status_code=400, detail="Invalid project_id")

    state = load_state_from_disk()
    artifacts: list[dict[str, str]] = []
    for zone_key in ("design_studio", "build_line", "ready_to_ship"):
        folder = ZONE_MAP[zone_key]
        if not folder.exists():
            continue
        for item in sorted(folder.glob(f"{project_id}*")):
            if item.is_file() and item.name != ".gitkeep":
                artifacts.append(
                    {
                        "zone": zone_key,
                        "filename": item.name,
                        "download_url": f"/api/files/{zone_key}/{item.name}",
                    }
                )

    qa_summary = state.get("qa_summary") or {
        "passed": state.get("stage") in {"awaiting_approval", "shipped"},
        "code_standard": "NSCP 2015 / ACI 318-19",
        "notes": state.get("agents", {}).get("qa_inspector", {}).get("task", ""),
    }

    diagram_url: Optional[str] = None
    for zone_key in ("build_line", "ready_to_ship"):
        candidate = ZONE_MAP[zone_key] / f"{project_id}_bmd_sfd.png"
        if candidate.is_file():
            diagram_url = f"/api/files/{zone_key}/{candidate.name}"
            break

    calculation_sheet_md: Optional[str] = None
    md_names = (
        f"{project_id}_calculation_sheet.md",
        f"{project_id}_structural_design_summary.md",
    )
    for md_name in md_names:
        for zone_key in ("design_studio", "build_line", "ready_to_ship"):
            candidate = ZONE_MAP[zone_key] / md_name
            if candidate.is_file():
                try:
                    calculation_sheet_md = candidate.read_text(encoding="utf-8")[:16000]
                except OSError:
                    calculation_sheet_md = None
                break
        if calculation_sheet_md is not None:
            break

    redesign_summary: list[dict[str, Any]] = []
    for zone_key in ("design_studio", "ready_to_ship"):
        candidate = ZONE_MAP[zone_key] / f"{project_id}_hybrid_redesign.json"
        if candidate.is_file():
            try:
                rd_payload = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(rd_payload, dict) and isinstance(rd_payload.get("items"), list):
                    redesign_summary = rd_payload["items"]
            except (OSError, json.JSONDecodeError):
                redesign_summary = []
            break

    return {
        "project_id": project_id,
        "stage": state.get("stage", "idle"),
        "qa_summary": qa_summary,
        "bom_rows": _extract_bom_rows(project_id),
        "artifacts": artifacts,
        "diagram_url": diagram_url,
        "calculation_sheet_md": calculation_sheet_md,
        "redesign_summary": redesign_summary,
    }


@app.get("/api/files/{zone}/{filename}")
async def download_deliverable_file(
    zone: str,
    filename: str,
    inline: bool = False,
) -> FileResponse:
    if zone not in ZONE_MAP:
        raise HTTPException(status_code=400, detail=f"Invalid workspace zone: {zone}")
    if (
        not filename
        or Path(filename).name != filename
        or ".." in filename
        or "/" in filename
        or "\\" in filename
    ):
        raise HTTPException(status_code=400, detail="Invalid filename (path traversal blocked)")

    target_dir = ZONE_MAP[zone].resolve()
    file_path = (target_dir / filename).resolve()
    if file_path.parent != target_dir or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Deliverable file not found")

    if inline:
        return FileResponse(path=file_path)
    return FileResponse(path=file_path, filename=filename)


@app.post("/api/run")
async def trigger_run(req: RunRequest) -> dict[str, Any]:
    global active_task
    if pipeline_lock.locked():
        raise HTTPException(status_code=409, detail="Pipeline is already running")

    await pipeline_lock.acquire()
    try:
        active_task = asyncio.create_task(
            run_pipeline(
                req.project_id,
                req.simulate_qa_error,
                mode=req.mode,
                prompt=req.prompt,
                simulate_failing_beam=req.simulate_failing_beam,
            )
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
    reset_standards = (req.reset_standards or clear_files) if req is not None else False
    async with pipeline_lock:
        preserved_standards = None
        if not reset_standards:
            current_state = load_state_from_disk()
            preserved_standards = current_state.get("engineering_standards")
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
        connected = await probe_backend()
        fresh_state = build_default_state(
            bridge_connected=connected,
            engineering_standards=preserved_standards,
        )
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


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("server:app", host="127.0.0.1", port=8010, reload=False)
